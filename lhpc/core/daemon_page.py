"""The daemon's own "Daemon radio parameters" page of one radio. It shows the values the radio uses now, and its form is acted
on only as the operator saw it: the form carries the stack and the values the page showed, and they are compared with now
under the radio's claim (Reset and the one-value Apply: the stack alone). A client stack's card and the CLI do not come here."""
from __future__ import annotations

from . import daemon_control, daemon_params, radio_start, reslock, reticulum_members
from .service_base import ActionResult

comparable = daemon_control.comparable
_KEPT = ("POWER", "FREQ")                   # the radio rows a change of MODE keeps, POWER first: it stands when a later step fails
_ROWS = {"LORA": ("POWER", *daemon_params.RADIO_PARAMS[1:-1]), "FSK": (*_KEPT, "PREAMBLE", "SYNC")}    # those each MODE has
STALE = "page-out-of-date"                  # data["reason"] of a form whose page is out of date
STACK_ALONE = ("reset", "apply one")        # the actions that compare the stack the page showed, not its values
NOTHING = {"apply": "Nothing to apply: change a value first.",
           "save": "Nothing to save: change or apply a value on this page first."}


def live_values(system, rid: str, view) -> dict:
    """{PARAM: value} radio `rid` uses now, from its STATUS (`view`) and `GET RADIO`; {} when it does not report them: no
    daemon, one before 1.5.0, a radio that is not READY. A value the daemon has none for (`-` or `?`, in FSK) is left out."""
    radio = daemon_control.read_radio(system, rid, view.status) if view.ready else {}
    if radio.get("RADIO", "").upper() != "READY":
        return {}
    now = {n: (radio if n in daemon_params.RADIO_PARAMS else view.status).get(n, "") for n in daemon_params.ALL_PARAMS}
    return {n: v for n, v in now.items() if v not in ("", "-", "?")}


def _taken(mode: str, values: dict) -> dict:
    """The `values` that go in the SET of `mode`, in the order of the line: those that MODE has."""
    return {n: values[n] for n in _ROWS.get(mode.strip().upper(), ()) if n in values}


def _set_mode(svc, band: str, rid: str, mode: str, typed: dict) -> tuple:
    """A SET of MODE on radio `rid`: (ok, confirmed, detail). MODE puts the radio on the daemon's start values, also when it
    stays the same. So the ones in effect go in the same SET, with the `typed` ones in their place: all of them when MODE
    stays the same, POWER and FREQ alone when it changes, as the others mean something else then. MODE is not sent when one of
    them is not known (in FSK PREAMBLE and SYNC may have no value), or when the radio may not have that POWER. A daemon
    before 1.5.0 reports none and gets MODE and `typed`."""
    view = daemon_control.read_view(svc._system, rid, stats=False)
    if not view.ready:
        return False, False, f"not sent: radio {rid} is not READY ({view.radio_state or view.error})"
    live = live_values(svc._system, rid, view)
    keep = _ROWS.get(live.get("MODE"), ()) if live.get("MODE") == mode.strip().upper() else _KEPT
    needed = {"MODE", *(_KEPT if live.get("MODE") == "FSK" else keep)}
    if "RADIOERR" in view.status and not live.keys() >= needed:
        return False, False, (f"not sent: {rid} did not report its radio values, and MODE alone would put it on the daemon's "
                              "start values. Try again.")
    line = _taken(mode, {n: v for n, v in live.items() if n in keep} | typed)
    if "POWER" in line and (err := svc._live_power_error(band, line["POWER"], view.status, rid)):
        return False, False, f"not sent: {err}"
    return daemon_control.apply_set(svc._system, rid, "MODE", mode, line)


def preamble_follows(svc, rid: str, name: str) -> bool:
    """Whether a live SET of `name` on radio `rid` takes a PREAMBLE along: SF or BW while Reticulum runs there with RNode
    framing. With one that is too short now the radio would miss most of what RNodes send, until Reticulum connects to it
    again."""
    return name.upper() in ("SF", "BW") and running_stack(svc, rid) == "reticulum" and reticulum_members.framed(svc, rid)


