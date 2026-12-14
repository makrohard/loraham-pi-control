"""An interactive app's "run" marker, one per instance: state/interactive/<sid>@<rid>.show; a bare <sid>.show (no
instance) holds the band the operator ran it on.
The service's public entries (mark_shown, interactive_shown, dismiss_interactive, clear_stale_interactive) delegate
here."""
from __future__ import annotations

from . import commands, instances, runtime_fs, validators
from .model import UP_STATES


def marker(svc, stack_id: str, inst=None):
    """An instance's own marker `<sid>@<rid>.show` (`<sid>.show` without one: no hardware list)."""
    sid = validators.path_component(stack_id, field="stack id")
    return svc._paths.under("state", "interactive", f"{instances.key(sid, inst)}.show")


def markers(svc, stack_id: str) -> list:
    """Every marker of the stack: a bare one, then the instances'."""
    idir = svc._paths.runtime_root / "state" / "interactive"
    bare = marker(svc, stack_id)
    return ([bare] if bare.exists() else []) + (sorted(idir.glob(f"{bare.stem}@r*.show")) if idir.exists() else [])


def shown(svc, stack_id: str, inst=None) -> dict:
    """{rid: band} of the stack's shown instances (a marker is presence; an instance's band is its radio row's).
    With `inst`: its own marker only. A bare marker (the band it stores, under "") counts only without a hardware
    list. {} = none shown."""
    from . import radios
    state = radios.load(svc._paths)
    rows, listed = {r.id: r.band for r in state.radios}, state.kind != radios.ABSENT
    rid = commands.own_rid(inst)
    out = {}
    for f in ([marker(svc, stack_id, inst)] if rid else [f for f in markers(svc, stack_id) if not listed or "@" in f.stem]):
        try:
            stored = runtime_fs.read_text(svc._paths, f).strip()
        except (OSError, ValueError):       # missing/unreadable/symlinked -> not shown
            continue
        own = f.stem.partition("@")[2]
        if own and listed and own not in rows:     # its radio is not in the hardware list: a leftover, not shown
            continue
        out[own] = rows.get(own, stored) if own else stored
    return out


def one_band(shown_map: dict) -> str:
    """The band the shown instances agree on, else "" (none, or several)."""
    bands = set(shown_map.values())
    return bands.pop() if len(bands) == 1 else ""


def clear_stale(svc, keep: str = "") -> list[str]:
    """Drop the markers of apps that are not running. Start calls it; `keep` is the instance just started
    (`<sid>@<rid>`: its marker; a bare `<sid>`: all of its). A marker stays while its command-bearing component is
    up and, for an instance marker, its instance runs or no instance of the stack is known to run (fail-safe).
    Returns the cleared markers' names."""
    idir = svc._paths.runtime_root / "state" / "interactive"
    if not idir.exists():
        return []
    live = {cid: st.run_state for ss in svc.build_snapshot().stacks for cid, st in ss.components.items()}
    cleared = []
    for f in idir.glob("*.show"):
        sid, _, rid = f.stem.partition("@")               # <sid>@<rid>.show is the instance's
        if f.stem == keep or sid == keep:
            continue
        s = svc.stack(sid)
        # Judge the marker by the command-bearing component: the interactive main, else the stack's first
        # interactive component.
        comp = None
        if s is not None:
            main = s.main_component
            comp = main if (main and main.interactive) else next((c for c in s.components if c.interactive), None)
        running = set(instances.running_keys(svc, sid)) if rid else set()
        if not (comp and live.get(comp.id) in UP_STATES and (not rid or f.stem in running or not running)):
            svc._safe_unlink(f)
            cleared.append(f.stem)
    return cleared
