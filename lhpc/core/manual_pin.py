"""The user's own pins: `[pins]` in config/local.toml, one per repository, a full commit sha that the lane Manual installs.

One repository has one pin and one address: every component whose manifest names the same address shares them, also from
another folder (the daemon and Chat). A box that gave one of them its own address earlier keeps both until an address of
either is saved; a pin is then looked up at both. A pin is looked up at its address before it is saved.

A part that is downloaded as a release has a version number as its pin instead (version_pin.py)."""
from __future__ import annotations

import hashlib
import shutil
import tempfile

from . import (
    config_save,
    netbudget,
    runtime_fs,
    source_registry,
    stable_lane,
    validators,
    version_pin,
)
from .config import ConfigError
from .paths import PathContainmentError
from .service_base import ActionResult

LOOKUP_S = 30.0     # one lookup; on a console request the request's budget cuts it further (netbudget)


def repository(stacks, comp) -> list:
    """The components, in manifest order, whose manifest address is the one of `comp`."""
    if comp.source is None or not comp.source.remote:
        return [comp]
    home = source_registry.norm_remote(comp.source.remote)
    return [c for st in stacks for c in st.components
            if c.source and c.source.remote and source_registry.norm_remote(c.source.remote) == home]


def pin_of(config, stacks, comp) -> str:
    """The commit saved for the repository of `comp`, "" without one. A value that is no full sha (edited by hand) is none."""
    for c in repository(stacks, comp):
        try:
            if pin := validators.commit_sha(config.pins.get(c.id, "")):
                return pin
        except validators.ValidationError:
            continue
    return ""


def fields(config, stacks, comps) -> list:
    """The rows of the page Repositories for `comps`: one per repository, named by its first part, with the address and the
    pin saved for it. `ships_page`: LHPC brings the ready-made page of a part, a pin changes only the program behind it.
    `firmware`: it is built with its app. `number`: its pin is a version number; a download has no address (`default` "").
    `others`: addresses that other parts of the same row have, edited by hand."""
    rows, seen = [], set()
    for c in comps:
        number, address = version_pin.is_numbered(c.id), c.source.remote if c.source else ""
        if not (number or address) or c.id in seen:
            continue
        same = [d for d in repository(stacks, c) if d in comps]
        seen.update(d.id for d in same)
        argv = [a for d in same for args in (d.run_argv, *(s["argv"] for s in d.build_steps)) for a in args]
        remote = next((config.remotes[d.id] for d in same if config.remotes.get(d.id)), "")
        used = [config.remotes.get(d.id) or d.source.remote for d in same if d.source]
        rows.append({"id": c.id, "name": ", ".join(d.name for d in same), "shared": len(same) > 1,
                     "remote": remote or address, "default": address, "overridden": bool(remote), "number": number,
                     "others": [u for u in dict.fromkeys(used) if u != (remote or address)],
                     "pin": saved(config, stacks, c), "firmware": c.kind.value == "firmware",
                     "ships_page": any(a.startswith("{asset}/") and a.endswith("-dist") for a in argv)})
    return rows


def target(config, stacks, comp) -> tuple[str, str]:
    """(commit, label) that the lane Manual installs for `comp`: the pin of its repository, without one the manifest's;
    ("", "") for a source that has neither (a declared artifact: the plan takes its default branch, as every lane)."""
    if pin := pin_of(config, stacks, comp):
        return pin, f"your pin {pin[:9]}"
    return (comp.source.pin_commit, f"Known working {comp.source.pin_commit[:9]} (no pin set)") if comp.source.pin_commit else ("", "")


def record(svc, comp):
    """The ownership record of the source of `comp`, None without one."""
    return source_registry.read_record(svc._paths, comp.source.path)