def along_note(svc, rid: str, name: str) -> str:
    """What the terminal's question says of `_along`: without a number, as the radio can change before the yes."""
    return ", and the PREAMBLE for it if the radio reports its SF and BW" if preamble_follows(svc, rid, name) else ""


def _along(svc, rid: str, name: str, value: str) -> dict:
    """{"PREAMBLE": symbols} for the SET of `name`, with the radio's present value of the other one of SF and BW; {} when none
    goes along or the radio reports no LoRa values."""
    if not preamble_follows(svc, rid, name):
        return {}
    now = live_values(svc._system, rid, daemon_control.read_view(svc._system, rid, stats=False)) | {name.upper(): value}
    return {"PREAMBLE": daemon_params.reticulum_preamble(now["SF"], now["BW"], True)} if now.keys() >= {"SF", "BW"} else {}


def set_one(svc, band: str, rid: str, name: str, value: str) -> tuple:
    """One live SET on radio `rid`, from the terminal or the Apply beside a row: (ok, confirmed, detail, the "PARAM=value" it
    was for, with what went `_along`). It holds what Apply live holds, from the reading to the answer: a second one meanwhile
    waits or is refused as busy."""
    target, line = svc.DAEMON_STACK_ID, {name.upper(): value.upper()}
    try:
        with svc._keys_guard("apply", target, [f"lifecycle.{target}", "claim." + radio_start.claim_key(svc._paths, rid)]):
            if name.upper() == "MODE":
                answer = _set_mode(svc, band, rid, value, {})
            else:
                line |= (along := _along(svc, rid, name, value))
                answer = daemon_control.apply_set(svc._system, rid, name, value, along)
    except reslock.ResourceBusy as busy:
        answer = False, False, f"not sent: radio {rid} is busy ({busy}); try again"
    except reslock.LockOpenError as exc:                    # a full or read-only disk
        answer = False, False, f"not sent to radio {rid} ({exc})"
    return *answer, " ".join(f"{n}={v}" for n, v in line.items())


def set_all(svc, band: str, rid: str, values: dict):
    """Apply live of `values` on radio `rid`: ([PARAM, ...], (ok, confirmed, detail)) of each SET, with the names from
    `values` alone. MODE's has the radio rows of `values` that go with it, SF's and BW's the PREAMBLE that goes `_along` when
    `values` has none, each other SET one value. After a MODE that failed the radio rows left are not sent: LoRa ones typed
    beside FSK, which a radio that is still in LoRa would take."""
    line, failed = _taken(values["MODE"], values) if "MODE" in values else {}, False
    for name, value in values.items():
        if name == "MODE":
            answer = _set_mode(svc, band, rid, value, line)
            failed = not answer[0]
            yield [name, *line], answer
        elif failed and name in daemon_params.RADIO_PARAMS and name not in line:
            yield [name], (False, False, f"not sent, because MODE={values['MODE']} failed")
        elif name not in line:
            along = {} if "PREAMBLE" in values else _along(svc, rid, name, value)
            yield [name], (daemon_control.apply_set(svc._system, rid, name, value, along) if along
                           else svc._apply_daemon_param(band, name, value, rid))


def running_stack(svc, rid: str) -> str:
    """The client stack running on radio `rid` through its daemon, "" for none."""
    return next((s for s in svc.lora_clients_on(rid) if not radio_start.dp_target(svc, s, rid)[3]), "")


def _live_only(status: dict) -> list[dict]:
    """The rows of the settings LHPC keeps no value for (daemon_params.LIVE_ONLY), with the values of the daemon's STATUS
    ("" for one it does not report)."""
    specs = daemon_control.allowed_settings()
    return [{"name": n, "desc": desc, "value": status.get(n, ""), "choices": specs[n].get("choices", []),
             "num": {k: specs[n][k] for k in ("min", "max") if k in specs[n]}} for n, desc in daemon_params.LIVE_ONLY.items()]


