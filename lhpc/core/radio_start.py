"""What a start, the CLI and the console ask about the radios of the hardware list: a daemon's start plan and launch,
the list's edits, the daemon settings of a radio or an instance, and Home's rows."""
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
    reticulum_interfaces,
    reticulum_members,
    rflog,
    runtime_fs,
    spi_mode,
    validators,
    web_client,
)
from . import config as cfgmod
from .config import ConfigError
from .model import UP_STATES, RunState, SourceState
from .paths import PathContainmentError
from .service_base import ActionResult


def start_plan(svc, rid: str) -> tuple:
    """What a start of radio `rid`'s daemon would launch: (params, refusal, notes). `params` are the daemon's run params
    (radio_daemon.daemon_params) or None, `refusal` is why it may not start or "", `notes` what its settings dropped (a
    grant given on another band)."""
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
                                       daemon_inst(radio.id, radio.band))
    port = ""
    if model.transport != "spi":                       # the daemon opens the stick by its port
        port, why = stick_port(radio.usb_serial, radio.usb_port, _scan(svc))
        refusal = refusal or (f"{radio.id}: {why}" if why else "")
    params = radio_daemon.daemon_params(radio, model, settings, rf_log=rf_log, usb_port=port)
    return params, refusal, settings.notes


def launch_plan(svc, rid: str) -> tuple:
    """`start_plan`, then the radio's RF log directory (`ensure_rf_dir`) when the plan has no refusal."""
    params, refusal, notes = start_plan(svc, rid)
    if params is not None and not refusal:
        refusal = ensure_rf_dir(svc, rid)
    return params, refusal, notes


def _settings(svc, radio, model):
    """The radio's resolved settings from its row (radios.radio_settings, which can raise ValueError)."""
    defaults = {"txmode": "managed", "cadmon": "off", "cadrssi": "-90", "hipower": "off"}   # manifest defaults
    return radios.radio_settings(radio, model, defaults)


def row_dp(svc, rid: str) -> dict:
    """The daemon params of radio `rid`'s row (`dp_*`); {} for no such radio, or settings that do not resolve."""
    row = next((r for r in radios.load(svc._paths).radios if r.id == rid), None)
    model = radio_models.load().get(row.model) if row else None
    if model is None:
        return {}
    try:
        return dict(_settings(svc, row, model).dp)
    except ValueError:
        return {}


def ensure_rf_dir(svc, rid: str) -> str:
    """Make the radio's RF log directory `logs/<rid>/`: the daemon opens `--rflog-path` at init and exits when it
    cannot. "" when it is there or was created, else the refusal: a link in its place, a file or an unreadable path is
    refused."""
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
    start and crashes when its directory is missing, so an instance's `logs/<rid>/` is made first (ensure_rf_dir)."""
    path = rflog.meshtastic_trace_file(runtime, on, rid)
    return path, (ensure_rf_dir(svc, rid) if path and rid else "")


NO_LIST_TEXT = ("No hardware list: add a USB stick on Add Hardware, or run lhpc hardware <setup> for a HAT (until "
                "then no stack has an instance on a radio)")


def usb_first_list_ok(paths) -> bool:
    """A box without a hardware list and without an old [radio] configuration may add its first USB stick; that add
    writes the list."""
    return (radios.load(paths).kind == radios.ABSENT
            and radio_daemon.old_config_state(paths) is radio_daemon.Tri.NO)


def no_list_notice(paths) -> str:
    """The line for a box without config/radios.toml (the console's banner, `lhpc status`); "" with a list, a broken one
    too. With an old [radio] configuration, or one that cannot be read, the line says that."""
    if radios.load(paths).kind != radios.ABSENT:
        return ""
    old = radio_daemon.old_config_state(paths)
    return (NO_LIST_TEXT if old is radio_daemon.Tri.NO
            else radio_daemon.OLD_CONFIG_TEXT if old is radio_daemon.Tri.YES else radio_daemon.OLD_CONFIG_UNREADABLE)


USB_SETUP_HINT = "set up USB access first: the Hardware section's USB setup (a copy-paste command)"


def _scan(svc):
    """The attached USB devices under the System's sysfs root. A scan that fails reads as a listing that cannot be read,
    so that `stick_port` gives that reason."""
    from . import usb_access  # noqa: PLC0415 — usb_access loads lazily
    try:
        return usb_access.scan(svc._system.sys_root)
    except OSError:
        return usb_access.Scan(usb_access.Probe.UNKNOWN, ())


def stick_port(serial: str, port: str, found) -> tuple:
    """(port, "") of a USB radio's stick in the scan `found`, or ("", why). A serial is looked up by its first
    characters, on any port; a radio without a serial has its stored port, which must be listed."""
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
    """Radio `row` is a USB stick: a known model that is not a board on the Pi's pins."""
    m = models.get(row.model)
    return m is not None and m.transport != "spi"


def usb_pin(svc, row, models=None, found=None) -> dict | None:
    """Home's USB pin for radio `row`, None when it is no USB stick: whether the stick is plugged in (stick_port), and
    the hover text. `models` and `found` (the scan) come from a caller that asks for several radios."""
    if not _is_usb(models or radio_models.load(), row):
        return None
    port, why = stick_port(row.usb_serial, row.usb_port, _scan(svc) if found is None else found)
    return {"connected": bool(port), "title": f"USB stick on port {port}" if port else why}


def usb_signature(svc) -> str:
    """The dash signature's USB term, `<rid>=<pin title>` of every enabled USB radio: Home reloads when a stick is
    plugged, pulled or moved."""
    models = radio_models.load()
    usb = [r for r in radios.load(svc._paths).radios if r.enabled and _is_usb(models, r)]
    if not usb:
        return ""
    found = _scan(svc)
    return ",".join(f"{r.id}={usb_pin(svc, r, models, found)['title']}" for r in usb)


def usb_precheck(radio, model, system, found=None) -> str:
    """Why the radio may not start (usb_flow.start_precheck), or "". The refusal points at the USB setup when this
    account has no access to the stick's node. `found`: the caller's own scan."""
    from . import usb_access, usb_flow  # noqa: PLC0415 — usb_access loads lazily
    effective, _configured, euid = _groups(system)
    v = usb_flow.start_precheck(radio, model, lambda: found or usb_access.scan(system.sys_root),
                                lambda d: usb_access.node_access(d, effective, euid))
    if v.outcome == "proceed":
        return ""
    return f"{radio.id}: {v.reason}" + (f"; {USB_SETUP_HINT}" if v.copybox else "")


def spi_stick(svc, row, model) -> tuple:
    """(device, "") of USB radio `row`'s stick, with its bus and address as the kernel numbers it now (they change when it
    is plugged in again), or (None, why). The start's check and the config write both ask here: usb_precheck and the
    address on one scan, so a stick swapped in between is judged by the same rules."""
    found = _scan(svc)
    if why := usb_precheck(row, model, svc._system, found):
        return None, why
    port, why = stick_port(row.usb_serial, row.usb_port, found)
    if why:
        return None, f"{row.id}: {why}"
    d = next(d for d in found.devices if d.port == port)
    if not (d.busnum.value and d.devnum.value):
        return None, f"{row.id}: the USB address of the stick on port {port} cannot be read"
    return d, ""


