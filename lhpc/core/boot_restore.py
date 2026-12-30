"""Boot auto-restore: journal + planner (only `resolve_item` takes the service).

The JOURNAL (`state/boot-restore.json`) is the single durable record of a restore run: one
schema-versioned file with ONE canonical item list. An item is consumed the moment its state
leaves `pending` — there are no parallel plan/attempted/results structures. A malformed journal
must BLOCK automatic restoration (and gate-based evidence retirement), never look empty.

The PLANNER is service-free: it consumes evidence records that a service-side
classifier has already validated (liveness, current-boot) and produces plan items; a record whose stack the
manifest does not name is skipped as "unknown stack". Band policy: the ownership record's band, else the manifest's
fixed band; no marker is read (no running-band or last-start marker) — never a fallback to another TX band.
"""

from __future__ import annotations

import json
import secrets
from dataclasses import dataclass, field
from pathlib import Path

from . import commands, known_bands, procident, runtime_fs
from .paths import PathContainmentError, Paths

JOURNAL_VERSION = 1
JOURNAL_REL = ("state", "boot-restore.json")
JOURNAL_MAX_BYTES = 256 * 1024

ITEM_STATES = ("pending", "attempting", "succeeded", "failed", "cancelled")
ITEM_KINDS = ("stack", "daemon-reconcile")
# `running` is the only non-terminal run state. `truncated` is a PROJECTION (a `running` journal
# whose recorded driver is provably dead/foreign), never stored.
RUN_STATES = ("running", "done", "failed", "disabled", "no-plan", "unsafe")


def daemon_served(procs, rid: str, recorded) -> tuple[set, str]:
    """Return matching recorded bands and an empty reason, or an empty set and a reason for a missing band, wholly
    mismatched bands or an ambiguous daemon."""
    mine = [p for p in procs if p.kind == "id" and p.rid == rid]
    if any(not p.band for p in mine):                    # an untold band is refused, never ""
        return set(), f"daemon@{rid} runs, but its command line names no band (no single --radio {'|'.join(known_bands.ALL)})"
    if mine and not {p.band for p in mine} & set(recorded):
        return set(), f"daemon@{rid} runs on {'+'.join(sorted({p.band for p in mine}))} MHz, recorded on {'+'.join(recorded)}"
    if not mine and any(p.kind == "unknown" for p in procs):
        return set(), f"an unidentified daemon process runs (it may be daemon@{rid})"
    return ({p.band for p in mine} & set(recorded)), ""


def journal_path(paths: Paths) -> Path:
    return paths.under(*JOURNAL_REL)


def new_item(item_id: str, kind: str, *, target: str = "", band: str = "",
             bands: tuple[str, ...] = (), evidence_ids: tuple[str, ...] = (),
             components: tuple[str, ...] = (), rid: str = "") -> dict:
    """A plan item; `rid` is the radio its stack ran on, absent for an item whose record names no radio."""
    return {"id": item_id, "kind": kind, "target": target, "band": band,
            "bands": list(bands), "evidence_ids": list(evidence_ids),
            "components": list(components),
            "state": "pending", "result": None, "prune": None, **({"rid": rid} if rid else {})}


def rid_of(value) -> str:
    """A record's radio id when it is one (r1..r99), else "" (a record without a radio)."""
    return value if commands.is_rid(value) else ""


def instance_key(stack: str, rid: str) -> str:
    """A record's instance key, `<stack>@<rid>`; `<stack>` only for a record without a radio (radio_filter drops
    such an item when it has a band)."""
    return f"{stack}@{rid}" if rid else stack


def resolve_item(svc, item) -> tuple:
    """instances.resolve for a stack item's key: a listed instance whose radio is on another band now than the
    journal's is not started there; the item fails with the reason and the operator starts it by hand."""
    from . import instances
    sid, inst, band, why = instances.resolve(svc, item["target"])
    if not why and band and item.get("band") and band != item["band"]:
        why = f"{item['target']}: {inst.rid} is on {band} MHz now, not {item['band']} MHz: start it by hand"
    return sid, inst, band, why


# The one radio skip a later boot retries (not pruned): a broken or unreadable list proves no radio gone.
RADIOS_INVALID_REASON = "the hardware list is not valid (broken or unreadable): nothing can be judged, not restored"


