"""The one build plan: which components a build covers, in which order, which sources it locks and
what its receipt records. Plain functions over explicit inputs, shared by the CLI build
(`ControllerService.build`), the console's detached build (`spawn_web_job`) and the detached
launcher (`build_launcher_runtime`), so changing any of these rules changes one place. Beside them, which binary
stack holds a component and whether its artifact ships it, and the refusal a binary update of such a component names
(it asks the service for the stack's channel check)."""

from __future__ import annotations


def select(requested, stack) -> list:
    """The components a build of a target covers: `requested` (the target's runnable components)
    and, for a stack target (`stack`; None for a component target), every component of the stack
    with build steps — a library such as RadioLib is built by its stack's build. Only components
    with build steps are returned, in that order (`order` sorts them)."""
    chosen = list(requested)
    if stack is not None:
        chosen += [c for c in stack.components if c.build_steps and c not in chosen]
    return [c for c in chosen if c.build_steps]


def _rank(comp, by_id: dict, seen: frozenset = frozenset()) -> int:
    if comp.id in seen:
        return 0                                  # defensive: a cycle ranks flat
    deps = [d for d in (comp.build_requires or ()) if d in by_id]
    if not deps:
        return 0
    return 1 + max(_rank(by_id[d], by_id, seen | {comp.id}) for d in deps)


def order(comps: list) -> list:
    """`comps` with every `build_requires` provider before its consumers; stable otherwise. The
    rank counts only providers in `comps` (a provider dropped by a preflight does not count)."""
    by_id = {c.id: c for c in comps}
    return sorted(comps, key=lambda c: _rank(c, by_id))


def lock_sources(comps, by_id: dict) -> list[str]:
    """The sorted source paths a build of `comps` holds locked for its whole run: each
    component's own and every `build_requires` dependency's, transitively — a dependency without
    build steps (a pure checkout) included."""
    paths: set = set()
    todo = list(comps)
    seen: set = set()
    while todo:
        c = todo.pop()
        if c.id in seen:
            continue
        seen.add(c.id)
        if c.source:
            paths.add(c.source.path)
        todo += [by_id[d] for d in (c.build_requires or ()) if d in by_id]
    return sorted(paths)


def web_round(ordered: list, is_built) -> tuple[list, bool]:
    """What one round of the console's parallel per-component jobs may build, and whether a
    later round must follow: a provider and its consumer never build in the same round. While a
    provider in `ordered` is not built, the round is the unbuilt providers of the lowest rank;
    otherwise every component that is no provider (a built provider is not rebuilt)."""
    providers = {d for c in ordered for d in (c.build_requires or ())}
    by_id = {c.id: c for c in ordered}
    unbuilt = [c for c in ordered if c.id in providers and not is_built(c)]
    if unbuilt:
        low = min(_rank(c, by_id) for c in unbuilt)
        return [c for c in unbuilt if _rank(c, by_id) == low], True
    return [c for c in ordered if c.id not in providers], False


# On a box with less RAM than this (MemTotal, kB) every console build or test job runs one at a time:
# each detached launcher waits for one box-wide lock. MemTotal does not move while the box runs, so
# the decision is the box's, not the moment's: a Pi Zero 2 W (415 MiB) always serializes, a Pi 5
# never does. One value for every stack.
SERIAL_BELOW_TOTAL_KB = 1024 * 1024
ROUND_LOCK_KEY = "build-round"


def serial_box(total_kb: int | None) -> bool:
    """Whether this box runs its console jobs one at a time: MemTotal below SERIAL_BELOW_TOTAL_KB,
    or unknown (None)."""
    return total_kb is None or total_kb < SERIAL_BELOW_TOTAL_KB


def round_lock(paths, fs) -> str:
    """The lock a console job holds for its whole run (its launcher waits for it), from MemTotal in
    /proc/meminfo; "" when the box runs its jobs in parallel. A read that fails, or a file the
    parser does not accept, counts as unknown: serial."""
    from . import reslock
    from .service_system import parse_meminfo
    try:
        mem = parse_meminfo(fs.read_text("/proc/meminfo", 65536))
    except (OSError, ValueError):
        mem = None
    if not serial_box(mem["total_kb"] if mem else None):
        return ""
    return str(reslock.lock_file_path(paths, ROUND_LOCK_KEY))


def artifact_capable(stack, comp_id: str) -> bool:
    """A binary artifact CAN provide this component: its stack's `[stack.binary]` covers it,
    whatever channel it is on now. Its marker ships inside that artifact and stays static, so a
    source build records its own revision beside it (`<marker>.rev`). The one predicate for
    both: the service's `binary_capable` and the installer's artefact carve-out."""
    spec = getattr(stack, "binary", None)
    return spec is not None and comp_id in spec.covers


def binary_stack(stacks, comp_id: str) -> tuple[str, bool]:
    """(the stack with a binary channel that holds component `comp_id`, whether its artifact ships it); ("", False) for
    a stack id, a component of a stack without one, or an unknown name (a stack's own id never counts: meshtastic is
    both)."""
    st = next((s for s in stacks if s.id != comp_id and s.component(comp_id) is not None
               and getattr(s, "binary", None) is not None), None)
    return (st.id, artifact_capable(st, comp_id)) if st else ("", False)