def _self_driven(svc, stack, rid: str) -> tuple:
    """(row, model) of radio `rid` when `<stack>@<rid>` drives it itself by one of its `spi_chips`, else (None, None)."""
    if not rid or stack is None or not instances.spi_chips(stack) or instances.radio_backend(svc, stack, rid) != "spi":
        return None, None
    row = next((r for r in radios.load(svc._paths).radios if r.id == rid), None)
    model = radio_models.load().get(row.model) if row else None
    return (row, model) if model else (None, None)


def direct_refusal(svc, stack, rid: str) -> str:
    """Why `<stack>@<rid>`, which drives its radio itself (_self_driven), may not start on it now, or "": its stick is not
    plugged in or not accessible, or the kernel owns the chip selects and not the board's."""
    row, model = _self_driven(svc, stack, rid)
    if row is None:
        return ""
    if model.transport != "spi":
        stick, why = spi_stick(svc, row, model)
        if stick is not None:                        # known by its serial: usb_precheck leaves the access to the daemon
            from . import usb_access  # noqa: PLC0415 — usb_access loads lazily
            effective, _configured, euid = _groups(svc._system)
            if usb_access.node_access(stick, effective, euid) is usb_access.Probe.ABSENT:
                why = f"{rid}: no access to its USB stick on port {stick.port}; {USB_SETUP_HINT}"
        return why
    cs = radios.variant(row, model).pins["cs"]
    if spi_mode.live_mode() != spi_mode.KERNEL or cs in spi_mode.CE_PINS:
        return ""
    return (f"the kernel owns the chip selects (GPIO 8 and 7) and {rid}'s is GPIO {cs}: use soft chip selects "
            "(dtoverlay=spi0-0cs in config.txt, then reboot)")


def direct_tokens(svc, target: str, inst) -> tuple:
    """The generated config's `{radio_preset}` and `{usb_device}` of `target`'s stack on `inst`'s radio when it drives its radio itself
    (_self_driven): the board's preset and its stick's "<bus>:<address>" ("" for a board on SPI). Else both "". With them why
    the stick has no address now, or "": it can be pulled out after the start's own check, and then no config is written."""
    rid = commands.own_rid(inst)
    row, model = _self_driven(svc, svc.stack(svc.stack_of(target) or target), rid)
    stick, why = spi_stick(svc, row, model) if row and model.transport != "spi" else (None, "")
    return {"{radio_preset}": row_preset(svc._paths, rid) if row else "",
            "{usb_device}": f"{int(stick.busnum.value)}:{int(stick.devnum.value)}" if stick else ""}, why


def _no_groups() -> tuple:
    return None, None, -1


def _groups(system) -> tuple:
    """(effective group names, the account's configured ones, euid) for the USB access checks, from `System.usb_groups`.
    A System without that reader gives (None, None, -1), which the checks read as UNKNOWN."""
    return (system.usb_groups or _no_groups)()


def doctor_usb(svc) -> list:
    """The doctor's USB host findings for the hardware list's rows (usb_flow.doctor_usb_lines); [] without a valid
    list."""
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
    """`_daemon_procs` once per request, for the pages that only show it; a start and a bind read /proc themselves."""
    return svc._request_memo(("daemon-procs",), lambda: tuple(_daemon_procs(svc)))


def _daemon_procs(svc) -> list:
    """The processes in /proc that are, or cannot be told from, the daemon, judged by argv, the exe link and comm. One
    that a readable source names as another program is not the daemon. One with three unreadable sources that still
    exists is "unknown", which refuses a start. A dead pid (procident.pid_dead) is left out: it holds no radio."""

    fs, argvs = svc._system.fs, svc._system.procfs.cmdlines()
    pids = set(argvs) | {int(e) for e in fs.listdir("/proc", 100_000) if e.isdigit()}
    out = []
    for pid in sorted(pids):
        if procident.pid_dead(pid, fs.read_text(f"/proc/{pid}/stat", 512) or "", fs.listdir(f"/proc/{pid}/task", 64)):
            continue                    # a Z leader with a live thread is not dead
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
    """The users of `radio` other than the daemon: `<sid>@<rid>` of each instance with a process on it, and of one whose
    radio left the hardware list (its band is not known, so it counts on every radio). A stack with a process that no
    instance claims, or that runs with none seen, counts on every radio of its bands, by its bare id. A `radio` without
    a band has every band."""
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


def _daemon_users(svc, radio) -> list:
    """Those of `_radio_users` that need the radio's daemon: an "spi" stack does not."""
    return [u for u in _radio_users(svc, radio) if (st := svc.stack(u.partition("@")[0])) is None
            or instances.access(svc, st, u.partition("@")[2]) != "spi"]


def radio_activity(svc, radio, procs=None) -> list:
    """What runs on `radio`: the users `_radio_users` names, then "its daemon" (daemon_running); [] when nothing does. A
    disable, Remove and the hardware page read it."""
    daemon = ["its daemon"] if daemon_running(svc, radio, procs) else []
    return [*_radio_users(svc, radio), *daemon]


def daemon_running(svc, radio, procs=None) -> bool:
    """Whether `radio`'s daemon runs: its CONF socket answers, or a process has its `--id`, is a daemon without `--id`
    on its band (on any when `radio` has none) or cannot be told from a daemon."""
    procs = _daemon_procs(svc) if procs is None else procs
    if any(p.kind == "unknown" or (p.kind == "id" and p.rid == radio.id) or (
            p.kind == "no-id" and radio.band in ("", p.band)) for p in procs):
        return True
    return daemon_control.read_view(svc._system, radio.id).reachable


def stop_first(rid: str, activity: list, verb: str = "remove") -> str:
    """The line a running radio's card and refusal show: "stop meshcore and stop its daemon, then remove r2"."""
    return " and ".join(f"stop {a}" for a in activity) + f", then {verb} {rid}"


def set_enabled(svc, rid: str, enabled: bool) -> tuple:
    """Enable or disable row `rid`, under the hardware list's lock: (ok, message)."""
    word = "enabled" if enabled else "disabled"
    return _with_list_lock(svc._paths, lambda why: (False, f"Not {word}: {why}"), _set_enabled, svc, rid, bool(enabled))


