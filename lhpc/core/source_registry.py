"""Durable source ownership registry — LHPC's record of WHAT it adopted and WHY.

One JSON record per managed source path under `state/source-registry/`, written INSIDE the
source-activation transaction (install.py): the journal carries the record data (v5 payload), the
record is persisted after the activation rename and BEFORE the journal is cleared, and recovery
re-completes the write from the journal — so an activated source always has an ownership record,
and a source without one is NOT LHPC's to update/uninstall (re-adopt it with `lhpc install`).

Records are strictly-validated, descriptor-safe reads (`runtime_fs.read_text_regular`): a
symlinked/malformed/unversioned record is treated as ABSENT (fail toward "no ownership proven",
which refuses destructive operations), never followed or trusted.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

from . import runtime_fs, validators
from .paths import PathContainmentError, Paths

REGISTRY_VERSION = 2
_SELECTORS = ("pinned", "dev", "stable")


@dataclass(frozen=True)
class RegistryRecord:
    source_rel: str            # runtime-relative managed source path (e.g. "src/RadioLib")
    remote: str                # the remote URL actually used ("" for pure local adoptions)
    selector: str              # pinned | dev | stable
    resolved_commit: str       # exact commit adopted ("" when the tree is not a git checkout)
    adopted_at: float
    txn_id: str                # source-transaction id
    components: tuple[str, ...]  # every manifest component consuming this source path


def registry_dir(paths: Paths) -> Path:
    return paths.under("state", "source-registry")


def record_path(paths: Paths, source_rel: str) -> Path:
    """Record identity mirrors the journal identity: readable stem + full domain-separated
    SHA-256 of the runtime-relative source path (distinct paths can never collide)."""
    digest = hashlib.sha256(("lhpc-registry:" + source_rel).encode("utf-8")).hexdigest()
    stem = validators.path_component(source_rel.rsplit("/", 1)[-1], field="source")
    return registry_dir(paths) / f"{stem}-{digest}.json"


def _valid(d: object, source_rel: str) -> bool:
    if not isinstance(d, dict) or d.get("version") != REGISTRY_VERSION:
        return False
    # Unknown extra fields (e.g. `strategy`) are ignored.
    for f in ("source_rel", "remote", "selector", "resolved_commit", "txn_id"):
        if not isinstance(d.get(f), str):
            return False
    if d["source_rel"] != source_rel:                       # record must describe ITS path
        return False
    if d["selector"] not in _SELECTORS:
        return False
    if not isinstance(d.get("adopted_at"), (int, float)) or isinstance(d.get("adopted_at"), bool):
        return False
    comps = d.get("components")
    return isinstance(comps, list) and all(isinstance(c, str) and c for c in comps)


def write_record(paths: Paths, rec: RegistryRecord) -> bool:
    """Atomically persist (replace) the ownership record. Returns False on ANY failure so the
    activation transaction can fail closed instead of reporting an un-owned activation."""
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
    """TRI-STATE registry read — the registry is UNTRUSTED persistent state:

      * ("absent", None, "")       — safely proven absent (FileNotFoundError only);
      * ("valid",  record, "")     — safely readable, strictly valid;
      * ("unsafe", None, reason)   — PRESENT but malformed, symlinked, a directory, special,
                                     inaccessible, mismatched, or otherwise unreadable.

    "absent" proves no ownership; every "unsafe" state must BLOCK destructive operations
    and confirmation with zero mutation (the leaf is retained as evidence)."""
    rp = record_path(paths, source_rel)
    try:
        raw = runtime_fs.read_text_regular(paths, rp)
    except FileNotFoundError:
        return "absent", None, ""
    except (OSError, PathContainmentError, ValueError) as exc:
        return "unsafe", None, (f"ownership record for {source_rel!r} is present but "
                                f"unreadable/unsafe ({exc}) — resolve it manually")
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
    """Convenience non-destructive read: a record only when SAFELY VALID; absent/unsafe ->
    None. Mutation authorities must use `record_state` (tri-state) instead — an unsafe
    record must BLOCK, never look absent."""
    state, rec, _ = record_state(paths, source_rel)
    return rec if state == "valid" else None


def recorded_selector(paths: Paths, source_rel: str, default: str = "pinned") -> str:
    """The selector a source was installed from (its valid record), else `default` (U2: the lane a bare update keeps)."""
    rec = read_record(paths, source_rel)
    return rec.selector if rec is not None else default


def stale_build_verb(paths: Paths, stack, comp_id: str, state) -> str:
    """`update` or `build`, the command a stale build's start block names (`lhpc <verb> <stack>`): a clean checkout off
    its pin (`state` DIFFERS, the caller's probe) installed from the `pinned` selector is moved back to its pin and
    built by `lhpc update`; one on `dev` or `stable` (an update would fetch its lane's newer tip), one without a valid
    record, or one dirty or at its pin is rebuilt as it is (`lhpc build`)."""
    from .model import SourceState
    spec = getattr(stack.component(comp_id) if stack is not None and comp_id else None, "source", None)
    pinned = spec is not None and state == SourceState.DIFFERS and recorded_selector(paths, spec.path, default="") == "pinned"
    return "update" if pinned else "build"


def update_components(paths: Paths, source_rel: str, components) -> bool:
    """Rewrite ONLY the record's live consumer membership (departure decrement / install
    re-join). Refuses an empty membership — the caller removes the leaf+record instead.
    Returns False when the record is absent/unsafe or the write fails."""
    state, rec, _why = record_state(paths, source_rel)
    if state != "valid" or not components:
        return False
    import dataclasses
    return write_record(paths, dataclasses.replace(
        rec, components=tuple(sorted(set(components)))))


def remove_record(paths: Paths, source_rel: str) -> bool:
    """Remove the record for an uninstalled source (no-follow; missing is success)."""
    try:
        runtime_fs.unlink(paths, record_path(paths, source_rel))
        return True
    except FileNotFoundError:
        return True
    except (OSError, PathContainmentError):
        return False


def verify_identity(paths: Paths, system, config, comp, dest: Path,
                    components: tuple = (), handle=None, accept_head: str = "") -> tuple:
    """THE authoritative CURRENT ownership-and-identity proof for an EXISTING managed source
    leaf — required (under the applicable source lock) before every destructive action
    (update overwrite, uninstall, clean). A valid
    registry file alone is NOT sufficient: the leaf must match it NOW, with a POSITIVE
    identity proof. Returns `(record, "verified")` or `(None, typed-reason)` —
    the caller must fail closed.

      * registry PRESENT-BUT-UNSAFE -> BLOCK (never treated as absent);
      * the leaf must be a DIRECTORY (a symlink or any other leaf is identity drift);
      * at least ONE positive proof must succeed — HEAD equals the
        recorded resolved commit, or the actual origin matches the recorded/effective
        remote. Path + leaf kind alone (a non-Git directory with nothing provable) is NOT
        ownership: destructive authorization is refused (re-adopt or remove manually);
      * a source without a record is not LHPC's: refused (re-adopt it with `lhpc install`).

    `handle` (a `source_fs.SourceLeafHandle`) BINDS the proof to a captured leaf: the kind
    comes from the capture and every git query runs against the handle's fd-pinned path —
    so the identity verified is EXACTLY the inode later re-proven at the irreversible step."""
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
            kind = source_fs.leaf_kind(paths, dest)   # descriptor-proven, no-follow
        except PathContainmentError as exc:
            return None, f"source parent unsafe: {exc}"
    if kind != "dir":
        return None, (f"identity drift: recorded a managed directory but the leaf is "
                      f"{kind} — refusing")
    proven = False
    # Remote checks: the recorded remote AND the current effective remote must both match
    # the tree's actual origin (where non-empty) — a changed remote is identity drift.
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
        # The manifest moving its remote (no local.toml override) is not drift: the origin = the
        # recorded remote and the commit check below prove LHPC's clone; the update re-clones.
        moved = bool(rec.remote and rec.resolved_commit) and comp.id not in config.remotes
        if effective and not moved and _norm_remote(actual) != _norm_remote(effective):
            return None, (f"identity drift: origin {actual or '(none)'!r} != configured "
                          f"remote {effective!r} — refusing")
        proven = bool(actual)                     # a positive, non-vacuous origin match
    # Commit check: the tree must be at exactly the HEAD a move the user confirmed named (`accept_head`, only the
    # source update path; STABLE-LANE R11/R-1; then the origin match above is the proof), else at exactly the recorded
    # resolved commit: a confirmed HEAD is never stood in for by the record (G2-STABLELANE-S2 B1).
    if rec.resolved_commit:
        actual_head = head(system.runner, git_dest)
        if actual_head != (accept_head or rec.resolved_commit):
            return None, (f"identity drift: HEAD {actual_head[:12] or '(unknown)'} != "
                          f"{'confirmed ' + accept_head[:12] if accept_head else 'recorded ' + rec.resolved_commit[:12]}"
                          f" — the tree changed since {'the warning you confirmed' if accept_head else 'LHPC adopted it'}"
                          "; refusing")
        proven = proven or actual_head == rec.resolved_commit
    if not proven:
        # Path + leaf kind alone is NOT ownership: a manually replaced clean non-Git
        # directory must never be destroyed merely because it occupies a registered path.
        return None, ("content identity unprovable (no commit or origin proof for this "
                      "managed directory) — non-destructive; re-adopt or remove it manually")
    return rec, "verified"


def _rel(paths: Paths, dest: Path) -> str:
    import os
    return os.path.relpath(str(dest), str(paths.runtime_root))


def head(runner, dest, timeout: float = 5.0) -> str:
    """`dest`'s checked-out commit (`git rev-parse HEAD`, stripped), "" when git fails."""
    r = runner.run(["git", "-C", str(dest), "rev-parse", "HEAD"], timeout)
    return (r.stdout or "").strip() if r.returncode == 0 else ""


def norm_remote(url: str) -> str:
    """Public alias of the remote normalizer (shared-remote coherence uses the same
    comparison)."""
    return _norm_remote(url)


def _norm_remote(url: str) -> str:
    """Compare remotes ignoring trivial spelling differences (trailing `/`, `.git`,
    `https://` vs `git@host:` forms)."""
    u = url.strip().rstrip("/")
    u = u.removesuffix(".git")
    if u.startswith("git@") and ":" in u:
        host, _, path = u[4:].partition(":")
        u = f"https://{host}/{path}"
    return u.lower()