def binary_update_refusal(svc, target: str, err: str) -> tuple[str, list[str]]:
    """(reason, next commands) of a refused binary update of `target` (`err`: its channel_error). A component of a
    binary stack updates with that stack: the refusal names it. One the binary ships: the stack's binary update where
    it is available here, else the stack's own reason and the target's source update. One it does not ship (lhpc's own
    GPS bridges, the stack's CLI, a part sharing a shipped component's checkout): the stack's update — on its binary
    where available, else on its own lane — and lhpc's own update."""
    owner, ships = binary_stack(svc.stacks(), target)
    if not owner:
        return err, [f"lhpc update {target} --source pinned --yes"]
    owner_err = svc.channel_error(owner, svc.BINARY_CHANNEL)
    if ships:
        if not owner_err:
            return f"it ships in the '{owner}' binary — update the stack", [f"lhpc update {owner} --source binary --yes"]
        return f"it ships in the '{owner}' binary; {owner_err}", [f"lhpc update {target} --source pinned --yes"]
    why = f"it has no binary of its own; {updates_with(owner)}"
    stack_update = f"lhpc update {owner} --yes" if owner_err else f"lhpc update {owner} --source binary --yes"
    return (f"{why}; {owner_err}" if owner_err else why), [stack_update, "lhpc self-update"]


def updates_with(owner: str) -> str:
    """What updates a part of stack `owner` that has nothing of its own to update: the stack, or lhpc itself for a part
    lhpc runs (its GPS bridges). The one phrase both refusals below use."""
    return f"it updates with the '{owner}' stack or, when lhpc runs it itself, with lhpc"


def component_pointers(owner: str, comp_id: str, updatable: bool) -> tuple[list[str], list[str]]:
    """(detail lines, next commands) for component `comp_id` of stack `owner` named where a stack is wanted: install
    works on its stack; `lhpc update <comp>` is offered only for a component that updates on its own (`updatable`),
    else its stack's update and lhpc's own — never the component itself (that update comes back to this refusal)."""
    install = f"  Install works on whole stacks: lhpc install {owner}"
    if updatable:
        return ([install, f"  To refresh just this source:   lhpc update {comp_id}"],
                [f"lhpc install {owner}", f"lhpc update {comp_id}"])
    return ([install, f"  It has no source of its own: {updates_with(owner)}"],
            [f"lhpc install {owner}", f"lhpc update {owner}", "lhpc self-update"])


def consumed_sources(comp, by_id: dict, source_dir, binary: bool = False) -> list[tuple[str, str]]:
    """The `(id, source dir)` pairs a receipt records for `comp`: its own when it builds from a
    git source that no binary artifact can provide (`binary`: its marker ships inside the
    artifact and stays static, so every controller reads it the same way), and every
    `build_requires` dependency's, transitively, each once in first-seen order ("" for an id the
    manifest does not know). Empty for a component without a completion marker, or with neither
    (a fetched release such as graywolf, an artifact-capable component): its receipt is static.
    The one computation: the build writes it and `is_built` compares it."""
    own = bool(comp.source) and not binary
    if not comp.build_marker or not (own or comp.build_requires):
        return []
    ids = [comp.id]
    for cid in ids:                    # grows while walking: a dependency's own follow it
        dep = by_id.get(cid)
        ids += [d for d in ((dep.build_requires or ()) if dep is not None else ()) if d not in ids]
    return [(cid, str(source_dir(by_id[cid])) if cid in by_id else "")
            for cid in (ids if own else ids[1:])]


def consumed_lines(sources, run) -> str:
    """The receipt's lines, one `consumed <id> <sha>` per `(id, source dir)` pair. `run(argv)`
    returns `(returncode, stdout)`; an unreadable HEAD (no dir, not a repository, a failed git) is
    recorded as `unknown`: an unverified receipt, which `is_built` never reads as current."""
    lines = []
    for cid, src in sources:
        sha = ""
        if src:
            rc, out = run(["git", "-C", src, "rev-parse", "HEAD"])
            sha = (out or "").strip() if rc == 0 else ""
        lines.append(f"consumed {cid} {sha or 'unknown'}\n")
    return "".join(lines)


def after_update(svc, moved: dict, lanes: dict) -> list[str]:
    """What an update leaves to build, `moved` = {component id: stack id} of the sources it brought to their target on `lanes`
    (source path: lane): each stack that is not built. By their own names go, on Binary, the moved parts beside the artifact,
    as a build of the stack refuses there; and beside a built part that `keep_at_pin` left where it is, the others: what is not
    built, and each part without a source, a download whose new version only its build step knows."""
    todo = []
    for sid in sorted(set(moved.values())):
        left, parts = svc.unbuilt_components(sid), svc.stack(sid).components
        if svc.on_binary_channel(sid):
            todo += [c for c in left if c in moved]
        elif any(c.keep_at_pin and c.id in moved and c.id not in left and lanes[c.source.path] != "manual" for c in parts):
            todo += [c.id for c in parts if c.id in left or (c.build_steps and not c.source)]
        elif left:
            todo.append(sid)
    return todo
