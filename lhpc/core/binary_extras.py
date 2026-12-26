"""The sources a binary install adopts beside its artifact (meshtastic's bridge).

A stack's artifact covers some of its components; a component another one names by `backend_depends` and the
artifact does not cover is installed from source at its manifest pin, on the lane Manual at the user's pin, and builds
like any source. The one definition (`components`) serves install, update, build and their remedies; `adopt` is the
install's own step (it also builds them, outside auto-install, which builds them as its own rows);
`follow` then brings the downloaded parts to their version numbers (version_pin.py); `channel_update` is
the part of an update that has to do with a binary; `build_block_reason` is the one build gate of `lhpc build` and the
console's build job.
"""
from __future__ import annotations

import contextlib
import dataclasses

from . import (
    build_plan,
    instances,
    manual_pin,
    reslock,
    update_plan,
    version_pin,
    web_client,
)
from .service_base import ActionResult, AdmissionRefused


def components(svc, stack_id: str) -> tuple:
    """The components of `stack_id` a binary install adopts from source at their manifest pin: named by a
    component's `backend_depends` (any backend: install reads no radio config), pinned, and not covered by the
    stack's artifact."""
    st, spec = svc.stack(stack_id), svc.binary_spec(stack_id)
    if st is None or spec is None:
        return ()
    named = {d for c in st.components for d in instances.backend_extra(c, {b for b, _ in c.backend_depends})}
    return tuple(c for c in st.components
                 if c.id in named and c.source and c.source.pin_commit and c.id not in spec.covers)


def build_block_reason(svc, target: str) -> str:
    """Why `target` cannot build on the binary channel, or "" when it builds: the stack and what its artifact covers
    have no source tree to build from; the web client and `components` build like any source."""
    sid = svc.stack_of(target) or target
    blk = svc.binary_block_reason(sid, "build")
    if not blk or target == web_client.COMPONENT or target in {c.id for c in components(svc, sid)}:
        return ""
    return blk


def on_manual(svc, stack_id: str) -> bool:
    """A part beside the binary of `stack_id` is recorded on the lane Manual."""
    return version_pin.follows(svc, stack_id) or any((rec := manual_pin.record(svc, c)) and rec.selector == "manual" for c in components(svc, stack_id))


@dataclasses.dataclass(frozen=True)
class Parts:
    """What a binary install brings beside its artifact, read once before the artifact is touched (`plan`)."""
    lane: str               # the lane asked for: "binary", "manual", or "" for a plain update
    parts: tuple = ()       # `components`
    groups: tuple = ()      # their source groups, `_plan_source_groups`
    conflicts: tuple = ()
    inst: object = None     # the installer, with the addresses of that moment
    numbers: tuple = ()     # `version_pin.app_moves`: the downloaded parts whose number changes
    pins: str = ""          # `manual_pin.confirmation` of the parts that go to Manual or leave it, and of `numbers`
    pins_inst: str = ""     # the same by the installer's configuration, read first: the plan carries it, so a save in between is refused


def plan(svc, stack_id: str, lane: str, auto: bool = False) -> Parts:
    """The parts beside the binary on `lane`: Manual takes them all to Manual, but without a pin among them it is the
    same as "binary", which takes them to Known working. A plain update keeps a part that is recorded on Manual there.
    `auto`: for Auto-install (`version_pin.app_moves`)."""
    extras, downloads = components(svc, stack_id), version_pin.app_parts(svc, stack_id)
    if not (extras or downloads):
        return Parts(lane)
    inst = svc._installer()
    pinned = lane == "manual" and any(manual_pin.saved(svc.config(), svc.stacks(), c) for c in (*extras, *downloads))
    no_pin = "" if auto else "binary"        # Auto-install brings a part whose pin was cleared to the number of now
    numbers = version_pin.app_moves(svc, stack_id, no_pin if lane == "manual" and not pinned else lane, auto)

    def lane_of(_sid, comp) -> str:
        rec = manual_pin.record(svc, comp) if lane == "" else None
        return "manual" if pinned or (rec is not None and rec.selector == "manual") else "pinned"
    groups, conflicts = svc._plan_source_groups([(svc.stack(stack_id), c) for c in extras], lane_of, freeze=True)
    manual = [c for c in extras if lane == "manual" or lane_of("", c) == "manual"]
    back = manual_pin.taken_back(svc, [c for c in extras if lane_of("", c) != "manual"])     # also on Manual without a pin
    return Parts(lane, extras, tuple(groups or ()), tuple(conflicts or ()), inst, tuple(numbers), *(
        manual_pin.confirmation(cfg, svc.stacks(), manual, back + version_pin.confirmed(svc, cfg, numbers)) for cfg in (svc.config(), inst.config)))