def _set_enabled(svc, rid: str, enabled: bool) -> tuple:
    """A disable is refused while the radio runs (radio_activity); an enable is left to the list's own save checks."""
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
    kept = radio_data.pages_kept(svc, rid, state.radios)
    if any(not k.startswith(tuple(f"{old}_" for old, _new, _name in kept)) for k in data.page_keys):
        goes.append("the settings of its web pages (config/local.toml)")
    goes += [f"its firewall tick {t} (config/local.toml)" for t in data.ticks]
    goes += [f"{stack} will not be restored at the next boot"
             for stack in sorted({r.get("stack") or r.get("component") or "?" for r in data.records})]
    goes += [f"{other} no longer joins the Reticulum node of {rid}" for other in data.joined]
    stays = ["the box's Reticulum and MeshChat identity and MeshCom's password (one per box)",
             "the stick itself: plugged in, it shows up again as a new stick",
             "the other radios and their stacks", *(f"{name}'s page keeps its settings" for _old, _new, name in kept)]
    return {"rid": rid, "row": row, "listed": listed, "reason": "", "activity": radio_activity(svc, row), "goes": goes,
            "stays": stays, "warning": _remove_warning(rid, listed), "state": state, "data": data, "kept": kept,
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


def remove_radio(svc, rid: str, confirm: str, revision: str | None = None, *, serve: bool = False):
    """`lhpc hardware remove <rid>` and the card's Remove, under the hardware list's lock. `revision`: that of the list
    the web page was made from; a different one is refused. `serve` (the web page's): nginx follows at once, after the
    lock (`proxy_rerender.follow`)."""
    res = _with_list_lock(svc._paths, lambda why: ActionResult(False, f"{rid}: {why}", data={"reason": "busy"}),
                          _remove_radio, svc, rid, confirm, revision)
    if res.data.get("reason", "data-left") != "data-left":          # nothing was removed
        return res
    notes, commands_ = [proxy_rerender.follow(svc)] if serve else [], []
    ask = ("" if {proxy_rerender.PRESS_APPLY, proxy_rerender.PRESS_APPLY_LATER} & set(notes)
           else "Press Apply on the Webserver page, then nginx drops it. ")
    try:
        in_nginx = rid in proxy_rerender.radios_in_nginx(svc._paths)
    except ValueError:                                 # its config cannot be read: an Apply repairs that
        in_nginx = True
    if in_nginx:
        notes.append(f"nginx may still have a web page of {rid}. {ask}Until then a new radio may get another id.")
        commands_.append("lhpc webserver apply")
    return dataclasses.replace(res, summary=" ".join(filter(None, [res.summary, *notes])),
                               next_commands=[*res.next_commands, *commands_])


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
    failed, notes, commands_ = radio_data.delete(svc, rid, data, plan["kept"]), [], []
    if (listed and data.ticks and svc.firewall_status()["reason"] == "changes-pending"
            and not svc.firewall_auto_ready()):                        # else LHPC asks for that itself
        notes.append(f"The firewall keeps the rules of {rid} until you apply it again: lhpc firewall --script")
        commands_.append("lhpc firewall --script")
    done = (f"{rid} is out of the hardware list, but not all of its data could be deleted: {'; '.join(failed)}."
            if failed else f"{rid} and all its data removed." if listed else f"All old data of {rid} removed.")
    return ActionResult(not failed, " ".join([done, *notes]), details=details, next_commands=commands_,
                        data={"reason": "data-left"} if failed else {})


# A reboot, not a new log-in: install.sh turns lingering on, so the console runs on from boot with its old groups.
_REBOOT = " — this account's plugdev membership is granted but not yet in effect: reboot the box"
_DENIED_MEMBER = (" — plugdev is effective and the udev rule is current, yet this account still cannot open the stick"
                  " (another udev rule or the device's mode)")


def _access_line(svc, msg: str, no_access: bool) -> tuple:
    """(message, copybox) after an add or a bind; without `no_access` the message as it is. While the USB setup is
    needed, `copybox` points at the page's setup box. Else the message says why the stick cannot be opened: the plugdev
    membership is granted but not yet in effect (PENDING), or it is in effect and not enough."""
    from . import usb_access  # noqa: PLC0415 — usb_access loads lazily
    if not no_access:
        return msg, False
    effective, configured, _euid = _groups(svc._system)
    rule = usb_access.rule_state(radio_models.load(), svc._system.etc_root)
    member = usb_access.plugdev(effective, configured)
    if usb_access.setup_needed(rule, member):
        return msg, True
    return msg + (_REBOOT if member is usb_access.Membership.PENDING else _DENIED_MEMBER), False


def _account() -> str:
    import pwd  # noqa: PLC0415 — the browser's Python has no pwd, the demo supplies one
    try:
        return pwd.getpwuid(os.geteuid()).pw_name
    except KeyError:
        return ""


def radio_list_lines(svc) -> list:
    """`lhpc hardware`'s radio list, one line per radio: id, model, band, USB port, "disabled"."""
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
    """The port a USB radio's stick is on now (stick_port), or why not: an unreadable listing, several sticks with its
    serial, an unreadable serial on a stick of the row's model, else not attached."""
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
    """The hardware page's data: the list's rows, each with its daemon's state from its own socket and, for a USB row,
    the sticks it can be bound to (usb_flow.usb_choices); the copybox while a USB row is listed and the host setup is
    needed (usb_access.setup_needed)."""
    from . import usb_access, usb_flow  # noqa: PLC0415 — usb_access loads lazily
    state = radios.load(svc._paths)
    models = radio_models.load()
    found = _scan(svc)                              # the sticks to bind, and to add as new USB radios
    procs = _daemon_procs_once(svc)                 # one read for every card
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
                     "attention": _attention(pr, _daemon_users(svc, r))})
    addable = [(m.id, c) for m in models.values() if m.transport != "spi"
               for c in usb_flow.usb_choices(found, m).items if c.selectable and not _holder(state.radios, c)]
    box = None
    if any(r["choices"] is not None for r in rows):
        effective, configured, _ = _groups(svc._system)
        if usb_access.setup_needed(usb_access.rule_state(models, svc._system.etc_root),
                                   usb_access.plugdev(effective, configured)):
            box = usb_flow.copybox(svc._paths, _account(), models)
    return {"kind": state.kind, "reasons": list(state.reasons), "rows": rows, "addable": addable, "copybox": box}


def _problems(radio, usb: bool, view, found) -> list:
    """A row's short notes: its daemon is offline (the row is enabled and its CONF socket does not answer), then why its
    stick is not found."""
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
    """The notes that need the operator now, for the dashboard's "Needs attention" banner: the daemon is offline while a
    stack on it needs it, and a stick is not plugged in."""
    out = []
    if "daemon offline" in problems and users:
        out.append(f"daemon offline while {', '.join(users)} need{'s' if len(users) == 1 else ''} it")
    return out + [p for p in problems if p.startswith("stick not plugged in")]


def offline_notes(svc) -> dict:
    """{stack id: [(rid, note)]} for the stacks' rows on Apps: Home's note of an enabled radio whose daemon is offline while
    the stack needs it."""
    out: dict = {}
    for r in radios.load(svc._paths).radios:
        if r.enabled and not daemon_control.read_view(svc._system, r.id, stats=False).reachable:
            users = _daemon_users(svc, r)
            for sid in dict.fromkeys(u.partition("@")[0] for u in users):
                out.setdefault(sid, []).append((r.id, _attention(["daemon offline"], users)[0]))
    return out