def shown(svc, comp) -> tuple[str, str]:
    """(pin, tag) that `lhpc status --versions` names for the checkout of `comp`, "-" for none: on the lane Manual its
    target, where a pin of the user's has no tag; on every other lane the manifest's."""
    rec, commit, tag = record(svc, comp), comp.source.pin_commit, comp.source.pin_tag
    if rec is not None and rec.selector == "manual" and (own := target(svc.config(), svc.stacks(), comp)[0]) != commit:
        commit, tag = own, ""
    return commit[:12] or "-", tag or "-"


def taken_back(svc, comps) -> list:
    """What the user confirms (`confirmation`) for each of `comps` that is on the lane Manual and leaves it."""
    return [f"{c.id} back" for c in comps if (rec := record(svc, c)) is not None and rec.selector == "manual"]


def stands_at(rec, commit: str, remote: str) -> bool:
    """The record `rec` names this commit from this address."""
    return bool(rec is not None and commit) and rec.resolved_commit == commit and \
        source_registry.norm_remote(rec.remote) == source_registry.norm_remote(remote)


def holds(rec, lane: str, commit: str, remote: str) -> bool:
    """`stands_at`, and on this lane: with Manual as the old or the new one its record has to say so too."""
    return stands_at(rec, commit, remote) and (rec.selector == lane or "manual" not in (rec.selector, lane))


def in_binary(svc, stack_id: str) -> set:
    """The parts that the binary of an app brings: the covered ones, and one that shares its folder with such a part
    (MeshCom's GPS relay is in the folder of the QEMU node)."""
    st, spec = svc.stack(stack_id), svc.binary_spec(stack_id)
    covers = spec.covers if spec is not None else ()
    folders = {c.source.path for c in st.components if c.source and c.id in covers}
    return {c.id for c in st.components if c.id in covers or (c.source and c.source.path in folders)}


def start_lane(svc, stack_id: str) -> str:
    """The lane an install of an app starts on: Manual with a part recorded so, else its usual one. The checkout that a
    binary keeps does not count: its record is from before that binary."""
    st = svc.stack(stack_id)
    kept = in_binary(svc, stack_id) if st is not None and svc.on_binary_channel(stack_id) else ()
    parts = [c for c in st.components if c.source and c.id not in kept] if st is not None else []
    return "manual" if version_pin.follows(svc, stack_id) or any(
        (rec := record(svc, c)) and rec.selector == "manual" for c in parts) else svc.default_channel(stack_id)


def lane_list(svc, target: str, installed: bool = True) -> dict:
    """The lane list beside Install and Update of `target`, an app or one part: `choices`; `start`, the entry it starts on
    ("": as installed); `lanes`, the recorded ones."""
    sid = svc.stack_of(target) or target
    st, app = svc.stack(sid), svc.stack(target) is not None
    if st is None:                                              # every app, or a name that is none
        return {"choices": (), "start": "", "lanes": []}
    if app and version_pin.is_downloaded(target):
        return version_pin.lane_list(svc, target)
    kept = in_binary(svc, sid) if svc.on_binary_channel(sid) else ()
    if target in kept:
        return {"choices": ("manual",), "start": "manual", "lanes": [svc.BINARY_CHANNEL]}     # alone it can go nowhere else
    required = {dep for c in st.components if c.source and not c.optional for dep in c.build_requires}
    parts = [c for c in st.components if c.source and c.id not in kept and svc._stack_scope_keeps(c, required)] \
        if app else [c for c in st.components if c.id == target and c.source]
    lanes = {rec.selector if (rec := record(svc, c)) is not None else "pinned" for c in parts}
    if app and svc.on_binary_channel(sid):
        lanes.add(svc.BINARY_CHANNEL)
    if app and version_pin.follows(svc, sid):
        lanes.add("manual")
    choices = svc.allowed_channels(sid) if app else svc.SOURCE_CHOICES
    start = (min(lanes) if len(lanes) == 1 else svc.stack_lane(target)) if installed or not app else start_lane(svc, sid)
    return {"choices": choices, "start": start if start in choices else "",      # a binary that is no longer offered: kept
            "lanes": [c for c in (svc.BINARY_CHANNEL, *svc.SOURCE_CHOICES) if c in lanes]}


