"""What an update shows before the question, and what refuses its apply when the box is no longer what was shown. An install
on the lane Manual shares the lines of the pins and their refusal. And the result of an update whose build is missing."""
from __future__ import annotations

from dataclasses import replace

from . import (
    firmware_pin,
    manual_pin,
    source_fs,
    stable_lane,
    stackupdates,
    version_pin,
)
from .service_base import ActionResult


def details(svc, items, sel: dict, refs: dict, kept: dict, warned: dict) -> list:
    """The lines of the dry run: what stays, the warnings, then one line per part. Reads the remotes (git ls-remote): not
    for a GET page. `kept` holds its target already."""
    out = [*kept.values(), *(ln for lines, _ in warned.values() for ln in lines)]
    for _, c in items:
        path, remote = c.source.path, svc._effective_remote(c)
        if path in kept:
            continue
        rec = manual_pin.record(svc, c)
        commit, label = manual_pin.target(svc.config(), svc.stacks(), c) if sel[path] == "manual" else _target(c, sel, refs)
        # The check answers for the lane of the record: with Manual on one side only, its words would name the wrong target.
        words = f"{stackupdates.entry_words(svc._update_probe(c, planned=refs.get(path)))} — " if (
            sel[path] == "manual") == (rec is not None and rec.selector == "manual") else ""   # planned: no second read
        if commit:
            out.append(f"  {c.id}: {words}{_pin_move(svc, c, rec, commit, label, remote)}{version_pin.on_manual(svc, c)}")
        else:
            out.append(f"  {c.id}: {words}this update fetches the {sel[path]} version from {remote or 'local checkout'}")
    manual = [c for _, c in items if sel[c.source.path] == "manual"]
    out += firmware_pin.alone(manual)
    for c in firmware_pin.with_node(svc, manual):
        out.append(f"  {c.id}: {manual_pin.target(svc.config(), svc.stacks(), c)[1]} from {svc._effective_remote(c)}, fetched by the build")
    return out + [f"  {cid}: built again, because of its firmware" for cid in firmware_pin.left(svc, items)]


def _target(comp, sel: dict, refs: dict) -> tuple:
    """The commit, with its label, that an update to its lane in `sel` brings a source with `keep_at_pin` to: the pin, or on
    Latest stable the version in `refs`. ("", "") on another lane, and for another source."""
    path, pin = comp.source.path, comp.source.pin_commit
    lanes = {"pinned": (pin, f"Known working {pin[:9]}"), "stable": refs[path].frozen()[0] if path in refs else ("", "")}
    return lanes.get(sel[path], ("", "")) if comp.keep_at_pin else ("", "")


def pins(svc, config, items, sel: dict, refs: dict, kept: dict, numbers) -> str:
    """What an update of `items` on the lanes `sel`, with `refs` (Latest stable's versions), `kept` (`update_gate`) and `numbers`
    (`version_pin.app_moves`), is confirmed for (`manual_pin.confirmation`). The dry run takes `config` before it reads what it
    shows: a pin saved in between is then refused, never confirmed unseen."""
    parts = [c for _, c in items if sel[c.source.path] == "manual"]
    back = manual_pin.taken_back(svc, [c for _, c in items if sel[c.source.path] != "manual"])
    back += [f"{c.id} from {getattr(rec, 'resolved_commit', '')} of {getattr(rec, 'remote', '')} to {commit} of "
             f"{config.remotes.get(c.id) or c.source.remote}, kept {c.source.path in kept}"
             for _, c in items if (commit := _target(c, sel, refs)[0]) for rec in [manual_pin.record(svc, c)]]
    return manual_pin.confirmation(config, svc.stacks(), [
        *parts, *firmware_pin.with_node(svc, parts)], back + version_pin.confirmed(svc, config, numbers))


def _pin_move(svc, comp, rec, commit: str, label: str, remote: str) -> str:
    src = svc._paths.resolve_source(comp.source.path)
    head = stable_lane.assess(svc._system.runner.run, src) if source_fs.source_present(svc._paths, src) else ""
    if head == commit and manual_pin.stands_at(rec, commit, remote):
        return f"at {label} from {remote or 'local checkout'}, nothing is fetched"
    return f"{f'from {head[:9]} to' if head else 'installs'} {label}, fetched from {remote or 'local checkout'}"


def _manual_parts(svc, stack_id: str | None, source: str) -> list:
    return [c for st in svc.stacks() if source == "manual" and stack_id in (None, "", st.id) for c in st.components if c.source]


