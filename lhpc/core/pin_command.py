"""`lhpc pin`: show, set and clear the user's own pins of the lane Manual (manual_pin.py). A save goes the way of the
console's page (`save_config_bundle`), with its lookup and its refusals."""
from __future__ import annotations

from . import manual_pin, source_registry, validators, version_pin
from .firmware_pin import FIRMWARE, NODE
from .service_base import ActionResult


def _pinnable(comps) -> list:
    return [c for c in comps if (c.source and c.source.remote) or version_pin.is_numbered(c.id)]


def _repositories(svc, comps) -> list:
    """The repositories of `comps`, each as the list of its parts, in manifest order."""
    groups: dict = {}
    for comp in _pinnable(comps):
        group = manual_pin.repository(svc.stacks(), comp)
        groups.setdefault(tuple(c.id for c in group), group)
    return list(groups.values())


def _lines(svc, group: list) -> list:
    comp, config = group[0], svc.config()
    kind = "version" if version_pin.is_numbered(comp.id) else "commit"
    if own := manual_pin.saved(config, svc.stacks(), comp):
        pin = f"{kind} {own}"
    else:
        known = version_pin.wanted(svc, comp.id)[0] if version_pin.is_numbered(comp.id) else comp.source.pin_commit
        kind = "commit" if validators.is_hex(known, 40) else kind        # also of a part whose own pin is a version
        pin = f"none (Known working: {kind} {known})" if known else "none (the newest commit of its default branch)"
    lines = [f"  {', '.join(c.id for c in group)}", f"      pin:     {pin}"]
    addresses: dict = {}                                      # one, until parts that have their own are saved again
    for c in group if comp.source else ():
        address = svc._effective_remote(c)
        addresses.setdefault(source_registry.norm_remote(address), (address, []))[1].append(c)
    for norm, (address, parts) in addresses.items():
        own_address = "" if norm == source_registry.norm_remote(parts[0].source.remote) else " (your own)"
        whose = f" for {', '.join(c.id for c in parts)}" if len(addresses) > 1 else ""
        lines.append(f"      address: {address}{own_address}{whose}")
    return lines


def show(svc, target: str = "") -> ActionResult:
    """Each repository with its parts, pin and address: all of them, those of a stack, or that of one part."""
    stack = svc.stack(target) if target else None
    comps = [c for st in svc.stacks() if stack is None or st.id == target for c in st.components
             if stack is not None or target in ("", c.id)]
    groups = _repositories(svc, comps)
    if not groups:
        return _no_part(target)
    pinned = sum(bool(manual_pin.saved(svc.config(), svc.stacks(), g[0])) for g in groups)
    return ActionResult(True, f"your pins for the lane Manual: {pinned} set, {len(groups) - pinned} empty",
                        details=[line for group in groups for line in _lines(svc, group)])


def _no_part(target: str) -> ActionResult:
    return ActionResult(False, f"'{target}' has no pin: it is no repository and no download of LHPC", next_commands=["lhpc pin"])


def save(svc, target: str, pin: str) -> ActionResult:
    """Save `pin` for the part `target`, "" clears it. A stack's name does for its part when it has one repository alone."""
    parts = {c.id: (st, c) for st in svc.stacks() for c in _pinnable(st.components)}
    if target not in parts:
        stack = svc.stack(target)
        groups = _repositories(svc, stack.components) if stack else []
        if not groups:
            return _no_part(target)
        if len(groups) > 1:
            return ActionResult(False, f"'{target}' has several repositories: name one of its parts",
                                details=[f"  {c.id}" for c in _pinnable(stack.components)])
        target = _pinnable(stack.components)[0].id
    stack, comp = parts[target]
    res = svc.save_config_bundle(stack.id, pins={target: pin})
    details = [f"  {d}" for d in res.details]
    if not res.ok:                                             # "saved, but not safely on disk" is one of them
        return ActionResult(False, res.summary.replace(f"Config not saved for '{stack.id}'", f"Pin of '{target}' not saved")
                            .replace(f"Config saved for '{stack.id}'", f"Pin of '{target}' saved"), details=details)
    if not pin.strip():
        return ActionResult(True, f"Pin of '{target}' cleared.",
                            details=[*details, *_lines(svc, manual_pin.repository(svc.stacks(), comp)),
                                     "  The lane Manual installs that from the next update on."])
    if comp.source is None:                                    # a download goes alone, beside the app that is there
        command = f"install {comp.id if svc.is_installed(stack.id) else stack.id}"
    else:
        builder = next(c for c in stack.components if c.id == (NODE if comp.id == FIRMWARE else comp.id))
        command = f"update {builder.id}" if svc._source_present(builder) else f"install {stack.id}"
    return ActionResult(True, f"Pin of '{target}' saved.",
                        details=[*details, "  Nothing changes on the box until the lane Manual installs it."],
                        next_commands=[f"lhpc {command} --source manual"])
