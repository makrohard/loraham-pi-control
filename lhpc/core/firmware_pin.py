"""The MeshCom firmware at the user's own pin and address. The build of the QEMU node fetches the firmware itself, so both
go into the step that fetches it and, as recorded inputs, beside its image: another pin or address reads "not built".

In effect while the node is installed from source: the address on every lane, the pin on the lane Manual, which is the
lane of the node's own checkout. A binary holds the firmware of Known working."""
from __future__ import annotations

import dataclasses

from . import binary_receipt, manual_pin, source_registry, validators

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