def command(stack_id: str, lane: str) -> str:
    """The command that runs this binary install again on the same lane: named, a bare install may start on Manual."""
    return f"lhpc install {stack_id} --source {lane} --yes" if lane else f"lhpc update {stack_id} --yes"


def refusal(svc, stack_id: str, todo: Parts, expected: str | None) -> ActionResult | None:
    """The refusal of a binary install whose parts beside the binary would go to other pins than the confirmed ones."""
    if expected is None or expected == todo.pins == todo.pins_inst:
        return None
    return update_plan.pins_refusal("update" if todo.lane == "" else "install", stack_id,
                                    command(stack_id, todo.lane).removesuffix(" --yes"),
                                    [f"  {comp.id}: {_label(comp, resolved)}" for _, comp, _, resolved in todo.groups]
                                    + version_pin.app_plan(svc, todo.numbers))


def _label(comp, resolved) -> str:
    return (resolved or ("", ""))[1] or f"pinned {comp.source.pin_commit[:9]}"


def adopt(svc, stack_id: str, res: ActionResult, apply: bool, locked: bool, beside: Parts) -> ActionResult:
    """After an ok binary install (fresh, already installed, or an update): each of `components` absent is adopted at
    its target in `beside`, one at another commit is moved to it, one at it is kept — the source channel's own
    plan, reconcile and adoption. `locked`: under the caller's held source locks (auto-install, whose plan locks every
    sourced path of the stack); else the adoption takes its own. A failure leaves the artifact installed and names the
    same install again, never a source install of the stack.

    Then, outside auto-install (not `locked`: its rows build them), each extra this run adopted or moved, or not
    built, is built here, as `lhpc build <id> --yes` builds it; a dry run names it, and each counts as a change. A
    failed build keeps the binary and the checkout installed and names that build as the retry."""
    if not res.ok:                      # the retry stays on the lane asked for, else the parts beside the binary leave their pins
        again = (f"lhpc install {stack_id} --source binary --yes", f"lhpc install {stack_id} --yes")
        return dataclasses.replace(res, next_commands=[
            command(stack_id, beside.lane) if c in again else c for c in res.next_commands])
    lines = []
    if beside.lane != "binary" or beside.inst is not None:           # else nothing stands beside the binary: its own result
        res = dataclasses.replace(res, data={**res.data, "pins": beside.pins_inst})
    if beside.lane != "binary":                                      # else the binary install's own words
        lines += [f"  no part in the binary has a pin: on Manual '{stack_id}' uses its ready-made binary"] * (beside.lane == "manual")
        res = dataclasses.replace(res, next_commands=[
            command(stack_id, beside.lane) if c.startswith("lhpc install ") else c for c in res.next_commands])
    if not beside.parts:
        return dataclasses.replace(res, details=[*res.details, *lines])
    failed, again = [f"  {c}" for c in beside.conflicts], command(stack_id, beside.lane)
    todo, moved = [], set()
    for path, comp, selector, resolved in beside.groups:
        action, why = svc._reconcile_group(path, comp)
        want = (resolved or ("",))[0] or comp.source.pin_commit       # "pinned": the manifest pin
        rec = manual_pin.record(svc, comp)
        remote = beside.inst.config.remotes.get(comp.id) or comp.source.remote
        if action == "blocked":
            failed.append(f"  {comp.id}: {why}")
        elif action == "install" or not manual_pin.holds(rec, selector, want, remote):
            todo.append((comp, selector, resolved, action == "update"))
            if action == "update" and manual_pin.stands_at(rec, want, remote):
                lines.append(f"  {comp.id}: already at {_label(comp, resolved)}, nothing is fetched")   # only its lane
                continue
            moved.add(comp.id)
            lines.append(f"  {'update' if action == 'update' else 'adopt'} {comp.id} ({_label(comp, resolved)})")
    if apply and todo and not failed:
        with contextlib.ExitStack() as adm:
            try:
                svc._admit(adm, "install", stack_id)
            except (AdmissionRefused, reslock.ResourceBusy) as exc:
                failed.append(f"  task admission: {exc}")
            for comp, selector, resolved, force in () if failed else todo:
                lines.append(f"  [log] {comp.id} -> tail -f {svc._paths.under('logs', f'adopt-{comp.id}.log')}")
                a = svc._adopt_dev_fallback(beside.inst, comp, selector, resolved, force=force, locked=locked)
                if a.status == "failed":
                    failed.append(f"  {comp.id}: {a.detail}")
                    break
    data = {**res.data, "changes": int(res.data.get("changes", 0)) + len(todo)}
    if failed:
        return ActionResult(False, f"{res.summary} — but its source part(s) for the backends did not install",
                            details=[*res.details, *lines, *failed, f"  the binary stays installed; retry: {again}"],
                            next_commands=[again], data={**data, "binary_extras_failed": True})
    builds = [] if locked else [c for c in beside.parts if c.id in moved or not svc.is_built(c)]
    # A build is a change: the CLI applies a plan only when it counts one (adapters/cli/main.py `_apply_flow`).
    data = {**data, "changes": data["changes"] + len(builds)}
    for comp in builds:
        if not apply:
            lines.append(f"  build {comp.id}")
            continue
        b = svc.build(comp.id, apply=True)
        lines += [f"  build {comp.id}: {b.summary}", *b.details]
        if not b.ok:
            retry = f"lhpc build {comp.id} --yes"
            return ActionResult(False, f"{res.summary} — but {comp.id} did not build",
                                details=[*res.details, *lines, f"  the binary stays installed; retry: {retry}"],
                                next_commands=[retry], data=data)
    return dataclasses.replace(res, details=[*res.details, *lines], data=data)