def add_live(svc, rid: str, page: dict) -> dict:
    """`page` (radio_start.params_view of the daemon) with the live values in its rows, in the spelling of an equal choice,
    saved value or default, and with what runs there and why a button is grey ("" = it is not). A row's `shown`: the value
    the page opens with; `live`: the radio reports it. `daemon`: the radio's daemon as it answered, `live_only`: its rows
    with the one-value Apply alone, `put_back`: that the stack puts its own POWER back ("" = it does not)."""
    view = daemon_control.read_view(svc._system, rid, stats=False)
    live, stack = live_values(svc._system, rid, view), running_stack(svc, rid)
    for row in page["rows"]:
        if value := live.get(row["name"]):
            spelled = (*row["choices"], row["value"], row["default"])
            row["value"] = next((s for s in spelled if comparable(s) == comparable(value)), value)
            if row["choices"] and row["value"] not in row["choices"]:
                row["choices"].append(row["value"])
        row.update(shown=row["value"], live=bool(value))
    why = "" if live else "The radio does not report its values."
    if why and stack:
        label = daemon_params.LABELS[stack]
        why += f" {label}'s saved values can be changed on {label}'s own page."
    page.update(live=bool(live), running=stack, running_label=daemon_params.LABELS.get(stack, ""), apply_why=why,
                save_why=why if stack else "", can_apply=not why, daemon=view, live_only=_live_only(view.status),
                put_back=daemon_params.put_back_line(stack, "POWER"))
    return page


def hand_on(shown: dict, rid: str, applied: dict, reset: str = "") -> str:
    """What an action leaves for the page it returns to: the values `applied` on it so far, or whose defaults a Reset
    gave back (`reset`: the daemon or the stack), with the stack and the radio it was for; "" for nothing."""
    pairs = [f"reset:{reset}"] if reset else [f"{n}:{v.strip()}" for n, v in applied.items()]
    return ",".join([f"{shown['stack']}@{rid}", *pairs]) if pairs else ""


def _stack_fill(svc, sid: str, rid: str) -> dict:
    """{PARAM: value} the card of `<sid>@<rid>` shows now, without the rows the stack sets itself."""
    rows = radio_start.params_view(svc, sid, rid).get("rows", ())
    return {r["name"]: r["value"] for r in rows if r["value"] and not r["app_owned"]}


def returned(svc, page: dict, left: str) -> dict:
    """`page` as an action of its own form returns to it (`left`: what `hand_on` gave). After a Reset the fields hold the
    daemon's defaults, or what the stack starts with (`_stack_fill`). A value applied on it is marked while it is still
    shown, for the same stack on the same radio."""
    if page.get("is_daemon"):
        where, *pairs = left.split(",")
        pairs = pairs if where == f"{page['running']}@{page['rid']}" else []
        applied = dict(p.split(":", 1) for p in pairs if ":" in p)
        page["reset"] = whose = applied.pop("reset", "")
        own = whose and not svc._is_daemon_target(whose)
        fill = _stack_fill(svc, whose, page["rid"]) if own else {r["name"]: r["default"] for r in page["rows"]} if whose else {}
        for row in page["rows"]:
            row["applied"] = row["name"] in applied and comparable(applied[row["name"]]) == comparable(row["shown"])
            row["value"] = fill.get(row["name"], row["value"])
    return page