def radio_detail(svc, rid: str):
    """The detail page of radio `rid`: its hardware_view row, what Remove would do and what to stop first; None when the
    list has no such radio."""
    row = next((r for r in hardware_view(svc)["rows"] if r["rid"] == rid), None)
    if row is None:
        return None
    plan = remove_plan(svc, rid)
    return {**row, "remove": {"facts": plan.get("facts", {}), "activity": plan.get("activity", [])},
            "stop_first": stop_first(rid, row["activity"]) if row["activity"] else "", "detect": True}


def add_hat(svc, model_id: str, band: str, variant: str = "") -> tuple:
    """Add Hardware's HAT row: one SPI radio added to the list, under the list's lock."""
    return _with_list_lock(svc._paths, lambda why: (False, f"Not added: {why}"), _add_hat, svc, model_id, band, variant)


def _add_hat(svc, model_id: str, band: str, variant: str) -> tuple:
    """(ok, message). `model_id` must be a board (SPI) model with a variant for `band`; `variant` names it when several
    fit. The id is radios.next_id's, the name `<short> <band>` or, when that is taken, radios.default_name's. The list's
    own checks decide the rest."""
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
    v = radios.pick_variant(m, band, variant)
    if v is None:
        return False, f"Not added: {m.id} has no variant {variant!r} for {band} MHz"
    several = bool(variant)                           # an explicit variant is kept as `ce`, the only one too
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
    """The row that already holds a listed stick: by the serial's first characters, or for a stick without a serial a
    row without one on its port; "" when none."""
    for r in rows:
        if choice.serial and r.usb_serial[:radios.SERIAL_PREFIX] == choice.serial[:radios.SERIAL_PREFIX]:
            return r.id
        if not choice.serial and not r.usb_serial and r.usb_port == choice.port:
            return r.id
    return ""


def _with_list_lock(paths, busy, fn, *args):
    """Run `fn` under the interprocess config lock, so that of two overlapping writers the last save does not drop the
    other's row. A busy lock gives `busy(reason)`, and nothing is written."""
    try:
        with cfgmod.config_lock(paths):
            return fn(*args)
    except cfgmod.ConfigLockBusy as exc:
        return busy(f"hardware list not changed — {exc}")


def add_usb(svc, model_id: str, port: str) -> tuple:
    """The Hardware page's add, under the hardware list's lock."""
    return _with_list_lock(svc._paths, lambda why: (False, why, False), _add_usb, svc, model_id, port)


def _add_usb(svc, model_id: str, port: str) -> tuple:
    """Add the stick listed on `port` as a new USB radio: (ok, message, copybox). It gets an id from radios.next_id, the
    model's only band and the stick's serial, else its port. `copybox`: this account cannot open the stick's node and
    the USB setup is needed."""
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
    # The stick's chip must answer as the picked model's before anything is written (Detect, on its bus).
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
    """The Hardware page's bind, under the hardware list's lock."""
    return _with_list_lock(svc._paths, lambda why: (False, f"{rid}: {why}", False), _bind_usb, svc, rid, port)


def _bind_usb(svc, rid: str, port: str) -> tuple:
    """Bind radio `rid` to the stick listed on `port` now: (ok, message, copybox). It is refused while the radio is in
    use (usb_flow.bind_choice)."""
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
    """`lhpc hardware <setup>`'s list write, under the hardware list's lock."""
    return _with_list_lock(paths, lambda why: (False, f"hardware list: not written: {why}"), _setup_radios,
                           paths, setup_id)


def _setup_radios(paths, setup_id: str) -> tuple:
    """(ok, line). Without a hardware list, `lhpc hardware <setup>` writes one: a row per band of the catalog setup in
    band order, each with the model whose variant runs that band's preset. A list that exists in any state (invalid,
    unreadable or a dangling link too) is left as it is. `unset` writes no list."""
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
    """The one enabled radio of `band`, or a refusal that says why (radio_daemon.resolve_target); every radio can run
    the daemon."""
    state = radios.load(svc._paths)
    return radio_daemon.resolve_target(state, radio_models.load(), lambda _r, _m: True, band=band,
                                       old_config=radio_daemon.old_config_state(svc._paths))


def daemon_radio(svc, rid: str) -> tuple:
    """(the daemon's Instance on radio `rid`, its band, ""), or (None, "", why) when `rid` is no enabled radio of the
    hardware list."""
    row = next((r for r in radios.load(svc._paths).radios if r.id == rid), None)
    if row is None or not row.enabled:
        return None, "", f"{rid} is " + ("not in the hardware list" if row is None else "disabled")
    return daemon_inst(rid), row.band, ""


def daemon_dependents(svc, sid: str, band, inst, stopped_bands) -> list:
    """The dependents a stop of `sid` stops first. For the daemon (`band` not None) those of `radio_dependents` on
    `band`'s radios, with band "" on every enabled radio of the list, or by band when that gives no answer. For another
    stack (`band` None) its running dependents."""
    if band is not None:
        bands = [band] if band else sorted({r.band for r in radios.load(svc._paths).radios if r.enabled})
        found = [radio_dependents(svc, b, inst) for b in bands]
        if found and None not in found:
            return list(dict.fromkeys(d for f in found for d in f))         # each key once, in band order
    return svc.stop_dependents(sid, bands=stopped_bands)


def radio_clients(svc, rid: str, sid: str) -> tuple:
    """(the other stacks' running clients, whether stack `sid` itself runs) on radio `rid`; ([], False) when `rid` is no
    enabled radio of the list."""
    _inst, band, why = daemon_radio(svc, rid)
    on = None if why else radio_dependents(svc, band, daemon_inst(rid))
    if on is None:
        return [], False
    return [d for d in on if d.partition("@")[0] != sid], any(d.partition("@")[0] == sid for d in on)


def start_log_name(comp_id: str, band: str = "", rid: str = "") -> str:
    """A start's captured log, `start-<comp>[-<band>][-<rid>].log`: with the rid, two radios of one band have their
    own."""
    return f"start-{comp_id}" + (f"-{band}" if band else "") + (f"-{rid}" if rid else "") + ".log"


def band_rids(paths, band: str) -> list:
    """The enabled radios of `band`, by rid ([] without a list)."""
    return [r[0] for r in view_radios(paths) if r[2] == band]


def post_power(svc, stack_id: str, rid: str) -> str:
    """The POWER instance `<stack_id>@<rid>` applies (its own set over its radio's row over the default,
    `_daemon_param_applies`); "" when `rid` is no enabled radio. The KISS file's `power` and MeshCom's `--txpower`."""
    return svc._daemon_param_applies(stack_id, rid).get("POWER", "")


