"""Ownership records: one JSON file per managed source under `state/source-registry/`, which says what LHPC installed
there.

install.py writes the record before it removes the journal of the source activation. The journal holds what the record
needs, so recovery can still write it. `verify_identity` refuses a source without a valid record."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

from . import runtime_fs, validators
from .paths import PathContainmentError, Paths

REGISTRY_VERSION = 2
# The lanes a source is installed on; "manual": the commit the user pinned (manual_pin.py), without one the manifest pin.
SOURCE_LANES = ("pinned", "dev", "stable", "manual")
CHANNELS = (*SOURCE_LANES, "binary")          # what `--source` names: a binary install has no source record


@dataclass(frozen=True)
class RegistryRecord:
    source_rel: str            # runtime-relative path of the source, e.g. "src/RadioLib"
    remote: str                # the remote URL configured for the component, "" = none
    selector: str              # one of SOURCE_LANES
    resolved_commit: str       # the checked-out commit, "" when git could not read it
    adopted_at: float
    txn_id: str                # source-transaction id
    components: tuple[str, ...]  # ids of the components that use this source


def registry_dir(paths: Paths) -> Path:
    return paths.under("state", "source-registry")


def record_path(paths: Paths, source_rel: str) -> Path:
    """`<last part of the path>-<SHA-256 made from the whole path>.json`, so `src/a/app` and `src/b/app` differ."""
    digest = hashlib.sha256(("lhpc-registry:" + source_rel).encode("utf-8")).hexdigest()
    stem = validators.path_component(source_rel.rsplit("/", 1)[-1], field="source")
    return registry_dir(paths) / f"{stem}-{digest}.json"


def _valid(d: object, source_rel: str) -> bool:
    if not isinstance(d, dict) or d.get("version") != REGISTRY_VERSION:
        return False
    # Unknown extra fields are ignored.
    for f in ("source_rel", "remote", "selector", "resolved_commit", "txn_id"):
        if not isinstance(d.get(f), str):
            return False
    if d["source_rel"] != source_rel:
        return False
    if d["selector"] not in SOURCE_LANES:
        return False
    if not isinstance(d.get("adopted_at"), (int, float)) or isinstance(d.get("adopted_at"), bool):
        return False
    comps = d.get("components")
    return isinstance(comps, list) and all(isinstance(c, str) and c for c in comps)


def write_record(paths: Paths, rec: RegistryRecord) -> bool:
    """Write (or replace) the record atomically. False when that fails: the activation then rolls back."""
    payload = {
        "version": REGISTRY_VERSION, "source_rel": rec.source_rel, "remote": rec.remote,
        "selector": rec.selector, "resolved_commit": rec.resolved_commit,
        "adopted_at": rec.adopted_at, "txn_id": rec.txn_id,
        "components": list(rec.components),
    }
    try:
        runtime_fs.write_marker(paths, record_path(paths, rec.source_rel),
                                json.dumps(payload), 0o644)
        return True
    except (OSError, PathContainmentError, ValueError):
        return False


def record_state(paths: Paths, source_rel: str) -> tuple:
    """`(state, record, reason)`:

      * `absent`: there is no file;
      * `valid`: the record is readable and passes `_valid`;
      * `unsafe`: anything else, e.g. a symlink, a directory or malformed JSON.

    Code that deletes or overwrites the source must refuse `unsafe` too: it does not prove that there is no record."""
    rp = record_path(paths, source_rel)
    try:
        raw = runtime_fs.read_text_regular(paths, rp)
    except FileNotFoundError:
        return "absent", None, ""
    except (OSError, PathContainmentError, ValueError) as exc:
        return "unsafe", None, (f"ownership record for {source_rel!r} is unreadable or "
                                f"unsafe ({exc}) — resolve it manually")
    try:
        d = json.loads(raw)
    except (ValueError, TypeError):
        return "unsafe", None, (f"ownership record for {source_rel!r} is malformed — "
                                "resolve it manually")
    if not _valid(d, source_rel):
        return "unsafe", None, (f"ownership record for {source_rel!r} fails strict "
                                "validation — resolve it manually")
    rec = RegistryRecord(
        source_rel=d["source_rel"], remote=d["remote"],
        selector=d["selector"],
        resolved_commit=d["resolved_commit"], adopted_at=float(d["adopted_at"]),
        txn_id=d["txn_id"], components=tuple(d["components"]))
    return "valid", rec, ""


def read_record(paths: Paths, source_rel: str) -> RegistryRecord | None:
    """The record when its state is `valid`, else None. Code that deletes or overwrites the source needs `record_state`:
    here an unsafe record looks like an absent one."""
    state, rec, _ = record_state(paths, source_rel)
    return rec if state == "valid" else None


def recorded_selector(paths: Paths, source_rel: str, default: str = "pinned") -> str:
    """The selector in the source's valid record, else `default`."""
    rec = read_record(paths, source_rel)
    return rec.selector if rec is not None else default


def stale_build_verb(paths: Paths, stack, comp_id: str, state) -> str:
    """`update` or `build`: the verb in the `lhpc <verb> <stack>` line of a stale build's start block. `update` moves a
    checkout back to its pin and builds it: for a source installed from `pinned` whose `state` is DIFFERS. On `dev` or
    `stable` an update could fetch a newer version, so the checkout is built as it is."""
    from .model import SourceState
    spec = getattr(stack.component(comp_id) if stack is not None and comp_id else None, "source", None)
    pinned = spec is not None and state == SourceState.DIFFERS and recorded_selector(paths, spec.path, default="") == "pinned"
    return "update" if pinned else "build"