def radio_filter(plan, hw) -> None:
    """A band item without a radio (no `rid`) is not restored (nothing converted); an item whose radio is gone,
    disabled or on another band now is refused with the reason (radio_daemon.restore_plan). Both
    move to `plan.skipped`, their evidence named. `hw` is the loaded hardware list (radios.load): when it is INVALID,
    nothing is restored and every item is skipped as RADIOS_INVALID_REASON instead, so its evidence survives for a
    later boot, as with unreadable stop intents (an ABSENT list is no radios: lasting)."""
    from . import radio_daemon, radios
    if hw.kind == radios.INVALID:
        plan.skipped.extend({"stack": it["target"], "evidence_ids": it["evidence_ids"],
                             "reason": RADIOS_INVALID_REASON} for it in plan.items)
        plan.items = []
        return
    kept, refused = radio_daemon.restore_plan(plan.items, hw.radios)
    why = {id(it): r for it, r in refused}
    for it in plan.items:
        if not any(it is k for k in kept):
            plan.skipped.append({"stack": it["target"], "evidence_ids": it["evidence_ids"],
                                 "reason": why.get(id(it), "a band item from before 0.14.0: nothing converted")})
    plan.items = kept


def skip_lines(skipped) -> list:
    """What was skipped and why, one line for each stack: "kiss@r3: skipped — <reason>"."""
    why: dict = {}
    for n, s in enumerate(skipped):               # 0.17.5 wrote no name for a radio daemon: each such entry is one line
        _, reasons = why.setdefault(s.get("stack") or n, (s.get("stack") or "daemon", {}))
        reasons[str(s.get("reason"))] = None                                   # its records with one reason name it once
    return [f"{name}: skipped — {'; '.join(reasons)}" for name, reasons in why.values()]


def new_journal(*, boot_id: str, pid: int, process_start_time, items: list[dict]) -> dict:
    return {"version": JOURNAL_VERSION, "run_id": secrets.token_hex(8), "boot_id": boot_id,
            "pid": pid, "process_start_time": process_start_time, "state": "running",
            "items": items}


def _validate_item(it) -> str:
    if not isinstance(it, dict):
        return "item is not an object"
    if not isinstance(it.get("id"), str) or not it["id"]:
        return "item id missing"
    if it.get("kind") not in ITEM_KINDS:
        return f"unknown item kind {it.get('kind')!r}"
    if it.get("state") not in ITEM_STATES:
        return f"unknown item state {it.get('state')!r}"
    if not isinstance(it.get("target"), str) or not isinstance(it.get("band"), str):
        return "item target/band wrong type"
    if "rid" in it and not rid_of(it["rid"]):
        return "item rid is not r1..r99"
    bands = it.get("bands")
    if not isinstance(bands, list) or not all(b in known_bands.ALL for b in bands):
        return "item bands invalid"
    ev = it.get("evidence_ids")
    if not isinstance(ev, list) or not all(isinstance(e, str) and e for e in ev):
        return "item evidence_ids invalid"
    comps = it.get("components")          # absent in an older journal: valid
    if comps is not None and (not isinstance(comps, list)
                              or not all(isinstance(c, str) and c for c in comps)):
        return "item components invalid"
    prune = it.get("prune")
    if prune is not None:
        # STRICT: recovery trusts `prune["ok"] is True` to skip cleanup, so an arbitrary
        # {"ok": true} object must never validate — shape and its relationship to
        # evidence_ids are enforced here.
        if (not isinstance(prune, dict) or set(prune) - {"ok", "left", "reason"}
                or "ok" not in prune or "left" not in prune):
            # BOTH keys mandatory: `left` defaulting to [] would let a bare {"ok": true}
            # validate — exactly the incomplete record recovery must never trust.
            return "item prune invalid"
        if not isinstance(prune["ok"], bool):
            return "item prune.ok invalid"
        pleft = prune["left"]
        if (not isinstance(pleft, list)
                or not all(isinstance(x, str) and x in ev for x in pleft)):
            return "item prune.left invalid"
        if prune["ok"] and pleft:
            return "item prune ok/left contradiction"
        if not prune["ok"] and not pleft and "reason" not in prune:
            return "item prune failure without left/reason"
        if "reason" in prune and not isinstance(prune["reason"], str):
            return "item prune.reason invalid"
    return ""