def power_refusal(svc, target: str, op: str, inst):
    """The refusal of a start or restart (`op`) whose bridge would end at once with the POWER its instance applies, its own
    or the radio's (daemon_params.BRIDGE_POWER), else None. The value is not changed: another power is the operator's choice."""
    sid = svc._owner_stack_id(target)
    if sid not in daemon_params.BRIDGE_POWER:
        return None
    inst = inst if commands.own_rid(inst) else instances.copy_of(svc, sid)[0]
    if not any("{daemon:power}" in c.run_argv for _s, c in svc._run_order(target, inst) or ()):
        return None                                        # no bridge in this start: backend spi, or another component alone
    rid = commands.own_rid(inst)
    power, (lo, hi) = post_power(svc, sid, rid), daemon_params.power_limits(sid, chip_family(svc, rid) or "")
    if not power or lo <= int(power) <= hi:
        return None
    name = daemon_params.LABELS[sid]
    return ActionResult(False, f"Cannot {op} '{target}': {rid}'s POWER {power} dBm is outside {name}'s {lo}–{hi} dBm — set "
                               f"POWER {lo} to {hi} on {name}'s panel",
                        next_commands=[f"lhpc config {sid}@{rid} --daemon-param POWER=VALUE"])


def power_window(svc, rid: str, sid: str = "") -> tuple:
    """(the default POWER, the raised maximum) of radio `rid`'s model. The maximum is None for the chip's own range, and
    for a stack `sid` whose own config holds POWER. (None, None) without a row or a model."""
    row = next((r for r in radios.load(svc._paths).radios if r.id == rid), None) if rid else None
    model = radio_models.load().get(row.model) if row else None
    if not model:
        return None, None
    return model.power_default_dbm, None if "POWER" in daemon_params.OWN_KEYS.get(sid, {}) else model.power_max_dbm


def dp_updates(svc, sid: str, band: str, values: dict, chip, high_power, inherited=None, pwin=(None, None)) -> tuple:
    """The daemon-param edits of a settings save: ({PARAM: canonical value, or "" to clear}, ""), or ({}, why). A param
    that is not in `values` is left out. `inherited` (an instance's save): a value equal to what it would get anyway
    clears; a radio's save keeps it."""
    out = {}
    for name in daemon_params.ALL_PARAMS:
        if name not in values:
            continue
        raw = str(values[name]).strip()
        err = daemon_control.validate_set(name, raw, chip, high_power, pwin[1]) if raw else None
        limits = daemon_params.power_limits(sid, chip) if name == "POWER" else None
        power = raw or (inherited or {}).get(name, "")                       # an emptied field takes the radio's own
        if limits and power and (err or not limits[0] <= int(power) <= limits[1]):
            err = f"must be {limits[0]} to {limits[1]} dBm for {daemon_params.LABELS[sid]} on this radio" + (
                "" if raw else f"; without one the radio's own {power} dBm would apply")
        if err:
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
    """The OWN_KEYS settings of `sid` that the Config page leaves out (`from_panel`), which its card shows and
    resets."""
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
    """The daemon params in the own set of instance `<sid>@<rid>`: its `dp_<PARAM>` values that are valid for the
    radio's chip and power grant, and its stack's OWN_KEYS values; the rows in APP_SETS are left out. {} for the daemon,
    whose store is the radio's row."""
    if svc._is_daemon_target(sid):
        return {}
    sid = svc._owner_stack_id(sid)
    stored = cfgmod.load_stack_config(svc._paths, sid, inst=commands.Instance(rid))
    chip, grant, top = chip_family(svc, rid) or "", effective_high_power(svc, rid), power_window(svc, rid, sid)[1]
    # The stack's own keys: what their Config row accepts is not checked again below. A bad value is refused by name
    # when it is applied; dropped here, another value would silently replace it.
    own = {}
    for name, key in daemon_params.OWN_KEYS.get(sid, {}).items():
        param, scoped = _own_row(svc, sid, key)
        try:
            own[name] = daemon_params.own_value(sid, name, validators.validate_param(param, stored.get(scoped, stored.get(key, ""))))
        except validators.ValidationError:
            own[name] = ""                                                   # not a value of that row: its default
    return {name: str(v) for name in daemon_params.ALL_PARAMS if (v := own.get(name, stored.get(f"dp_{name}"))) not in (None, "")
            and name not in daemon_params.APP_SETS.get(sid, ())
            and (name in own or daemon_control.validate_set(name, str(v), chip, grant, top) is None)}


def inherited_dp(svc, sid: str, rid: str) -> dict:
    """What the own daemon set of instance `<sid>@<rid>` inherits. The daemon: its radio's row (`row_dp`). A client:
    the row's LBT values and POWER, without its OWN_KEYS and APP_SETS; MeshCore also the values of its RF preset. A
    SAVE_ONLY stack (Reticulum): the row's POWER alone (its profile's value could be above it), at most its profile's
    value."""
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
    """The daemon overrides of instance `<sid>@<rid>`: its own set over what it inherits."""
    return {**inherited_dp(svc, sid, rid), **instance_dp(svc, sid, rid)}


def dp_target(svc, target: str, rid: str) -> tuple:
    """(owner stack, is the daemon, rid's band, "") of `target`'s daemon settings on radio `rid`, or ("", False, "",
    why): rid is no enabled radio, or `target` is no daemon client able to run on it or not on the daemon backend there."""
    _inst, band, why = daemon_radio(svc, rid)
    sid, is_daemon = svc._owner_stack_id(target), svc._is_daemon_target(target)
    if not why and not is_daemon and not (daemon_params.is_client(sid) and rid in instances.radios_able(svc, sid)):
        why = f"{target} has no daemon parameters on {rid}"
    if not why and not is_daemon and instances.access(svc, svc.stack(sid), rid) != "daemon":
        why = f"{sid}@{rid} uses backend spi: its radio settings are on its Config page"
    return (sid, is_daemon, band, "") if not why else ("", False, "", why)


def _panel_rows(svc, sid: str, rid: str, band: str, dp=None) -> list:
    """The panel rows of `<sid>@<rid>`: `dp` (a set not saved yet) or its own set, over what it inherits."""
    own = instance_dp(svc, sid, rid) if dp is None else dp
    return daemon_params.stack_view(sid, band, {**inherited_dp(svc, sid, rid), **own}, chip_family(svc, rid) or "",
                                    effective_high_power(svc, rid), *power_window(svc, rid, sid))


def panel_section(svc, sid: str, rid: str, dp=None, raw: bool = False) -> tuple:
    """({section key: value}, "") of instance `<sid>@<rid>` for its config file, from its panel's rows (`_panel_rows`),
    or ({}, why) when it has no panel there. `dp`: a set not saved yet instead of its own. `raw`: FREQ and BW as shown.
    A Reticulum POWER below the interface's floor is refused and not raised, which would send above the radio's POWER."""
    _sid, _is_daemon, band, why = dp_target(svc, sid, rid)
    if why:
        return {}, why
    section, floor = daemon_params.section_values(_panel_rows(svc, sid, rid, band, dp), raw), daemon_params.RETICULUM_MIN_POWER
    if sid in daemon_params.SAVE_ONLY and section.get("txpower") and int(section["txpower"]) < floor:
        return {}, (f"{rid}'s POWER {section['txpower']} dBm is below Reticulum's minimum {floor} dBm — set POWER "
                    f"{floor} or more on the radio or on Reticulum's panel")
    return section, ""


