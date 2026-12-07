"""The sources a binary install adopts beside its artifact (meshtastic's bridge).

A stack's artifact covers some of its components; a component another one names by `backend_depends` and the
artifact does not cover is installed from source at its manifest pin, and builds like any source. The one definition
(`components`) serves install, update, build and their remedies; `adopt` is the install's own step (it also builds
them, outside auto-install, which builds them as its own rows);
`build_block_reason` is the one build gate of `lhpc build` and the console's build job.
"""
from __future__ import annotations

import contextlib
import dataclasses

from . import instances, reslock, source_registry, web_client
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


def adopt(svc, stack_id: str, res: ActionResult, apply: bool, locked: bool) -> ActionResult:
    """After an ok binary install (fresh, already installed, or an update): each of `components` absent is adopted at
    its manifest pin, one at another commit is moved to the pin, one at the pin is kept — the source channel's own
    plan, reconcile and adoption. `locked`: under the caller's held source locks (auto-install, whose plan locks every
    sourced path of the stack); else the adoption takes its own. A failure leaves the artifact installed and names the
    same install again, never a source install of the stack.

    Then, outside auto-install (not `locked`: its rows build them), each extra this run adopted or moved, or not
    built, is built here, as `lhpc build <id> --yes` builds it; a dry run names it, and each counts as a change. A
    failed build keeps the binary and the checkout installed and names that build as the retry."""
    extras = components(svc, stack_id) if res.ok else ()
    if not extras:
        return res
    st = svc.stack(stack_id)
    groups, conflicts = svc._plan_source_groups([(st, c) for c in extras], "pinned", freeze=True)
    lines, failed = [], [f"  {c}" for c in conflicts or ()]
    todo = []
    for path, comp, selector, resolved in () if conflicts else groups:
        action, why = svc._reconcile_group(path, comp)
        want = (resolved or ("",))[0] or comp.source.pin_commit       # "pinned": the manifest pin
        if action == "blocked":
            failed.append(f"  {comp.id}: {why}")
        elif action == "install" or source_registry.record_state(svc._paths, path)[1].resolved_commit != want:
            todo.append((comp, selector, resolved, action == "update"))
            lines.append(f"  {'update' if action == 'update' else 'adopt'} {comp.id} (pinned {want[:9]})")
    if apply and todo and not failed:
        with contextlib.ExitStack() as adm:
            try:
                svc._admit(adm, "install", stack_id)
            except (AdmissionRefused, reslock.ResourceBusy) as exc:
                failed.append(f"  task admission: {exc}")
            inst = svc._installer()
            for comp, selector, resolved, force in () if failed else todo:
                lines.append(f"  [log] {comp.id} -> tail -f {svc._paths.under('logs', f'adopt-{comp.id}.log')}")
                a = svc._adopt_dev_fallback(inst, comp, selector, resolved, force=force, locked=locked)
                if a.status == "failed":
                    failed.append(f"  {comp.id}: {a.detail}")
                    break
    data = {**res.data, "changes": int(res.data.get("changes", 0)) + len(todo)}
    if failed:
        again = f"lhpc install {stack_id} --yes"
        return ActionResult(False, f"{res.summary} — but its source part(s) for the backends did not install",
                            details=[*res.details, *lines, *failed, f"  the binary stays installed; retry: {again}"],
                            next_commands=[again], data={**data, "binary_extras_failed": True})
    moved = {comp.id for comp, *_ in todo}
    builds = [] if locked else [c for c in extras if c.id in moved or not svc.is_built(c)]
    # A build is a change: the CLI applies a plan only when it counts one (adapters/cli/main.py `_apply_flow`).
    data = {**data, "changes": data["changes"] + len(builds)}
    for comp in builds:
        if not apply:
            lines.append(f"  build {comp.id}")
            continue
        b = svc.build(comp.id, apply=True)
        lines += [f"  build {comp.id}: {b.summary}", *b.details]
        if not b.ok:
            again = f"lhpc build {comp.id} --yes"
            return ActionResult(False, f"{res.summary} — but {comp.id} did not build",
                                details=[*res.details, *lines, f"  the binary stays installed; retry: {again}"],
                                next_commands=[again], data=data)
    return dataclasses.replace(res, details=[*res.details, *lines], data=data)
