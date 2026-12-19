"""The daemon's own "Daemon radio parameters" page of one radio. It shows the values the radio uses now, and its form is acted
on only as the operator saw it: the form carries the stack and the values the page showed, and they are compared with now
under the radio's claim. A client stack's card and the CLI do not come here."""
from __future__ import annotations

from . import daemon_control, daemon_params, radio_start, reslock
from .service_base import ActionResult

comparable = daemon_control.comparable


def live_values(system, rid: str, view) -> dict:
    """{PARAM: value} radio `rid` uses now, from its STATUS (`view`) and `GET RADIO`; {} when it does not report them: no
    daemon, one before 1.5.0, a radio that is not READY. A value the daemon has none for (`-` or `?`, in FSK) is left out."""
    radio = daemon_control.read_radio(system, rid, view.status) if view.ready else {}
    if radio.get("RADIO", "").upper() != "READY":
        return {}
    now = {n: (radio if n in daemon_params.RADIO_PARAMS else view.status).get(n, "") for n in daemon_params.ALL_PARAMS}
    return {n: v for n, v in now.items() if v not in ("", "-", "?")}


def running_stack(svc, rid: str) -> str:
    """The client stack running on radio `rid` through its daemon, "" for none."""
    return next((s for s in svc.lora_clients_on(rid) if not radio_start.dp_target(svc, s, rid)[3]), "")


def add_live(svc, rid: str, page: dict) -> dict:
    """`page` (radio_start.params_view of the daemon) with the live values in its rows, in the spelling of an equal choice,
    saved value or default, and with what runs there and why a button is grey ("" = it is not)."""
    view = daemon_control.read_view(svc._system, rid, stats=False)
    live, stack = live_values(svc._system, rid, view), running_stack(svc, rid)
    for row in page["rows"]:
        if value := live.get(row["name"]):
            spelled = (*row["choices"], row["value"], row["default"])
            row["value"] = next((s for s in spelled if comparable(s) == comparable(value)), value)
            if row["choices"] and row["value"] not in row["choices"]:
                row["choices"].append(row["value"])
    why = "" if live else "The radio does not report its values."
    if why and stack:
        label = daemon_params.LABELS[stack]
        why += f" {label}'s saved values can be changed on {label}'s own page."
    page.update(live=bool(live), running=stack, apply_why=why, save_why=why if stack else "", can_apply=not why)
    return page


def changes(svc, target: str, rid: str, values: dict, shown: dict, action: str) -> tuple:
    """({PARAM: posted value that is not the shown one}, "") of the page's form for `action` (apply, save, reset), or ({}, why
    not). `shown`: the form's {"stack": ..., "values": {PARAM: ...}}, None for a field it does not carry. The caller holds
    the radio's claim."""
    page, seen = svc.daemon_params_view(target, rid=rid), shown["values"]
    stale = not page or shown["stack"] != page["running"] or (action != "reset" and any(
        seen.get(r["name"]) is None or comparable(seen[r["name"]]) != comparable(r["value"]) for r in page["rows"]))
    if stale:
        return {}, (f"What runs on {rid}, or its values, changed after this page was opened. Nothing was changed; here are "
                    "the current values.")
    if action == "reset":
        return {}, ""
    if why := page[f"{action}_why"]:
        return {}, why
    out = {n: v for n, v in values.items() if comparable(v) != comparable(seen[n])}
    return out, "" if out else f"Nothing to {action}: change a value first."


def _claimed(svc, target: str, rid: str, values: dict, shown: dict, action: str) -> tuple:
    """`changes` under the radio's claim, given back before the caller writes: LHPC takes the config lock before a claim."""
    try:
        with svc._keys_guard(action, target, ["claim." + radio_start.claim_key(svc._paths, rid)]):
            return changes(svc, target, rid, values, shown, action)
    except reslock.ResourceBusy as busy:
        return {}, f"radio {rid} is busy ({busy}); try again"


def save(svc, target: str, rid: str, values: dict, shown: dict) -> ActionResult:
    """Save on the page: the values changed on it, for the radio."""
    out, why = _claimed(svc, target, rid, values, shown, "save")
    return ActionResult(False, why) if why else svc.save_daemon_params(target, out, rid=rid)


def reset(svc, target: str, rid: str, shown: dict) -> ActionResult:
    """Reset on the page: clears the radio's saved values."""
    why = _claimed(svc, target, rid, {}, shown, "reset")[1]
    return ActionResult(False, why) if why else svc.reset_daemon_params(target, rid=rid)


def power_line(holder: str) -> str:
    """Why the page's Apply left POWER out while instance `holder` (`<sid>@<rid>`) runs (daemon_params.POWER_AT_START)."""
    label = daemon_params.LABELS[holder.partition("@")[0]]
    return (f"POWER: not sent or saved. {label} sets its own POWER at startup. Re-enter the desired value and press "
            f"Save {label} for the next start.")


def to_apply(svc, target: str, rid: str, values: dict, shown: dict) -> tuple:
    """({PARAM: canonical value}, "") Apply live sends for the page's form, or ({}, why): each is checked for the radio's chip
    and permission before the first SET."""
    out, why = changes(svc, target, rid, values, shown, "apply")
    chip, grant = radio_start.chip_family(svc, rid) or "", radio_start.effective_high_power(svc, rid)
    top = radio_start.power_window(svc, rid)[1]
    for name, value in out.items():
        if err := daemon_control.validate_set(name, value.strip(), chip, grant, top):
            return {}, f"{name}: {err}"
    return {n: daemon_control.canonical_value(n, v) for n, v in out.items()}, why