def changes(svc, target: str, rid: str, values: dict, shown: dict, action: str) -> tuple:
    """(page, picked, None) of the page's form for `action` (apply, apply one, save, reset), or (page, {}, the refusal).
    `picked`: {PARAM: posted value} changed on the page and, for a Save, marked on it as applied. `shown`: the form's {"stack": ...,
    "values": {PARAM: ...}, "applied": {PARAM: ...}}, None for a field it does not carry. `target`: the daemon, or the
    running stack of Save <stack> or Stack defaults. The caller holds the radio's claim."""
    page, seen, applied = svc.daemon_params_view(svc.DAEMON_STACK_ID, rid=rid), shown["values"], shown["applied"]
    own = not svc._is_daemon_target(target)                                   # Save <stack> or Stack defaults
    if (not page or shown["stack"] != page["running"] or (own and target != page["running"]) or (action not in STACK_ALONE and any(
            r["name"] not in values or r["name"] not in seen or comparable(seen[r["name"]]) != comparable(r["shown"])
            for r in page["rows"]))):
        return page, {}, ActionResult(False, f"What runs on {rid}, or its values, changed after this page was opened. Nothing "
                                      "was changed; here are the current values.", data={"reason": STALE})
    if action in STACK_ALONE:
        return page, {}, None
    if why := page[f"{action}_why"]:
        return page, {}, ActionResult(False, why)
    picked = {n: v for n, v in values.items() if comparable(v) != comparable(seen[n])
              or (action == "save" and n in applied)}
    return page, picked, None if picked or own else ActionResult(False, NOTHING[action])


def _claimed(svc, target: str, rid: str, values: dict, shown: dict, action: str) -> tuple:
    """`changes` under the radio's claim, given back before the caller writes: LHPC takes the config lock before a claim."""
    try:
        with svc._keys_guard(action, target, ["claim." + radio_start.claim_key(svc._paths, rid)]):
            return changes(svc, target, rid, values, shown, action)
    except reslock.ResourceBusy as busy:
        return {}, {}, ActionResult(False, f"radio {rid} is busy ({busy}); try again")
    except reslock.LockOpenError as exc:                    # a full or read-only disk
        return {}, {}, ActionResult(False, f"radio {rid}: nothing was changed ({exc})")


def _as_own(svc, sid: str, rid: str, page: dict, values: dict, picked: dict) -> tuple:
    """({PARAM: value} Save <stack> hands to the save of `<sid>@<rid>`, a line per value it leaves out): the stack's two
    frequencies when they differ; POWER and a value the radio does not report, unless `picked`."""
    label, split = daemon_params.LABELS[sid], radio_start.split_freq(svc, sid, rid)
    saved = {r["name"]: r["value"] for r in radio_start.params_view(svc, sid, rid)["rows"]}
    out, lines = {}, []
    for n, live in ((r["name"], r["live"]) for r in page["rows"]):
        if n == "FREQ" and split:
            lines.append(f"FREQ: not saved, {label} has RX {split[0]} and TX {split[1]}. Change them in {label}'s Settings.")
        elif n in picked or (live and n != "POWER") or n in daemon_params.APP_SETS.get(sid, ()):
            out[n] = values[n]
        else:
            lines.append(f"{n}: not changed here, {saved[n] or 'the default'}{' dBm' if n == 'POWER' else ''} stays saved.")
    return out, lines


def save(svc, target: str, rid: str, values: dict, shown: dict) -> ActionResult:
    """Save (global): what was changed or applied on the page, for the radio. Save <stack> (`target`): the shown values as the
    running stack's own; a joined Reticulum radio is not reloaded."""
    page, picked, refused = _claimed(svc, target, rid, values, shown, "save")
    if refused:
        return refused
    lines, start = [], "start"
    if svc._is_daemon_target(target):
        res = svc.save_daemon_params(target, picked, rid=rid)
        named = ": " + ", ".join(f"{n} {v.strip() or 'cleared'}" for n, v in picked.items())
    else:
        out, lines = _as_own(svc, target, rid, page, values, picked)
        res, named = svc.save_daemon_params(target, out, rid=rid, reload=False), ""
        start = "start or connect" if target in daemon_params.SAVE_ONLY else start
    if not res.ok:
        return res
    return ActionResult(True, " ".join([f"{res.summary}{named}. Used from the next {start}; the radio keeps its current values.",
                                        *lines]), data=res.data)