def update_components(paths: Paths, source_rel: str, components) -> bool:
    """Replace the record's `components`: a stack left the shared checkout or joined it again. False when the record is
    not valid, `components` is empty or the write fails."""
    state, rec, _why = record_state(paths, source_rel)
    if state != "valid" or not components:
        return False
    import dataclasses
    return write_record(paths, dataclasses.replace(
        rec, components=tuple(sorted(set(components)))))


def remove_record(paths: Paths, source_rel: str) -> bool:
    """Delete the record. True also when there is none."""
    try:
        runtime_fs.unlink(paths, record_path(paths, source_rel))
        return True
    except FileNotFoundError:
        return True
    except (OSError, PathContainmentError):
        return False


def verify_identity(paths: Paths, system, config, comp, dest: Path,
                    components: tuple = (), handle=None, accept_head: str = "") -> tuple:
    """Prove that the source at `dest` is the one its record describes: `(record, "verified")` or `(None, reason)`.
    The caller must leave the source alone on None. The check an update or a delete relies on runs under the source
    lock, held until the change is done.

    A valid record is not enough: `dest` must be a directory, not a symlink.
    Each applicable identity check must pass, and at least one must prove ownership.

    `accept_head`: when a commit is recorded, compare HEAD with this value if supplied, else the recorded commit.
    `handle` (a `source_fs.SourceLeafHandle`): check the captured directory, by its pinned path, so a directory swapped
    in after the capture is not the one that was verified."""
    from . import source_fs
    rel = _rel(paths, dest)
    state, rec, why = record_state(paths, rel)
    if state == "unsafe":
        return None, why
    if state == "absent":
        return None, ("no ownership record — not an LHPC-adopted source (re-adopt it with "
                      "lhpc install)")
    git_dest = dest if handle is None or handle.kind != "dir" else Path(handle.pinned_path())
    if handle is not None:
        kind = handle.kind
    else:
        try:
            kind = source_fs.leaf_kind(paths, dest)   # a symlink is not followed
        except PathContainmentError as exc:
            return None, f"source parent unsafe: {exc}"
    if kind != "dir":
        return None, (f"identity drift: expected a directory, found {kind} "
                      "— refusing")
    proven = False
    # The origin must match the recorded remote, and the configured one unless the manifest moved it.
    spec = comp.source
    effective = (config.remotes.get(comp.id) or (spec.remote if spec else "") or "")
    try:
        effective = validators.remote_url(effective, field="remote") if effective else ""
    except validators.ValidationError:
        return None, "configured remote is invalid — identity not provable"
    if rec.remote or effective:
        r = system.runner.run(["git", "-C", str(git_dest), "config", "--get",
                               "remote.origin.url"], 5.0)
        actual = (r.stdout or "").strip() if r.returncode == 0 else ""
        if rec.remote and _norm_remote(actual) != _norm_remote(rec.remote):
            return None, (f"identity drift: origin {actual or '(none)'!r} != recorded "
                          f"remote {rec.remote!r} — refusing")
        # A remote moved by the manifest or by the user (local.toml) is no drift: the origin matched the recorded remote
        # above, and the commit is checked below. An own commit (`accept_head`) does not go for the user's new address.
        moved = bool(rec.remote and rec.resolved_commit) and (
            accept_head in ("", rec.resolved_commit) or comp.id not in config.remotes)
        if effective and not moved and _norm_remote(actual) != _norm_remote(effective):
            return None, (f"identity drift: origin {actual or '(none)'!r} != configured "
                          f"remote {effective!r} — refusing")
        proven = bool(actual)                     # no origin proves nothing
    # HEAD must be the recorded commit. With `accept_head` it must be that commit instead: the recorded one is then
    # refused, the user did not confirm it.
    if rec.resolved_commit:
        actual_head = head(system.runner, git_dest)
        if actual_head != (accept_head or rec.resolved_commit):
            return None, (f"identity drift: HEAD {actual_head[:12] or '(unknown)'} != "
                          f"{'confirmed ' + accept_head[:12] if accept_head else 'recorded ' + rec.resolved_commit[:12]}"
                          f" — the tree changed since {'the warning you confirmed' if accept_head else 'LHPC adopted it'}"
                          "; refusing")
        proven = proven or actual_head == rec.resolved_commit
    if not proven:
        # A directory put here by hand must not be deleted just because a record names its path.
        return None, ("content identity unprovable (no commit or origin proof for this "
                      "managed directory) — non-destructive; re-adopt or remove it manually")
    return rec, "verified"


def _rel(paths: Paths, dest: Path) -> str:
    import os
    return os.path.relpath(str(dest), str(paths.runtime_root))


def head(runner, dest, timeout: float = 5.0) -> str:
    """The checked-out commit of `dest`, "" when git fails."""
    r = runner.run(["git", "-C", str(dest), "rev-parse", "HEAD"], timeout)
    return (r.stdout or "").strip() if r.returncode == 0 else ""


def norm_remote(url: str) -> str:
    """`_norm_remote` for other modules."""
    return _norm_remote(url)


def _norm_remote(url: str) -> str:
    """The remote in one spelling: lower case, no trailing `/` or `.git`, `git@host:path` as `https://host/path`."""
    u = url.strip().rstrip("/")
    u = u.removesuffix(".git")
    if u.startswith("git@") and ":" in u:
        host, _, path = u[4:].partition(":")
        u = f"https://{host}/{path}"
    return u.lower()