def validate_journal(obj) -> str:
    """"" when structurally valid, else the reason (=> UNSAFE, blocks automatic work)."""
    if not isinstance(obj, dict):
        return "journal is not an object"
    if obj.get("version") != JOURNAL_VERSION:
        return f"unknown journal version {obj.get('version')!r}"
    if not isinstance(obj.get("run_id"), str) or not obj["run_id"]:
        return "run_id missing"
    if not isinstance(obj.get("boot_id"), str):
        return "boot_id wrong type"
    # The writer's identity as its writer writes it: os.getpid(), and the kernel's
    # start time (an int below 2**64; 0 when it could not be read). NaN, ±inf, floats, negatives
    # and 401-digit numbers are no journal lhpc wrote.
    pid = obj.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool) or not 0 < pid <= procident.PID_MAX_LIMIT:
        return "pid invalid"
    pst = obj.get("process_start_time")
    if not isinstance(pst, int) or isinstance(pst, bool) or not 0 <= pst < 1 << 64:
        return "process_start_time invalid"
    if obj.get("state") not in RUN_STATES:
        return f"unknown run state {obj.get('state')!r}"
    items = obj.get("items")
    if not isinstance(items, list):
        return "items missing"
    seen = set()
    for it in items:
        why = _validate_item(it)
        if why:
            return why
        if it["id"] in seen:
            return f"duplicate item id {it['id']!r}"
        seen.add(it["id"])
    return ""


def load_journal(paths: Paths) -> tuple[dict | None, str]:
    """(journal, state) with state one of "absent" | "valid" | "unsafe:<reason>". A journal that
    cannot be read or does not validate is UNSAFE — the caller must block automatic restoration
    AND gate-based evidence retirement (it cannot know what was previously consumed)."""
    p = journal_path(paths)
    try:
        state, why = runtime_fs.probe_exists(p)
        if state == "absent":
            return None, "absent"
        if state == "unknown":
            return None, f"unsafe:unreadable ({why})"
        raw = runtime_fs.read_text(paths, p, max_bytes=JOURNAL_MAX_BYTES)
    except (OSError, PathContainmentError) as exc:
        return None, f"unsafe:unreadable ({exc})"
    try:
        obj = json.loads(raw)
    except ValueError as exc:
        return None, f"unsafe:malformed JSON ({exc})"
    why = validate_journal(obj)
    if why:
        return None, f"unsafe:{why}"
    return obj, "valid"


def write_journal(paths: Paths, journal: dict) -> bool:
    """Atomic, durable write. False on failure — callers must treat an unwritable journal as a
    driver INTEGRITY failure (exit nonzero), because crash semantics depend on durability."""
    why = validate_journal(journal)
    if why:
        return False
    try:
        runtime_fs.atomic_write(paths, journal_path(paths),
                                json.dumps(journal, indent=1), 0o600)
        return True
    except (OSError, PathContainmentError):
        return False


def unpruned_consumed(journal: dict) -> list[dict]:
    """Items whose evidence is CONSUMED (state left `pending`) but not yet successfully pruned —
    the recovery phase must clean these up (cleanup only, never start) before the journal may be
    replaced; otherwise their on-disk evidence would look foreign again after the next reboot."""
    out = []
    for it in journal.get("items", []):
        if it.get("state") == "pending":
            continue
        if not it.get("evidence_ids"):
            continue
        prune = it.get("prune") or {}
        if prune.get("ok") is True:
            continue
        out.append(it)
    return out


# --- planner -------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Evidence:
    """ONE classified ownership record, as the service-side classifier hands it over. The
    classifier has already established: role == "", record verifies as NOT live, the record is
    foreign-boot (stamped) or provably stale (unstamped), and the identifiers are well-typed."""
    launch_id: str
    stack: str
    component: str
    band: str                    # the record's own band ("" for band-less)
    launched_at: float
    rid: str = ""                # the radio the instance ran on ("" when the record names none)
    start_scope: str = ""        # "stack" / "component" / "" (never widened)
    requested_target: str = ""


@dataclass(frozen=True)
class StackMeta:
    """Manifest facts for one stack, provided by the service side."""
    stack_id: str
    main: str
    interactive_main: bool
    declared_bands: tuple[str, ...]      # () = band-less/fixed by manifest
    fixed_band: str                      # the manifest band for non-switchable stacks ("" if none)
    # The stack's optional parts an operator may run on their own and boot restore brings back when
    # they did (`optional_role == "tickable"`, not interactive): the service fills it.
    restorable_parts: tuple[str, ...] = ()


@dataclass
class Plan:
    items: list[dict] = field(default_factory=list)
    skipped: list[dict] = field(default_factory=list)    # {stack, reason, evidence_ids}


def _band_candidates(ev: Evidence, meta: StackMeta) -> tuple[str, str]:
    """Resolve the band for one stack item -> (band, "") or ("", ambiguity_reason).

    The ownership record's band, else a fixed-band stack's manifest band. Never fall back to
    another band."""
    band = ev.band
    if meta.fixed_band and not meta.declared_bands:
        # Fixed-band stack: manifest band rules; a recorded band must agree.
        if band and band != meta.fixed_band:
            return "", f"recorded band {band!r} contradicts manifest band {meta.fixed_band!r}"
        return meta.fixed_band, ""
    if not band:
        return "", "no valid band source for a band-switchable stack"
    if meta.declared_bands and band not in meta.declared_bands:
        return "", f"recorded band {band!r} not declared by the stack"
    return band, ""