def reset(svc, target: str, rid: str, shown: dict) -> ActionResult:
    """Daemon defaults: clears the radio's saved values. Stack defaults (`target`: the running stack): what the Reset of its
    own card does, but a joined Reticulum radio is not reloaded, which would send to the radio."""
    if refused := _claimed(svc, target, rid, {}, shown, "reset")[2]:
        return refused
    res = svc.save_daemon_params(target, radio_start.reset_values(svc, target, rid), rid=rid, reload=False)
    if not res.ok:
        return res
    if svc._is_daemon_target(target):
        return ActionResult(True, f"Cleared the values saved for {rid}. The fields show the daemon's defaults; nothing was sent "
                            "to the radio.", data=res.data)
    label, rows = daemon_params.LABELS[target], radio_start.params_view(svc, target, rid)["rows"]
    lines = [f"POWER: {r['value']} dBm, the value saved for {rid}." for r in rows if r["name"] == "POWER" and r["value"] != r["default"]]
    if left := [r["name"] for r in rows if r["app_owned"]]:
        lines.append(f"{', '.join(left)}: not changed here, {daemon_params.setter(target)} sets {'them' if left[1:] else 'it'}.")
    return ActionResult(True, f"{label}'s saved values for {rid} are its defaults again. The fields show what {label} starts with; "
                        "nothing was sent to the radio.", details=lines, data=res.data)


def apply_one(svc, rid: str, name: str, value: str, shown: dict) -> ActionResult:
    """The Apply beside one row: `name`=`value` goes to the radio at once, changed or not, and is not saved. It holds what
    Apply live holds until the answer is there."""
    target = svc.DAEMON_STACK_ID
    try:
        with svc._keys_guard("apply", target, [f"lifecycle.{target}", "claim." + radio_start.claim_key(svc._paths, rid)]):
            refused = changes(svc, target, rid, {}, shown, "apply one")[2]
            if refused:
                return refused
            res = svc.daemon_set(rid, name, value.strip(), apply=True)
    except reslock.ResourceBusy as busy:
        return ActionResult(False, f"radio {rid} is busy ({busy}); try again")
    except reslock.LockOpenError as exc:
        return ActionResult(False, f"radio {rid}: nothing was sent to it ({exc})")
    sure = res.ok and res.data.get("confirmed")
    lines = [] if sure else list(res.details)
    if res.ok and (back := daemon_params.put_back_line(shown["stack"], name)):
        lines.append(back)
    return ActionResult(res.ok, res.summary, details=lines, data={"confirmed": bool(sure)})


def power_line(holder: str) -> str:
    """Why the page's Apply left POWER out while instance `holder` (`<sid>@<rid>`) runs (daemon_params.AT_START)."""
    label = daemon_params.LABELS[holder.partition("@")[0]]
    return (f"POWER: not sent or saved. {label} sets its own POWER at startup. Re-enter the desired value and press "
            f"Save {label} for the next start.")


def to_apply(svc, target: str, rid: str, values: dict, shown: dict) -> tuple:
    """({PARAM: canonical value}, None) Apply live sends for the page's form, or ({}, the refusal): each is checked for the
    radio's chip and permission before the first SET."""
    _page, out, refused = changes(svc, target, rid, values, shown, "apply")
    chip, grant = radio_start.chip_family(svc, rid) or "", radio_start.effective_high_power(svc, rid)
    top = radio_start.power_window(svc, rid)[1]
    for name, value in out.items():
        if err := daemon_control.validate_set(name, value.strip(), chip, grant, top):
            return {}, ActionResult(False, f"{name}: {err}")
    return {n: daemon_control.canonical_value(n, v) for n, v in out.items()}, refused
