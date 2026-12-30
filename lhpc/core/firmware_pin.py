"""The MeshCom firmware at the user's own pin and address. The build of the QEMU node fetches the firmware itself, so both
go into the step that fetches it and, as recorded inputs, beside its image: another pin or address reads "not built".

In effect while the node is installed from source: the address on every lane, the pin on the lane Manual, which is the
lane of the node's own checkout. A binary holds the firmware of Known working."""
from __future__ import annotations

import dataclasses

from . import (
    binary_receipt,
    manual_pin,
    runtime_fs,
    source_registry,
    stable_lane,
    validators,
)
from .paths import PathContainmentError

STACK, NODE, FIRMWARE = "meshcom", "meshcom-qemu", "meshcom-firmware"


def in_effect(svc, base: tuple) -> tuple[str, str]:
    """(the user's pin, the user's address) that a build of the node uses; "" = the manifest's. `base`: the stacks."""
    config = svc.config()
    if FIRMWARE not in config.pins and FIRMWARE not in config.remotes:             # nearly every box: no file is read
        return "", ""
    parts = {c.id: c for st in base if st.id == STACK for c in st.components}
    if not {NODE, FIRMWARE} <= parts.keys() or binary_receipt.receipt_state(svc._paths, STACK)[0] == "valid":
        return "", ""
    source, pin = parts[FIRMWARE].source, ""
    if source_registry.recorded_selector(svc._paths, parts[NODE].source.path, "") == "manual":
        pin = manual_pin.pin_of(config, base, parts[FIRMWARE])
    try:
        remote = validators.remote_url(config.remotes.get(FIRMWARE, ""))
    except validators.ValidationError:                                             # edited by hand; Update names it
        remote = ""
    same = source_registry.norm_remote(remote) == source_registry.norm_remote(source.remote)
    return "" if pin == source.pin_commit else pin, "" if same else remote


def alone(parts) -> list:
    """The line of a plan that takes the firmware to Manual without the node, which alone decides whether it is built so."""
    ids = {c.id for c in parts}
    return [f"  {FIRMWARE} is built with the QEMU node and follows its lane: choose Manual there or at the app"] if (
        FIRMWARE in ids and NODE not in ids) else []


def with_node(svc, parts) -> list:
    """The firmware, when the node is updated without it: the node's build fetches it, so its commit is confirmed too."""
    ids = {c.id for c in parts}
    return [c for st in svc.stacks() if st.id == STACK for c in st.components
            if c.id == FIRMWARE and NODE in ids and FIRMWARE not in ids]


def stacks_of(svc, base: tuple) -> tuple:
    """`base` with the firmware's pin and address in effect in the node's build. One request reads them once."""
    pin, remote = svc._request_memo(("firmware-pin",), lambda: in_effect(svc, base))
    if not (pin or remote):
        return base
    return tuple(dataclasses.replace(st, components=tuple(
        _at(c, pin, remote) if c.id == NODE else c for c in st.components)) if st.id == STACK else st for st in base)


def _at(comp, pin: str, remote: str):
    def step_at(step: dict) -> dict:
        argv = list(step.get("argv", ()))
        for option, own in (("--ref", pin), ("--src", remote)):
            if own and option in argv:
                argv[argv.index(option) + 1] = own
        return {**step, "argv": argv}
    return dataclasses.replace(
        comp, build_steps=tuple(step_at(s) for s in comp.build_steps),
        build_inputs=(*comp.build_inputs, *((name, own) for name, own in (("firmware-pin", pin), ("firmware-remote", remote)) if own)))


def current(svc, comp) -> bool:
    """The build of MeshCom's node holds the firmware that its setup step names now. False offers a build: not on a binary,
    which holds its own, and on Known working and Manual only where git shows that the next update keeps the node's commit."""
    if comp.id != NODE or svc.on_binary_channel(STACK):
        return True
    source = svc._paths.resolve_source(comp.source.path)
    ref = next((s["argv"][s["argv"].index("--ref") + 1] for s in comp.build_steps if "--ref" in s.get("argv", ())), "")
    try:
        if runtime_fs.read_text_regular(svc._paths, source / ".run/meshcom-source.sha", max_bytes=100).strip() == ref:
            return True
    except (OSError, PathContainmentError):
        return True                                    # no record: nothing to compare
    run, rec = svc._system.runner.run, manual_pin.record(svc, comp)
    installed = stable_lane.assess(run, source)
    if rec is not None and rec.selector == "manual":                               # not at your pin: the update moves it there
        return installed != manual_pin.target(svc.config(), svc.stacks(), comp)[0]
    if rec is None or rec.selector != "pinned":
        return False
    # On Known working an update keeps a node that already contains the pin, by the history copy that it fetched, if that
    # can be read; None = git cannot tell.
    try:
        copy = stable_lane.held_copy(run, svc._paths, svc._effective_remote(comp), comp.source.lane_branch("pinned"), installed)
    except (OSError, PathContainmentError):
        copy = None
    return stable_lane.contains(run, copy, source, installed, comp.source.pin_commit) is not True


def left(svc, items) -> dict:
    """{the node: its stack} when it is among an update's `items` and is to be built though its source may stay."""
    return {c.id: s.id for s, c in items if c.id == NODE and not current(svc, c)}