def _save_only_gate(svc, sid: str, rid: str, edits: dict) -> tuple[str, list, bool]:
    """A SAVE_ONLY panel's Save: (why not, the changed params, whether `rid` owns the running node). A section that does
    not render is refused, running or not. While the node runs on or with `rid`, the new section passes the interface's
    own check first (reticulum_members.panel_refusal). The owner's interface keeps the section it started with, so the
    owner gets the restart-required marker, and before the save: a failed save leaves a marker too many and not one too
    few."""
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


def _shown_rows(svc, sid: str, rid: str, band: str) -> list:
    """`_panel_rows` as the panel shows them: Reticulum's PREAMBLE with the value its next start uses. That value is for
    display alone: the interface calculates its own, so its section gets none."""
    rows = _panel_rows(svc, sid, rid, band)
    if sid in daemon_params.SAVE_ONLY:
        now = {r["name"]: r["value"] for r in rows}
        framing = reticulum_interfaces.enabled(svc._resolved_param_value(
            sid, "file", reticulum_interfaces.NODE_ID, reticulum_interfaces.RNODE_FRAMING, inst=commands.Instance(rid)))
        own = daemon_params.reticulum_preamble(now["SF"], now["BW"], framing)
        next(r for r in rows if r["name"] == "PREAMBLE").update(value=own, default=own, desc=daemon_params.RETICULUM_PREAMBLE_DESC)
    return rows


def params_view(svc, target: str, rid: str) -> dict:
    """The daemon settings panel of `target` on radio `rid`: the radio's row, or a client stack's `panel_dp`, over the
    defaults. {} when `dp_target` refuses."""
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
            "rows": _shown_rows(svc, sid, rid, band),
            "setter": daemon_params.setter(sid) if sid in daemon_params.APP_SETS else ""}


def _apply_open(clients) -> bool:
    """Whether an app instance's Apply is open, from its `radio_clients`: it runs on its radio and no other stack's
    instance does."""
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
    """Save `target`'s daemon settings on radio `rid`, without applying them live: the daemon's own into the radio's row
    (`set_row_dp`), a client stack's into its instance's settings file. There a value as the card shows it is no change,
    and one equal to what it inherits clears. A radio value that changes for a running stack sets its restart-required
    marker first (SAVE_ONLY: `_save_only_gate`)."""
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
        new |= {f"dp_{n}": "" for n in daemon_params.APP_SETS.get(sid, ())}      # stored before the row was the stack's own
        cfgmod.update_stack_config(svc._paths, sid, new, inst=commands.Instance(rid))
    except (OSError, cfgmod.ConfigError, PathContainmentError) as exc:
        return ActionResult(False, f"could not save the daemon settings of {sid}@{rid}: {exc}")
    svc._invalidate_config()
    return ActionResult(True, f"saved the daemon settings of {sid}@{rid}" + (
        " — the Reticulum node runs on it: they take effect at its restart" if gate[2] else "") + (note and f"; {note}"),
        data={"changed": gate[1]})


def _radio_updates(svc, target: str, rid: str, values: dict) -> tuple:
    """(updates, why) of a radio's save, for the band, chip and power grant its row has now; the caller holds the list's
    lock."""
    _inst, band, why = daemon_radio(svc, rid)
    if why:
        return {}, f"Cannot save the settings of {rid}: {why}"
    return dp_updates(svc, svc._owner_stack_id(target), band, values, svc.radio_chip_family(rid), effective_high_power(svc, rid),
                      pwin=power_window(svc, rid))


def effective_high_power(svc, rid: str) -> bool:
    """Whether radio `rid` may use high power: its row's grant, given on the band the row is on now
    (radios.radio_settings). False for no such radio and for settings that do not resolve."""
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
    """Write `fields(row)`, made from the row as it reads under the hardware list's lock, into radio `rid`'s row.
    `restart` names the fields its daemon reads only at start: a change of one while that daemon runs sets the
    restart-required marker first. `done` is the success summary; `{band}` in it names the row's band."""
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
    key = f"{svc.stack_of(svc.DAEMON_ID) or 'daemon'}@{row.id}"        # the radio's own marker
    if (pre := svc.restart_required(key)) is not None and pre.get("unsafe"):
        return ""
    target = ("state", restart_required.marker_path(svc._paths, key),
              svc.restart_marker_payload(key, list(changed), row.band), 0o600)
    try:                                                 # the list lock IS the config lock, held here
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
    """Why a POWER change for running stacks with a ceiling on radio `rid` is refused, or "" (`new`: stack -> its new
    value, "" for the default). A lower one is refused, since the bridge keeps its higher ceiling until a restart; a
    higher one sets the restart-required marker. It compares with the saved POWER and not with the ceiling the bridge
    was launched with, so it can refuse too much: started at 10 and saved at 15, 12 is refused."""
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
    """The running clients that a stop of `band`'s daemons leaves without a daemon, as `<stack>@<rid>`: on radio
    `inst.rid`, whether the hardware list names it or not, else on each enabled radio of the band. A dependent that no
    instance accounts for has its bare id. None without a radio when the list has no enabled one of the band."""
    rids = {inst.rid} if inst is not None and inst.rid else {
        r.id for r in radios.load(svc._paths).radios if r.enabled and r.band == band}
    if not rids:
        return None
    daemon_sid = svc.stack_of(svc.DAEMON_ID) or "daemon"
    table = svc._system.procfs.cmdlines()
    procs = instances.instance_processes(svc, table)
    told = {sid for sid, _r, _c, _p in procs}

    def bare(sid):
        """Whether a running dependent is named by its bare id: no instance of it is told, or it has a process that no
        instance claims."""
        stk = svc.stack(sid)
        return sid not in told or stk is None or any(instances.unclaimed(svc, c, table, procs)
                                                     for c in stk.components if c.process is not None)
    out = [s for s in svc.stop_dependents(daemon_sid, bands={band}) if bare(s)]          # fail-safe
    for stk in (instances.stack_as(svc, s, instances.live) for s in svc.stacks()):
        if stk.id == daemon_sid or not any(svc.DAEMON_ID in c.depends_on for c in stk.components):
            continue
        insts = [commands.Instance(r) for r in sorted({i.rid for i in commands.stack_instances(stk, svc._paths)} | {
            r for s, r, _c, _p in procs if s == stk.id}, key=commands.rid_number)]
        if instances.fixed_ports_only(stk):      # the one node: its owner and each member, members first
            own = instances.recorded_radio(svc._paths, stk.id, rids)
            insts = tuple(commands.Instance(r) for r in sorted({i.rid for i in insts} | instances.recorded(svc, stk.id),
                                                               key=lambda r: (r == own, commands.rid_number(r))))
        cfg = svc.stack(stk.id)                  # as configured: an instance on backend `spi` keeps running
        for i in insts:
            if (i.rid in rids and instances.access(svc, cfg, i.rid) == "daemon"
                    and any(instances.instance_runs(svc, c, i, band) for c in stk.components if c.process)):
                out.append(f"{stk.id}@{i.rid}")
    return out