def follow(svc, stack_id: str, res: ActionResult, apply: bool, beside: Parts) -> ActionResult:
    """After `adopt`, also of a binary that stays as it is: the web client goes with its meshtasticd, and each part of
    `beside.numbers` to its number (`version_pin.with_app`)."""
    if not (res.ok and apply):
        return version_pin.with_app(svc, beside.numbers, apply, res)
    if stack_id == web_client.DAEMON and web_client.COMPONENT not in {cid for cid, *_ in beside.numbers}:
        res = web_client.after_daemon(svc, res)
    done = version_pin.follow_app(svc, beside.numbers, res)
    return done if done.ok or not res.ok else dataclasses.replace(done, data={**done.data, "binary_extras_failed": True})


def switches(svc, target: str) -> bool:
    """An update of `target` on the lane Manual takes its app from the binary to a build from source."""
    sid = svc.stack_of(target) or target
    return svc.on_binary_channel(sid) and target in (sid, *manual_pin.in_binary(svc, sid)) and \
        manual_pin.meaning(svc, target) == "manual"


def channel_update(svc, target: str, source: str, apply: bool, build: bool, expect_pins: str | None) -> ActionResult | None:
    """The part of an update that has to do with a binary; None: the ordinary update of sources goes on. A change onto the
    published artifact is an install: the source planners know no binary."""
    if target and source == "manual":
        if manual_pin.channel(svc, target, source) == svc.BINARY_CHANNEL:
            return svc.binary_install(svc.stack_of(target) or target, apply=apply, lane=source, expect_pins=expect_pins)
        return _switch(svc, target, apply, build, expect_pins) if switches(svc, target) else None
    if target and svc.on_binary_channel(target):
        # From binary to binary is an install too: its pin check against the index decides if the published artifact fits.
        if source in ("", svc.BINARY_CHANNEL):
            return svc.binary_install(target, apply=apply, lane=source, expect_pins=expect_pins)
        # Another selector is a channel switch, which the install does: it retires the binary and clones.
        return ActionResult(
            False, f"'{target}' is installed from a binary — switching to the "
                   f"{source} source channel is an install, not an update.",
            next_commands=[f"lhpc install {target} --source {source} --yes"], data={"channel": "binary"},
            details=[web_client.SWITCH_HINT] if target == web_client.DAEMON else [])
    if source != svc.BINARY_CHANNEL:
        return None
    if not target:
        return ActionResult(False, "The binary channel installs ONE stack at a time — name the stack.",
                            next_commands=["lhpc install daemon --yes"])
    if err := svc.channel_error(target, source):
        why, nxt = build_plan.binary_update_refusal(svc, target, err)
        return ActionResult(False, f"Cannot update '{target}' from binary: {why}", next_commands=nxt)
    return svc.binary_install(target, apply=apply, expect_pins=expect_pins)


def _switch(svc, target: str, apply: bool, build: bool, expect_pins: str | None) -> ActionResult:
    """From the binary to Manual, the whole app, also when one part in it is named: the switch of `install`, then the
    build, as after any update."""
    sid = svc.stack_of(target) or target
    res = svc.install(sid, apply=apply, source="manual", expect_pins=expect_pins)
    if not apply or not (res.ok or res.data.get("parts_failed")):
        return res
    svc.invalidate_snapshot()
    left = [sid] if svc.unbuilt_components(sid) else []
    built = svc.build(sid, apply=True) if left and build else None
    lines = [*res.details, *([f"  [{'built' if built.ok else 'build FAILED'}] {sid}: {built.summary}", *built.details] if built else [])]
    if built and not built.ok:
        return update_plan.needs_rebuild(target, left, "did not build", details=lines)
    return dataclasses.replace(res, details=lines, data={**res.data, **({"needs_build": left} if left and not built else {})})