def _install_moves(svc, config, stack_id: str | None, source: str, numbers) -> list:
    """Beside the pins: the parts that leave the lane Manual, and `numbers`."""
    switch = source != "manual" and stack_id and svc.on_binary_channel(stack_id)      # else a checkout that is there stays as it is
    return version_pin.confirmed(svc, config, numbers) + manual_pin.taken_back(
        svc, [c for c in svc.stack(stack_id).components if c.source] if switch else [])


def _install_details(svc, stack_id: str | None, source: str) -> list:
    """The commits an install on the lane Manual brings: of the sources that are not there yet, or, when it replaces the
    app's binary, of all of them."""
    out, switch = [], bool(stack_id) and svc.on_binary_channel(stack_id)
    for c in _manual_parts(svc, stack_id, source):
        commit, label = manual_pin.target(svc.config(), svc.stacks(), c)
        if commit and (switch or not source_fs.source_present(svc._paths, svc._paths.resolve_source(c.source.path))):
            out.append(f"  {c.id}: {label} from {svc._effective_remote(c) or 'local checkout'}{version_pin.on_manual(svc, c)}")
    return out


def with_pins(svc, stack_id: str | None, source: str, numbers, plan: ActionResult) -> ActionResult:
    """The dry run `plan` of an install with the commits of the lane Manual and their hash."""
    config = svc.config()
    pins = manual_pin.confirmation(config, svc.stacks(), _manual_parts(svc, stack_id, source), _install_moves(svc, config, stack_id, source, numbers))
    return replace(plan, details=[*plan.details, *_install_details(svc, stack_id, source)], data={**plan.data, "pins": pins})


def install_refusal(svc, config, stack_id: str | None, source: str, numbers, retry: str, expected: str | None) -> ActionResult | None:
    """The refusal of an install that would bring other pins than the confirmed ones (None: not asked). `config`: the one
    the installer took before the commits were read; the one of now came after them."""
    parts = _manual_parts(svc, stack_id, source)
    if expected is None or all(expected == manual_pin.confirmation(c, svc.stacks(), parts, _install_moves(svc, c, stack_id, source, numbers))
                               for c in (config, svc.config())):
        return None
    return pins_refusal("install", stack_id or "", retry.removesuffix(" --yes"),
                        _install_details(svc, stack_id, source) + version_pin.app_plan(svc, numbers))


def heads_refusal(target: str, retry: str, affected: set, warned: dict, expected: dict | None) -> ActionResult | None:
    """The refusal of an update whose checkouts are not at the HEADs that the confirmed warnings named (`expected`: per
    source path; None: not asked)."""
    if expected is None:
        return None
    now = {p: head for p, (_, head) in warned.items()}
    moved = [p for p in sorted(set(now) | set(expected) & affected) if expected.get(p) != now.get(p, "")]
    return ActionResult(False, f"Refusing to update '{target or 'all'}': the checkout changed after the warning you "
                        "confirmed; nothing was changed.", details=[
                            f"  {p}: HEAD is now {now.get(p, '')[:9] or 'unwarned'}" for p in moved],
                        next_commands=[retry]) if moved else None


def pins_refusal(op: str, target: str, retry: str, lines: list) -> ActionResult:
    """The refusal when a version or an address is another one than the confirmed plan had; `lines`: the plan of now."""
    return ActionResult(False, f"Refusing to {op} '{target or 'all'}': a version, its address or the lane of a part changed after the plan you "
                        "confirmed; nothing was changed.", details=lines, next_commands=[retry], data={"pins_changed": True})


def needs_rebuild(target: str, sids, why: str, details=()) -> ActionResult:
    """The result `needs-rebuild`: the update activated new sources, but a stack they feed is not built (its build
    failed, or could not be started). The previous version is not restored: its build was in the replaced source
    tree. `lhpc build <stack> --yes` resolves it."""
    sids = list(sids)
    who = ", ".join(f"'{sid}'" for sid in sids)
    return ActionResult(
        False, f"Update applied for '{target or 'all'}' — needs-rebuild: {who} {why}, so it "
               "cannot start until it builds: "
               + "; ".join(f"lhpc build {sid} --yes" for sid in sids),
        details=list(details), next_commands=[f"lhpc build {sid} --yes" for sid in sids],
        data={"needs_build": sids, "state": "needs-rebuild"})