def daemon_units(svc, bands, rid: str = "") -> tuple:
    """(the (band, rid) daemons a start makes ready, ""): `rid` alone on its band, else every enabled radio of each
    band. A band without one gives (band, ""), whose launch is refused (ensure_radio). A `rid` that is no enabled radio
    of the bands gives ([], why)."""
    rows = radios.load(svc._paths).radios
    out = []
    for b in bands:
        on = [r.id for r in sorted(rows, key=lambda r: commands.rid_number(r.id)) if r.enabled and r.band == b]
        out += [(b, rid)] if rid in on else [] if rid else [(b, x) for x in on] or [(b, "")]
    if rid and not out:
        return [], f"{rid} is no enabled radio of {' or '.join(bands)} MHz"
    return out, ""


def daemon_inst(rid: str, band: str = ""):
    """The Instance a radio's daemon launches as, `daemon@<rid>`. Its ownership record names the radio, so that one
    radio's daemon can be stopped alone. `band` is its radio row's."""
    return commands.Instance(rid, band=band)


def ensure_radio(svc, life, stack, comp, unit, label: str, lines: list, *, requested_target: str = "",
                 start_scope: str = "") -> bool:
    """Launch one radio's daemon (`unit` = (band, rid)) from its `launch_plan` and wait until it is READY; False when it
    is refused or fails. A band without a radio is refused with band_rid's reason. `lines` gets the outcome."""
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
    # Refused here without a signal: the process on that socket may be another daemon.
    if why := verify_identity(svc, rid):
        lines.append(f"  [fail] daemon {rid}: {why}")
        return False
    return True


def daemon_claimed(svc, band: str, rid: str) -> bool:
    """Whether an observed daemon process holds radio `rid` (without a rid: `band`). One with its own `--id` holds that
    radio, one without it holds its band, and one that cannot be told holds every radio."""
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
    """The key of a band's daemon sockets (CONF and data): the rid of its one enabled radio (`loraconf-<rid>.sock`).
    Without a hardware list it is the band itself (`loraconf<band>.sock`, which a daemon started without `--id` has). It
    is "" when a list exists and does not give the band one radio, so that no read or SET goes to the band's socket
    there. A key that is not a band passes through (a radio id)."""
    if not known_bands.is_known(band):
        return band
    state = radios.load(paths)
    if state.kind == radios.ABSENT:                      # no hardware list: the band socket
        return band
    t = radio_daemon.resolve_target(state, radio_models.load(), lambda _r, _m: True, band=band)
    return t.rid if t.outcome == "proceed" else ""


def socket_refusal(paths, band: str, rid: str = "") -> str:
    """Why `band` has no daemon socket (socket_key ""), naming the radios; "" when it has one. With `rid`: that this
    radio's daemon is not running."""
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
    """The RF log's path under logs/: a radio's `<rid>/rf-daemon.log` only below a real `logs/<rid>` directory, not
    through a link; PathContainmentError otherwise."""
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
    """The dashboard's daemon RF-log links for the radios of `band` (rflog.list_jobs). A logs/ that exists but cannot be
    listed is one entry that says so (`error`, no job)."""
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
    """After READY: why the socket's STATUS does not name this radio (`ID=`) and its binding (`BOUND=`), or ""."""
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
    """A band's radio as a message names it: its one enabled radio's id; with two or more, the band and their ids ("868
    (radios r1, r2)"); else the band."""
    key = key_for(paths, band)
    rids = [r.id for r in radios.load(paths).radios if r.enabled and r.band == band] if key == band else []
    return f"{band} (radios {', '.join(rids)})" if len(rids) > 1 else key


def claim_key(paths, band: str, prefix: str = "loraham.radio.") -> str:
    """The radio claim key of `band`: `prefix` and its one enabled radio's id, else the band (key_for)."""
    return f"{prefix}{key_for(paths, band)}"


def row_preset(paths, rid: str) -> str:
    """The daemon preset of radio `rid`'s row (its model variant), "" when it has none."""
    row = next((r for r in radios.load(paths).radios if r.id == rid), None)
    model = radio_models.load().get(row.model) if row else None
    v = radios.variant(row, model) if model else None
    return v.preset if v else ""


def chip_family(svc, rid: str):
    """The chip family of radio `rid` from its row's model variant; None when the hardware list has no such radio."""
    row = next((r for r in radios.load(svc._paths).radios if r.id == rid), None) if rid else None
    model = radio_models.load().get(row.model) if row else None
    v = radios.variant(row, model) if model else None
    return None if row is None else cfgmod.hw_preset_family(v.preset if v else "")


def link_kinds(c) -> dict:
    """A component row's link kinds: tunables give a config link; a start log lhpc captures (a non-interactive run) or a
    log the part declares gives a log link. The manifest's `show_config_link` and `show_log_link` decide when set."""
    return {"configurable": c.show_config_link if c.show_config_link is not None else bool(c.run_params or c.config_file),
            "writes_log": (c.show_log_link if c.show_log_link is not None
                           else bool(c.log_paths) or bool(c.run_argv and not c.interactive))}


def row_version(svc, c, cs) -> str:
    """The installed version of part `c` for its Home row, "" when none is known: the Meshtastic web client's recorded
    version; a binary's manifest pin_tag, only when it was built from this lhpc's pin; a checkout's `git describe`
    (`cs`: the part's ComponentStatus or None)."""
    if c.id == web_client.COMPONENT:
        return web_client.read_provenance(svc._paths).get("web_version", "")
    if cs is None:
        return ""
    if cs.source_state == SourceState.BINARY:
        return c.source.pin_tag if c.source and cs.source_head == c.source.pin_commit else ""
    return cs.source_version


def component_row(svc, c, *, state: str, note: str, interfaces: list, commands: dict, version: str = "") -> dict:
    """One component row of Home's cards, for an instance's rows and the band entries'. The caller passes what its scope
    reads: the state, the note, the client interfaces and the run commands (shown for an interactive part). `runnable`:
    the card may offer the part's own Run (optional_role). `has_password`: the component declares a UI password file;
    the file is not read here. `version`: row_version's answer."""
    return {"id": c.id, "name": c.name, "kind": c.kind.value, "optional": c.optional, "runnable": svc.optional_role(c) != "hidden",
            # Interactive components (GUI/CLI/REPL) are run by the operator, never by lhpc: the command to copy.
            "interactive": c.interactive, "commands": commands if c.interactive else {},
            "blocker": svc.install_blocker(c) if c.interactive else "",
            "has_password": bool(c.ui_password_file),
            **link_kinds(c), "state": state, "note": note, "interfaces": interfaces, "version": version}