def derive_plan(evidence: list[Evidence], metas: dict[str, StackMeta], daemon_stack_id: str) -> Plan:
    """Plan at most one stack item per instance key, ordered by launch time.
    Daemon reconciliation follows, once per radio and once for records without a radio."""
    plan = Plan()
    by_stack: dict[str, list[Evidence]] = {}
    for ev in evidence:
        by_stack.setdefault(instance_key(ev.stack, ev.rid), []).append(ev)

    daemon_bands: set[str] = set()
    daemon_evidence: list[str] = []
    daemon_items: list[dict] = []
    orderable: list[tuple[float, str, dict]] = []
    daemon_main = metas[daemon_stack_id].main if daemon_stack_id in metas else None

    for key, evs in sorted(by_stack.items()):
        ev_ids = [e.launch_id for e in evs]
        stack_id = evs[0].stack
        meta = metas.get(stack_id)
        if meta is None:
            plan.skipped.append({"stack": key, "reason": "unknown stack",
                                 "evidence_ids": ev_ids})
            continue
        if stack_id == daemon_stack_id:
            ok_bands = {e.band for e in evs if e.band in known_bands.ALL}
            if rid_of(evs[0].rid):            # a radio's daemon (daemon@rN) is its own item, by its radio
                daemon_items.append(new_item(secrets.token_hex(6), "daemon-reconcile", target=key, bands=tuple(sorted(ok_bands)),
                                             evidence_ids=tuple(ev_ids), rid=evs[0].rid))
                continue
            daemon_bands |= ok_bands
            daemon_evidence.extend(ev_ids)
            continue
        # An interactive main (chat) is never spawned, so it leaves no record of its own: its
        # start's evidence is the daemon that start ensured, recorded under the stack — that
        # record and no other (the scope rule below still applies). Restoring it prepares it as
        # the CLI does (config, dashboard marker, manual start required).
        mains = [e for e in evs if e.component == meta.main
                 or (meta.interactive_main and e.component == daemon_main)]
        if not mains:
            plan.skipped.append({"stack": key,
                                 "reason": "the records from before the restart name only other parts of it, "
                                           "not its main program",
                                 "evidence_ids": ev_ids})
            continue
        # scope rule: only an explicit full-stack scope restores the stack.
        scoped = [e for e in mains if e.start_scope == "stack"
                  and e.requested_target == stack_id]
        if not scoped:
            by = mains[0].requested_target             # another stack (Graywolf starts the KISS TNC) or the program itself
            plan.skipped.append({"stack": key,
                                 "reason": f"its record names a start of {by}, not of {stack_id}"
                                           if by not in ("", stack_id) else
                                           "its record names no start of the whole stack",
                                 "evidence_ids": ev_ids})
            continue
        bands = {e.band for e in scoped}
        if len(bands) > 1 or len({e.rid for e in scoped}) > 1:
            plan.skipped.append({"stack": key,
                                 "reason": "conflicting main records on different bands or radios",
                                 "evidence_ids": ev_ids})
            continue
        ev0 = scoped[0]
        band, why = _band_candidates(ev0, meta)
        if why:
            plan.skipped.append({"stack": key, "reason": f"band ambiguity: {why}",
                                 "evidence_ids": ev_ids})
            continue
        # The stack's eligible parts that ran on their OWN (a component-scoped start of that part
        # itself): started after the stack, as the operator did. A stopped part left no record.
        parts = sorted({e.component for e in evs
                        if e.start_scope == "component" and e.requested_target == e.component
                        and e.component in meta.restorable_parts and e.component != meta.main})
        orderable.append((ev0.launched_at, key,
                          new_item(secrets.token_hex(6), "stack", target=key,
                                   band=band, evidence_ids=tuple(ev_ids),
                                   components=tuple(parts), rid=ev0.rid)))

    for _key, _sid, item in sorted(orderable, key=lambda t: (t[0], t[1])):
        plan.items.append(item)
    if daemon_evidence:                       # daemon records without a radio: one item over their bands
        plan.items.append(new_item(secrets.token_hex(6), "daemon-reconcile", target=daemon_stack_id,
                                   bands=tuple(sorted(daemon_bands)),
                                   evidence_ids=tuple(daemon_evidence)))
    plan.items.extend(daemon_items)
    return plan