def is_set(svc, target: str) -> bool:
    """A part of `target`, an app or one part, has a pin."""
    st = svc.stack(svc.stack_of(target) or target)
    return bool(svc.config().pins) and st is not None and any(
        saved(svc.config(), svc.stacks(), c) for c in st.components if target in (st.id, c.id))


def meaning(svc, target: str) -> str:
    """What the lane Manual is for `target`, an app or one part. "binary": no part in the app's binary has a pin, and the
    app is on that binary or would start on it; the parts beside it go to their pins (binary_extras.py). Else "manual":
    from source."""
    sid = svc.stack_of(target) or target
    st, spec = svc.stack(sid), svc.binary_spec(sid)
    if spec is None or target not in (sid, *in_binary(svc, sid)) or any(
            pin_of(svc.config(), svc.stacks(), c) for c in st.components if c.id in spec.covers):
        return "manual"
    fresh = not svc.is_installed(sid) and svc.default_channel(sid) == svc.BINARY_CHANNEL
    return svc.BINARY_CHANNEL if fresh or svc.binary_receipt_state(sid)[0] in ("valid", "unsafe") else "manual"


def channel(svc, target: str | None, lane: str) -> str:
    """The channel that `lane` takes `target` to: `lane` itself, for Manual its `meaning`."""
    return meaning(svc, target) if target and lane == "manual" else lane


def auto_row(svc, app: str, lane: str, emit) -> str:
    """Auto-install's row of an app that it builds next: its parts, or Graywolf itself, go to `lane` first. "" or why not."""
    res = version_pin.follow_app(svc, version_pin.built_moves(svc, app, lane, fresh=True, auto=True), ActionResult(True, ""))
    for line in res.details:
        emit(line)
    return "" if res.ok else next(ln.strip() for ln in res.details if ln.startswith("  [failed] "))


def leads(svc, comp, lane: str, commit: str) -> bool:
    """Auto-install brings `comp` to `commit`, the target of `lane`, without the question whether that is a way forward:
    on Manual for a part that is on Manual already or has a pin, and when the commit stays and only the lane or the address
    in its record changes."""
    rec = record(svc, comp)
    before = rec.selector if rec is not None else ""
    if lane == "manual" and (before == "manual" or saved(svc.config(), svc.stacks(), comp)):
        return True
    want = commit or comp.source.pin_commit
    return "manual" in (lane, before) and rec is not None and bool(want) and rec.resolved_commit == want


def keeps(svc, comp, lane: str, commit: str) -> str:
    """Why Auto-install leaves the source of `comp` where it is ("" = it goes to `commit`): never back or sideways on its own,
    but to the user's pin (`leads`)."""
    return "" if leads(svc, comp, lane, commit) else stable_lane.keeps(
        svc._system.runner.run, svc._paths, svc._paths.resolve_source(comp.source.path), comp, svc._effective_remote(comp),
        lane, commit)


def confirmation(config, stacks, comps, moves=()) -> str:
    """One hash over what the lane Manual installs for `comps` and over `moves` (`version_pin.confirmed`, `taken_back`),
    "" for none: the plan carries it, and the apply compares it with what it then uses."""
    parts = sorted({*(_confirmed(config, stacks, c) for c in comps), *moves})
    return hashlib.sha256("\n".join(parts).encode()).hexdigest() if parts else ""


def _confirmed(config, stacks, comp) -> str:
    """What the user confirms for one part: its folder, address and commit, and the number of Sideband's program; the number
    alone for a part that is a download."""
    if version_pin.is_downloaded(comp.id):
        return f"{comp.id} {version_pin.number_of(config, comp)}"
    return (f"{comp.source.path} {config.remotes.get(comp.id) or comp.source.remote} {target(config, stacks, comp)[0]} "
            f"{version_pin.number_of(config, comp)}")