STARTING_S = 60       # a just-launched part's missing listener reads 'starting' this long, not 'degraded'


def shown_state(svc, comp, run_state, endpoints, rid=None) -> str:
    """The state a Home row shows for an up part: 'booting' while a post-start runner of the part still applies
    settings; 'starting' when it is DEGRADED by absent TCP listeners only and its newest main launch record is less than
    STARTING_S old; else `run_state`. `rid` None = any radio. A display word only: start and stop do not read it."""
    if svc._component_booting(comp.id, rid):
        return "booting"
    if run_state == RunState.DEGRADED and all(o.spec.kind == "tcp" for o in endpoints or () if not o.present):
        times = [r["launched_at"] for r in svc._lifecycle().owned_records(comp.id, role="", rid=rid)
                 if isinstance(r.get("launched_at"), (int, float))]
        if times and 0 <= time.time() - max(times) < STARTING_S:
            return "starting"
    return run_state.value


def relocate_card_interfaces(rows: list) -> list:
    """Move each client interface whose endpoint names a `card_component` from its own row to that component's row of
    the same entry. Returns `rows`, changed in place."""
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
    """The name or call of instance `inst` of `stk` on its Home card: the instance's values of the stack's `card_ident`
    params in their order, empty ones dropped, joined with " · ". MeshCore follows its running mode: the chat node's
    name only while the companion runs, the repeater's name only in a repeater mode. A failing read gives ""."""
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
    """(shown state, own status) of part `c` running as instance `inst` (`cs`: its snapshot status): RUNNING, or
    DEGRADED when one of its own TCP listeners is absent (`listeners`: the caller's one tcp_listeners() snapshot). The
    own status is `cs` with this state and its own endpoints only."""
    eps = instances.endpoint_statuses(svc, cs, inst, listeners=listeners, resolve_owner=resolve_owner)
    st = RunState.DEGRADED if any(o.spec.kind == "tcp" and not o.present for o in eps) else RunState.RUNNING
    return shown_state(svc, c, st, eps, inst.rid), dataclasses.replace(cs, run_state=st, endpoints=eps)


def shown_signature(svc, snap) -> str:
    """The sorted `<row>=<state>` of every Home row whose shown state is not 'running', for the dash signature: Home
    reloads when one changes. The radio cards' rows are `<stack>@<rid>/<part>` for every part of a live instance
    ("stopped" when it does not run), the band cards' rows `<part>` for every up part of `snap`."""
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
    """Home's entry for each instance with a running part on a radio of `band`, with a row per component of its stack,
    then the Reticulum node's member radios. A component that runs as the instance has `_instance_state`'s state; one
    that does not is `stopped`, without interfaces, whatever `live` (the snapshot's component statuses) says of another
    instance."""
    from .status import component_note  # noqa: PLC0415 — status cycle
    on, out = {r.id for r in radios.load(svc._paths).radios if r.band == band}, []
    procs = instances.instance_processes(svc, svc._system.procfs.cmdlines()) if procs is None else procs
    listeners = None                                     # one /proc read for every row, once an instance runs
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
                    # the running mode, else the saved one
                    "mode": svc.meshcore_running_mode(inst) if stk.id == meshcore_mode.STACK_ID else "",
                    "ident": card_ident(svc, stk, inst), "license": stk.license})
    return out + reticulum_members.member_entries(svc, band)        # the node's member radios, one card each


def band_radios(svc, band: str) -> list:
    """Every enabled radio of `band`, each with its own daemon's view (its CONF socket) and start log (`log`); []
    without a valid list."""
    out = []
    for r in (r for r in radios.load(svc._paths).radios if r.enabled and r.band == band):
        v = daemon_control.read_view(svc._system, r.id)
        out.append({"rid": r.id, "name": r.name, "model": r.model, "reachable": v.reachable, "ready": v.ready,
                    "radio_state": v.radio_state, "log": start_log_name(svc.DAEMON_ID, band, r.id)})
    return out


def radio_endpoints(paths, specs) -> list:
    """Each `{rid}` endpoint once per enabled radio of the hardware list; every other endpoint unchanged."""
    rids = [r.id for r in radios.load(paths).radios if r.enabled]
    return [dataclasses.replace(s, address=s.address.replace("{rid}", rid))
            for s in specs for rid in (rids if "{rid}" in s.address else ("",))]


def client_instance(svc, comp, band: str, inst=None) -> tuple:
    """(instance, refusal) for a component's start. An `inst` with a radio is used as given. Without one, a daemon
    client (a run param whose default names `{rid}`) runs on the band's first enabled radio; any other component keeps
    the manifest's template values."""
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
    """Radio `row`'s dashboard entry from its band's rows `e` (service._band_entries): its own daemon view, the stacks
    running on it and those of the band without a radio, the stacks startable on it (also those that run on another
    radio only), its interactive apps, RF logs and conflicts."""
    rid, band, dv = row.id, row.band, daemon_control.read_view(svc._system, row.id)
    ch = svc.daemon_channel(band, rid) if dv.reachable else {}
    running = [x for x in e["running"] if x.get("rid") in (rid, "", None)]
    here = {x.get("sid", x["id"]) for x in running}                       # an instance's entry: id "<sid>@<rid>"
    elsewhere = [x.get("sid", x["id"]) for x in e["running"] if x.get("rid") and x.get("sid", x["id"]) not in here]
    startable = [x for x in e["startable"] + [e["entries"][sid] for sid in dict.fromkeys(elsewhere) if sid in e["entries"]]
                 if rid in instances.eligible(svc.stack(x["id"]), svc, instances.radios_able(svc, x["id"]))]   # an offer
    interactive = [x for x in e["interactive"] if rid in x.get("on_rids", ()) or "" in x.get("on_rids", ())
                   or (not x.get("on_rids") and rid in instances.eligible(svc.stack(x["id"]), svc,
                                                                          instances.radios_able(svc, x["id"])))]
    up, procs = dv.reachable, _daemon_procs_once(svc)
    own = any(p.rid == rid for p in procs)                                # this radio's own process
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
    """{rid: the command `comp`'s instance on that radio runs} for the radio cards `rids`. A radio its stack cannot
    address, and an instance whose settings file does not read, has a line that says why instead."""
    out = {}
    for rid in rids:
        inst, why = instances.copy_of(svc, svc.stack_of(comp.id) or comp.id, rid)
        try:
            out[rid] = svc.manual_start_command(comp, inst) if inst is not None else f"(no run command: {why})"
        except ConfigError as exc:                  # that instance's file does not read: the value says why
            out[rid] = f"(no run command: {exc})"
    return out


def strays(entries) -> list[dict]:
    """The stray rows of service._band_entries: {band, daemon, shared_with, rflogs} each."""
    return [{k: e[k] for k in ("band", "daemon", "shared_with", "rflogs")} for e in entries if e["stray"]]