def saved(config, stacks, comp) -> str:
    """The pin of `comp` as its page and the terminal show it: a commit, or a version number for a downloaded part."""
    return version_pin.number_of(config, comp) if version_pin.is_numbered(comp.id) else pin_of(config, stacks, comp)


def normalize(stacks, target: str, components, remotes: dict, pins: dict) -> tuple[dict, dict, list, list]:
    """A submission of addresses and pins for `components`, the ones of the stack `target` → (remote patch, pin patch, notes,
    errors): each spread to every component of its repository."""
    allowed = {c.id for c in components if c.source and c.source.remote}
    same = {"target": target, "allowed": allowed, "stacks": lambda: stacks, "repository": lambda c: repository(stacks, c)}
    remote_patch, remote_notes, remote_errors = config_save.normalize_remotes(remotes, **same)
    numbered = {c.id for c in components if version_pin.is_numbered(c.id)}
    numbers, number_errors = version_pin.normalize(components, pins)
    pin_patch, pin_notes, pin_errors = config_save.normalize_pins(
        {cid: pin for cid, pin in pins.items() if cid not in numbered}, **same)
    return remote_patch, {**pin_patch, **numbers}, remote_notes + pin_notes, remote_errors + pin_errors + number_errors


def lookup(run, paths, remote: str, sha: str) -> str:
    """Why `sha` cannot be pinned at `remote`, "" when it is a commit there. Asks for that one commit (no files), in a
    repository that is removed again. An address edited by hand is checked first, as before every use of git."""
    try:
        remote = validators.remote_url(remote, field="its address in local.toml")
    except validators.ValidationError as exc:
        return str(exc)
    try:
        runtime_fs.mkdir(paths, "state")
        tmp = tempfile.mkdtemp(prefix="lhpc-pin-", dir=str(paths.under("state")))
    except (OSError, PathContainmentError, ValueError) as exc:
        return f"the commit could not be looked up ({exc})"
    try:
        if run(["git", "init", "--quiet", "--bare", tmp], timeout=10.0).returncode != 0:
            return "the commit could not be looked up (git init failed)"
        got = netbudget.run(run, ["git", "-C", tmp, "fetch", "--quiet", "--depth", "1", "--filter=tree:0", "--no-tags",
                                  "--end-of-options", remote, sha], LOOKUP_S)
        if "not our ref" in got.stderr:
            return f"{remote} has no commit {sha[:9]}"
        if got.returncode != 0:
            return f"{remote} could not be asked for the commit {sha[:9]}: check the address, or try again later"
        kind = run(["git", "-C", tmp, "cat-file", "-t", sha], timeout=10.0)
        return "" if kind.returncode == 0 and kind.stdout.strip() == "commit" else f"{sha[:9]} is no commit in {remote}"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def refuse_joined(seen, now) -> None:
    """Raise when another window saved an address or a pin since `seen`, the configuration that the lookup of a save used."""
    if (now.remotes, now.pins) != (seen.remotes, seen.pins):
        raise ConfigError("an address or a pin was changed elsewhere meanwhile: look at the page again, then save once more")


def refused(run, paths, config, stacks, pins: dict, remotes: dict) -> list:
    """The lines that refuse a save: each pin that it leaves set is looked up at every address of its repository, when the
    save changes the pin or that address. `pins`, `remotes`: the normalized patches ("" clears)."""
    out, asked = version_pin.refused(run, config, stacks, pins), set()
    for st in stacks:
        for c in st.components:
            if c.source is None or version_pin.is_numbered(c.id) or not (
                    pin := pins[c.id] if c.id in pins else pin_of(config, stacks, c)):
                continue
            before = config.remotes.get(c.id) or c.source.remote
            remote = (remotes[c.id] or c.source.remote) if c.id in remotes else before
            if (pin == pin_of(config, stacks, c) and remote == before) or (
                    one := (source_registry.norm_remote(remote), pin)) in asked:
                continue
            asked.add(one)
            if why := lookup(run, paths, remote, pin):
                out.append(f"{c.name}: {why}")
    return out
