"""Self-update: lhpc's own version / git / upstream state.

lhpc is normally installed as an EDITABLE git checkout, so it updates ITSELF by fast-forwarding that
checkout (`git fetch` + `git merge --ff-only`); the console restart is systemd's on the one-click path (helper unit's `OnSuccess=/OnFailure=lhpc-web.service`, see `updater_units`) and the operator's on the CLI `--apply` path —
a flow kept deliberately separate from the managed-component update machinery (installer / clone).

Design rules:
  * LOCAL git (`rev-parse`, `status`, `show`, `merge`, `reset`) is not a network call; the UPSTREAM
    comparison (`fetch`) is, so it runs ONLY from explicit actions / a startup thread and is CACHED to
    a state marker. GET pages read the marker via `status_view()` — never git, never network.
  * Every git subprocess is bounded and fail-soft: any failure degrades to "unknown" (grey footer),
    never a crash or a 500.
  * A DIRTY tree is refused by default (would overwrite local edits); `apply_update(force=True)`
    discards local changes and hard-aligns to upstream only when the operator opts in.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from ..version import __version__
from . import abortflag, netbudget, runtime_fs
from .paths import PathContainmentError, Paths
from .probes.backends import CommandResult, System

_REMOTE = "origin"
_LOCAL_TIMEOUT = 5.0
# The advance itself (the merge, or the forced reset + clean) writes the changed tree: on a slow SD
# card that takes far longer than a read, and a git cut off mid-checkout leaves a half-written tree.
_APPLY_TIMEOUT = 300.0
_NET_TIMEOUT = 25.0
_MARKER = ("state", "selfupdate.json")
_LOCK = ("state", "locks", "selfupdate.lock")
_CTRL_RUNTIME_LOCK = ("state", "locks", "controller-runtime")
_VERSION_RE = re.compile(r"""__version__\s*=\s*["']([^"']+)["']""")


class SelfUpdateBusy(Exception):
    """Another self-update holds the interprocess lock."""


class UpdateLockError(Exception):
    """The self-update lock could not be opened safely (unsafe runtime state)."""


@contextmanager
def update_lock(paths: Paths):
    """The ONE dedicated, runtime-owned, no-follow interprocess self-update lock. Held (NON-BLOCKING)
    across the WHOLE operation — fetch/ref resolution, merge/reset/clean and cache writes — so a
    concurrent apply fails promptly (`SelfUpdateBusy`) with zero git/marker mutation, and explicit/startup checks
    can defer. Raises `UpdateLockError` if the lock leaf cannot be opened safely."""
    try:
        fh = runtime_fs.open_lock(paths, paths.under(*_LOCK))
    except (OSError, PathContainmentError) as e:
        raise UpdateLockError(str(e)) from e
    try:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            raise SelfUpdateBusy() from e
        yield
    finally:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        fh.close()


class ControllerRuntimeBusy(Exception):
    """The controller-runtime lock is held incompatibly — either the web server holds it
    SHARED (so an apply cannot take it EXCLUSIVE) or an apply holds it EXCLUSIVE (so the
    web server cannot start). Fail-closed, never block."""


class ControllerRuntimeLockError(Exception):
    """The controller-runtime lock leaf could not be opened safely (unsafe runtime state)."""


@contextmanager
def controller_runtime_lock(paths: Paths, *, exclusive: bool):
    """The runtime-owned, no-follow controller-runtime flock at `state/locks/
    controller-runtime`. Prevents the running web server from having its own source mutated
    underneath it: `lhpc web` holds it SHARED (`exclusive=False`) for its whole lifetime;
    `self-update --apply` takes it EXCLUSIVE (`exclusive=True`) BEFORE the self-update
    `update_lock` (fixed lock order — no inversion). Both acquisitions are NON-BLOCKING:
    an incompatible holder raises `ControllerRuntimeBusy` immediately (never a hang). There
    is NO shared→exclusive upgrade — each caller opens its own descriptor. The kernel drops
    the flock automatically if the holder dies."""
    try:
        fh = runtime_fs.open_lock(paths, paths.under(*_CTRL_RUNTIME_LOCK))
    except (OSError, PathContainmentError) as e:
        raise ControllerRuntimeLockError(str(e)) from e
    mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
    try:
        try:
            fcntl.flock(fh.fileno(), mode | fcntl.LOCK_NB)
        except OSError as e:
            raise ControllerRuntimeBusy() from e
        yield
    finally:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        fh.close()


def repo_root() -> Path | None:
    """The git checkout that contains this lhpc package, or None when lhpc is not a git checkout
    (a plain wheel install) — in which case self-update is simply unavailable. Walks up from the
    package directory to the first ancestor that has a `.git` AND still contains `lhpc/version.py`."""
    import lhpc

    pkg = Path(lhpc.__file__).resolve().parent            # …/lhpc
    for d in (pkg.parent, *pkg.parent.parents):
        if (d / ".git").exists() and (d / "lhpc" / "version.py").is_file():
            return d
    return None


def installed_version() -> str:
    """The version the venv's install of lhpc recorded (its distribution metadata, written by the
    last `pip install -e`), or "" when there is none. A checkout that moved without a sync still
    imports its new code but keeps the old record."""
    from importlib import metadata
    try:
        return metadata.version("loraham-pi-control")
    except metadata.PackageNotFoundError:
        return ""


# `venv_unsynced` when either version cannot be read: not proven in sync (fail closed).
VENV_UNKNOWN = "unknown"


def venv_unsynced(root: Path | None) -> str:
    """"installed <a>, checkout <b>" when the venv's recorded version differs from the version in
    the checkout at `root`; VENV_UNKNOWN when either cannot be read (an unreadable version file,
    no declaration in it, no distribution metadata); "" when they match or lhpc is not a git
    checkout (`root` None). Needs no state of its own, so it finds a failed sync whose
    `venv-unsynced` record was never written; a source change that keeps the version number is
    not seen."""
    if root is None:
        return ""
    try:
        m = re.search(r'__version__\s*=\s*"([^"]+)"',
                      (root / "lhpc" / "version.py").read_text(encoding="utf-8"))
    except OSError:
        return VENV_UNKNOWN
    have = installed_version()
    if not (m and have):
        return VENV_UNKNOWN
    return "" if m.group(1) == have else f"installed {have}, checkout {m.group(1)}"


# ONE budget for the one-click helper: lhpc-selfupdate.service stops it at its TimeoutStartSec (900 s; a unit's
# bytes are frozen), less than the helper's own bounds add up to on a slow forced path (fetch 25 + reset 300 +
# clean 300 + venv sync 600 + lock wait 30 + unit verifier 60 + proxy re-render 120 s). Under the helper every step
# is clipped to what is left of the unit's limit less HELPER_MARGIN_S, so the helper's own message is recorded before
# systemd would stop it; a spent budget starts nothing (that step reads as timed out or not started). Outside the
# helper (the operator's shell) nothing is clipped.
HELPER_MARGIN_S = 30.0
_BUDGET_END = [None]                           # the helper's monotonic deadline while it runs, else None


def helper_budget_s() -> float:
    from . import updater_units
    unit = updater_units.render(updater_units.HELPER_UNIT, "/r", "/c", "/v")
    return float(re.search(r"^TimeoutStartSec=(\d+)\s*$", unit, re.MULTILINE).group(1)) - HELPER_MARGIN_S


@contextmanager
def helper_budget():
    _BUDGET_END[0] = time.monotonic() + helper_budget_s()
    try:
        yield
    finally:
        _BUDGET_END[0] = None


def clip(timeout: float) -> float:
    """`timeout`, or less: what is left of the helper's budget (0.0 when it is spent)."""
    end = _BUDGET_END[0]
    return timeout if end is None else max(0.0, min(timeout, end - time.monotonic()))


def run_within(argv: list, timeout: float, pass_fds: tuple = ()) -> subprocess.CompletedProcess:
    """`argv` run with its output captured as text and `timeout` clipped to the helper's budget; a spent budget
    starts nothing. `pass_fds`: descriptors the child inherits."""
    if (t := clip(timeout)) <= 0:
        raise subprocess.SubprocessError("the update's time budget is spent")
    return subprocess.run(argv, capture_output=True, text=True, timeout=t, check=False, pass_fds=pass_fds)


def _git(system: System, root: Path, args: list[str], timeout: float, net: bool = False):
    """git in `root`; `net=True` (a command that reaches the remote) also keeps to a console request's budget."""
    if (t := clip(timeout)) <= 0:
        return CommandResult(124, "", "", timed_out=True)       # the helper's budget is spent: nothing starts
    argv = ["git", "-C", str(root), *args]
    return netbudget.run(system.runner.run, argv, t) if net else system.runner.run(argv, timeout=t)


# Strip ANSI/OSC escapes, C0/C1 control chars, and Unicode box-drawing/block glyphs — the noise that
# makes a raw git/pip tail render as garbage in an HTML flash. Kept module-level so the sanitizer is
# tested directly.
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_NOISE_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f─-▟]")


def _summarize_output(text: str, limit: int = 200) -> str:
    """Reduce raw command output (git/pip stderr, possibly multi-line with ANSI colour, indented
    `hint:` blocks, or Unicode box-drawing) to ONE clean, bounded, single-line human string safe to
    drop into a status summary. Empty input → ''. This is presentation hygiene only; the underlying
    command result is unchanged. Never given a fetch's output (it may name the remote with its secret:
    `check_upstream` reports a failed fetch by its exit code)."""
    if not text:
        return ""
    cleaned = _NOISE_RE.sub(" ", _ANSI_RE.sub("", text))
    # Collapse every whitespace run (incl. the now-stripped newlines) to single spaces, so nothing
    # depends on HTML/terminal whitespace handling downstream.
    collapsed = " ".join(cleaned.split())
    if len(collapsed) > limit:
        collapsed = collapsed[:limit].rstrip() + "…"
    return collapsed


# What a shown URL may be (a whitelist: anything else is URL_HIDDEN, whatever secret it may carry):
# `scheme://host[:port]/path`, rebuilt without userinfo, query and fragment (host: a dotted name, localhost or
# [IPv6]; port: a number); an scp-style `git@host:path`
# (a user name, no secret); a local path (no `:`, which git would read as host:path, no `@ ? #`).
URL_HIDDEN = "<URL not shown>"
_URL_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*)://([^/?#]*)([^?#]*)(?:[?#].*)?", re.DOTALL)
# A host has a dot (a lone label may be a token typed where the `@` should be), or is localhost or [IPv6].
_HOSTPORT_RE = re.compile(r"(?:[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+|localhost|\[[0-9A-Fa-f:.]+\])(?::[0-9]{1,5})?",
                          re.IGNORECASE)
_SCP_RE = re.compile(r"[\w.-]+@[\w.-]+:[^@\s]*")
_LOCAL_RE = re.compile(r"[^:@?#]+")


def redact_url(url: str) -> str:
    """ONE configured URL as it may be shown (the whitelist above), else URL_HIDDEN."""
    s = url or ""
    if _SCP_RE.fullmatch(s) or _LOCAL_RE.fullmatch(s):
        return s
    m = _URL_RE.fullmatch(s)
    if m:
        scheme, authority, path = m.groups()
        hostport = authority.rpartition("@")[2]               # the userinfo, whatever it holds, goes
        if _HOSTPORT_RE.fullmatch(hostport) or (scheme.lower() == "file" and not hostport):
            return f"{scheme}://{hostport}{path}"
    return URL_HIDDEN


def origin_info(system: System, root: Path, official: str) -> dict:
    """Where self-update fetches from, read ONCE here for every checkout it fetches for: the EFFECTIVE
    `origin` URL (`git remote get-url`, which applies `insteadOf`), compared with the manifest's official
    URL, then shown without its userinfo. `{present, display, canonical, line}`; the raw URL never leaves
    this function. An official URL that normalises to "" (degenerate) never matches; with none declared
    there is no official repo to name."""
    from .service_base import _canon_git_url
    # A configured, non-empty URL first: with it unset or empty, get-url still answers "origin" (a path).
    c = _git(system, root, ["config", "--get", f"remote.{_REMOTE}.url"], _LOCAL_TIMEOUT)
    r = _git(system, root, ["remote", "get-url", _REMOTE], _LOCAL_TIMEOUT) if c.returncode == 0 and c.stdout.strip() else None
    raw = r.stdout.strip() if r is not None and r.returncode == 0 else ""
    if not raw:
        return {"present": False, "display": "", "canonical": False, "line": ""}
    want = _canon_git_url(official)
    canonical = bool(want) and _canon_git_url(raw) == want
    display = redact_url(raw)
    line = f"updates from {display}"
    if not canonical and official:
        line += f" (different from the official repo {redact_url(official)})"
    return {"present": True, "display": display, "canonical": canonical, "line": line}


def local_state(system: System) -> dict:
    """NETWORK-FREE local snapshot: version + HEAD + branch + dirtiness. `is_git` is False when lhpc
    is not a git checkout (self-update unavailable)."""
    root = repo_root()
    st = {"is_git": root is not None, "version": __version__, "root": str(root) if root else "",
          "head": "", "head_short": "", "branch": "", "dirty": False, "status_ok": True}
    if root is None:
        return st
    r = _git(system, root, ["rev-parse", "HEAD"], _LOCAL_TIMEOUT)
    if r.returncode == 0:
        st["head"] = r.stdout.strip()
        st["head_short"] = st["head"][:9]
    b = _git(system, root, ["rev-parse", "--abbrev-ref", "HEAD"], _LOCAL_TIMEOUT)
    if b.returncode == 0 and b.stdout.strip() != "HEAD":
        st["branch"] = b.stdout.strip()
    # A tree is dirty if it has tracked modifications OR non-ignored untracked files/dirs — an
    # update would clobber both. `git status --porcelain` lists untracked paths (as `?? …`) while
    # honouring .gitignore, so ignored runtime artifacts (e.g. a `.venv/`) never count as dirty.
    s = _git(system, root, ["status", "--porcelain"], _LOCAL_TIMEOUT)
    st["dirty"] = bool(s.returncode == 0 and s.stdout.strip())
    st["status_ok"] = s.returncode == 0                  # a failed or timed-out read is not "clean"
    return st


def local_changes(system: System, limit: int = 20) -> tuple[str, ...]:
    """NETWORK-FREE: the actual `git status --porcelain` lines behind `local_state()["dirty"]`: *why* an overwrite
    is needed. The overwrite path runs `git reset --hard` + `git clean -ffd`, so these are precisely the paths that
    would be discarded — name them before asking anyone to tick the box. Bounded, and truncation is
    DISCLOSED ("… and N more") rather than silent. Fail-soft: any git error -> ()."""
    root = repo_root()
    if root is None:
        return ()
    s = _git(system, root, ["status", "--porcelain"], _LOCAL_TIMEOUT)
    if s.returncode != 0:
        return ()
    lines = [ln for ln in s.stdout.splitlines() if ln.strip()]
    if len(lines) <= limit:
        return tuple(lines)
    return (*lines[:limit], f"… and {len(lines) - limit} more")


def divergence(system: System) -> tuple[int, int]:
    """NETWORK-FREE `(ahead, behind)` of HEAD vs the already-fetched `origin/<branch>` ref.

    Uses the remote-tracking ref the last 'check for updates' fetch populated, so no network call.
    Fail-soft to `(0, 0)` on any git error / missing ref — exactly like `ff_blocked`, so a transient
    git problem never invents a divergence."""
    root = repo_root()
    if root is None:
        return (0, 0)
    br = local_state(system).get("branch") or "main"
    r = _git(system, root, ["rev-list", "--left-right", "--count", f"HEAD...{_REMOTE}/{br}"],
             _LOCAL_TIMEOUT)
    if r.returncode != 0:
        return (0, 0)
    parts = r.stdout.split()
    if len(parts) != 2:
        return (0, 0)
    try:
        return (int(parts[0]), int(parts[1]))
    except ValueError:
        return (0, 0)


def ff_blocked(system: System, branch: str = "") -> bool:
    """NETWORK-FREE: would a normal (fast-forward-only) update be REFUSED because the local history
    has diverged? True when HEAD is NOT an ancestor of the already-fetched upstream ref AND differs
    from it — i.e. `git merge --ff-only` would fail and only a force (reset --hard) can update. Uses
    the remote-tracking ref populated by the last 'check for updates' fetch, so it makes no network
    call. Fail-soft: any git error / missing ref / not-a-checkout → False (nothing to warn about)."""
    root = repo_root()
    if root is None:
        return False
    local = local_state(system)
    br = branch or local.get("branch") or "main"
    ref = f"{_REMOTE}/{br}"
    up = _git(system, root, ["rev-parse", ref], _LOCAL_TIMEOUT)
    if up.returncode != 0:
        return False                                  # upstream ref not present locally → can't tell
    up_head = up.stdout.strip()
    if not up_head or up_head == local.get("head"):
        return False                                  # up to date → not blocked
    anc = _git(system, root, ["merge-base", "--is-ancestor", "HEAD", ref], _LOCAL_TIMEOUT)
    # `merge-base --is-ancestor` uses EXACTLY: 0 = ancestor (ff-able), 1 = NOT an ancestor
    # (diverged). Any other code (128 bad/ missing ref, runner failure, …) is a real error — fail
    # SOFT to False so a transient git problem never masquerades as divergence and offers a force.
    return anc.returncode == 1


def _version_at(system: System, root: Path, ref: str) -> str:
    """__version__ from `git show <ref>:lhpc/version.py` ('' on failure)."""
    r = _git(system, root, ["show", f"{ref}:lhpc/version.py"], _LOCAL_TIMEOUT)
    if r.returncode != 0:
        return ""
    m = _VERSION_RE.search(r.stdout)
    return m.group(1) if m else ""


def _deps_changed(system: System, root: Path, ref: str) -> bool:
    """True if pyproject.toml differs between HEAD and the fetched upstream ref (hint that the
    operator may need `pip install -e .` after updating)."""
    r = _git(system, root, ["diff", "--name-only", f"HEAD..{ref}", "--", "pyproject.toml"],
             _LOCAL_TIMEOUT)
    return bool(r.returncode == 0 and r.stdout.strip())


def check_upstream(system: System, branch: str = "", official: str = "") -> dict:
    """NETWORK (explicit): fetch the remote branch, then read the upstream HEAD + version LOCALLY.
    Never touches the working tree. Fail-soft: returns {ok: False, error} on any problem. Every answer
    from a checkout carries `origin` (`origin_info` against `official`), a failed fetch too; a failed git
    step is reported by its exit code, never by git's own words (which may name the remote with its secret)."""
    root = repo_root()
    if root is None:
        return {"ok": False, "error": "not a git checkout"}
    org = origin_info(system, root, official)
    br = branch or local_state(system).get("branch") or "main"
    # `--` ends option parsing so a branch name can never be read as a git flag (defence
    # in depth: `br` is derived locally).
    # Explicit forced refspec into the remote-tracking ref: THIS fetch updates
    # `refs/remotes/origin/<br>` regardless of the `remote.origin.fetch` config or a rewritten
    # upstream, so the ancestry below is computed against a fresh ref.
    if not org["present"]:     # no configured URL: a fetch of "origin" would read a directory of that name
        return {"ok": False, "error": "the checkout has no origin URL", "origin": org}
    f = _git(system, root, ["fetch", "--quiet", "--force", _REMOTE, "--",
                            f"refs/heads/{br}:refs/remotes/{_REMOTE}/{br}"], _NET_TIMEOUT, net=True)
    if getattr(f, "not_found", False):
        return {"ok": False, "error": "git not found", "origin": org}
    if f.returncode != 0:
        # git's own words may name the remote with its secret: never shown, the exit code is
        return {"ok": False, "error": f"fetch failed (git rc {f.returncode}); run git fetch in {root} for details",
                "origin": org}
    ref = f"{_REMOTE}/{br}"
    h = _git(system, root, ["rev-parse", ref], _LOCAL_TIMEOUT)
    if h.returncode != 0:
        return {"ok": False, "error": f"no upstream ref {ref} (git rc {h.returncode})",
                "origin": org}
    head = h.stdout.strip()
    return {"ok": True, "origin": org, "branch": br, "upstream_head": head, "upstream_head_short": head[:9],
            "upstream_version": _version_at(system, root, ref),
            "deps_changed": _deps_changed(system, root, ref),
            # Ancestry against the ref THIS fetch just updated (fresh by construction): True means a
            # normal --ff-only apply will REFUSE — proves divergence only, never a force-push.
            "ff_blocked": ff_blocked(system, br)}


# ---- cached marker (the ONLY thing GET pages read) --------------------------------------------

CACHE_MAX_BYTES = 64 * 1024          # a tiny status marker; anything larger is untrusted
CACHE_SCHEMA_VERSION = 1


def read_cache(paths: Paths) -> dict:
    """FILE-SAFE AND SCHEMA-SAFE cached-status read (the ONLY thing GET pages read). It
    must never block, raise, or hand malformed data to presentation code:
      * regular-file only, no-follow, size-gated (`stat_leaf_nofollow` BEFORE the bounded
        `read_text_regular`, which alone caps the read but does not prove the file was not
        larger) — reject an oversized cache (incl. a valid-JSON prefix + padding), never
        truncate;
      * the JSON ROOT and the nested `local`/`upstream`/`identity` values (when present)
        must be dicts of bounded primitives — a scalar/list/wrong-shape payload → `{}`.
    Any unsafe / missing / malformed / wrong-shape cache returns `{}` (rendered as GRAY
    "unknown"), never an exception or a block."""
    import stat as _stat

    from . import runtime_fs as _rfs
    try:
        # `paths.under()` realpath-checks the leaf and raises PathContainmentError (a
        # ValueError) for an ESCAPING symlink — it MUST be inside the try so that case
        # returns {} rather than 500-ing the page (the very case no-follow defends against).
        path = paths.under(*_MARKER)
        stt = _rfs.stat_leaf_nofollow(paths, path)
        if stt is None or not _stat.S_ISREG(stt.st_mode) or stt.st_size > CACHE_MAX_BYTES:
            return {}                                     # absent/symlink/non-regular/oversized
        raw = _rfs.read_text_regular(paths, path, max_bytes=CACHE_MAX_BYTES)
        data = json.loads(raw)
    except (OSError, PathContainmentError, ValueError):
        return {}
    return data if _valid_cache(data) else {}


# Type predicates for cached fields. `bool` is deliberately NOT an int here — a JSON `true`
# must never masquerade as a timestamp/version — and strings are length-bounded so nothing
# unbounded reaches presentation (the whole file is already <= CACHE_MAX_BYTES, but be
# explicit). Any consumed field of the wrong type invalidates the WHOLE envelope -> {}.
_STR_MAX = 512


def _is_str(v) -> bool:
    return isinstance(v, str) and len(v) <= _STR_MAX


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_stamp(v) -> bool:
    """A time stamp: a non-negative int below 2**63 (never a bool)."""
    return _is_int(v) and 0 <= v < 1 << 63


def _is_bool(v) -> bool:
    return isinstance(v, bool)


# {section: {field: predicate}} for EVERY cache field presentation code consumes. A present
# field must satisfy its predicate; absent is always allowed (rendered as unknown/default).
_LOCAL_FIELDS = {"head": _is_str, "head_short": _is_str, "branch": _is_str,
                 "version": _is_str, "root": _is_str, "dirty": _is_bool, "is_git": _is_bool}
_ORIGIN_FIELDS = {"present": _is_bool, "display": _is_str, "canonical": _is_bool, "line": _is_str}


def _is_origin(v) -> bool:
    return isinstance(v, dict) and _valid_section(v, _ORIGIN_FIELDS)


_UPSTREAM_FIELDS = {"ok": _is_bool, "deps_changed": _is_bool, "error": _is_str,
                    "branch": _is_str, "upstream_head": _is_str,
                    "upstream_head_short": _is_str, "upstream_version": _is_str,
                    "ff_blocked": _is_bool,     # absent -> False on read
                    "origin": _is_origin}       # origin_info's sanitized dict (no raw URL)
_IDENTITY_FIELDS = {"ok": _is_bool, "status": _is_str, "reason": _is_str, "checked_at": _is_stamp}
# Outcome of the LAST service-mediated apply (the one-click web update) — shown once the
# console is back so the operator sees what happened while it was down.
_LAST_APPLY_FIELDS = {"ok": _is_bool, "summary": _is_str, "finished_at": _is_stamp}


def _valid_section(sec, fields) -> bool:
    if sec is None:
        return True                                       # absent section is fine
    if not isinstance(sec, dict):
        return False
    return all(pred(sec[k]) for k, pred in fields.items() if k in sec)


def _valid_cache(data) -> bool:
    """Schema-validate a decoded cache envelope: the root must be a dict; `schema_version`
    must be present and exactly the current one (an absent, unknown or future version is
    rejected and renders as unchecked); a present `checked_at` must be a stamp (_is_stamp);
    and every consumed `local`/`upstream`/`identity` field must match its type. Unknown extra
    fields are ignored, not rendered."""
    if not isinstance(data, dict):
        return False                                      # scalar / list / wrong root shape
    sv = data.get("schema_version")
    if not _is_int(sv) or sv != CACHE_SCHEMA_VERSION:
        return False                                      # absent/unknown/future, or "1"/true
    if "checked_at" in data and not _is_stamp(data["checked_at"]):
        return False
    return (_valid_section(data.get("local"), _LOCAL_FIELDS)
            and _valid_section(data.get("upstream"), _UPSTREAM_FIELDS)
            and _valid_section(data.get("identity"), _IDENTITY_FIELDS)
            and _valid_section(data.get("last_apply"), _LAST_APPLY_FIELDS))


def write_cache(paths: Paths, data: dict) -> None:
    try:
        runtime_fs.write_marker(paths, paths.under(*_MARKER), json.dumps(data), 0o600)
    except (OSError, PathContainmentError, ValueError, TypeError):
        pass                                              # cache is best-effort, never fatal


def refresh_cache(system: System, paths: Paths, branch: str = "",
                  identity: dict | None = None, now: int | None = None, official: str = "") -> dict:
    """Do a live upstream check and persist the COMPLETE versioned envelope
    `{schema_version, local, upstream, identity, checked_at}` in ONE atomic write. The
    `identity` verdict (computed by the controller-identity live check in the service
    layer) is embedded HERE so it can never be silently dropped by a later refresh; it is
    a bounded `{checked_at, ok, reason}` dict or None. Returns the computed status_view.

    Called with `identity=None` (e.g. by `apply_update`, which cannot recompute it), the
    PRIOR envelope's identity verdict is CARRIED FORWARD rather than nulled — so an unrelated
    refresh never drops the verdict (single-envelope invariant). The `last_apply` outcome is
    likewise carried forward (only `record_last_apply_strict` writes it)."""
    prior_env = read_cache(paths)
    if identity is None:
        prior = prior_env.get("identity")
        identity = prior if isinstance(prior, dict) else None
    last_apply = prior_env.get("last_apply")
    data = {"schema_version": CACHE_SCHEMA_VERSION,
            "local": local_state(system), "upstream": check_upstream(system, branch, official),
            "identity": identity if isinstance(identity, dict) else None,
            "last_apply": last_apply if isinstance(last_apply, dict) else None,
            "checked_at": int(time.time()) if now is None else int(now)}
    write_cache(paths, data)
    return status_view(paths)


def record_last_apply_strict(paths: Paths, *, ok: bool, summary: str,
                             now: int | None = None, after_units: dict | None = None) -> bool:
    """Merge the outcome of a service-mediated apply into the existing envelope (single atomic
    rewrite; every other field kept as-is) and REQUIRE the write to be durable. Returns True
    only when the envelope was persisted (atomic write + fsync via write_marker), False on any
    write/containment error. The self-update helper uses this so it never deletes the in-flight
    marker on an unrecorded outcome (a silently-lost `write_cache` would hide an incomplete
    update). `after_units` `{ok, summary}`: the outcome once the units this run could not refresh are repaired."""
    env = read_cache(paths)
    if not env:
        env = {"schema_version": CACHE_SCHEMA_VERSION}
    env["schema_version"] = CACHE_SCHEMA_VERSION
    env["last_apply"] = {"ok": bool(ok), "summary": str(summary)[:_STR_MAX],
                         "finished_at": int(time.time()) if now is None else int(now)}
    if after_units:
        env["last_apply"]["after_units"] = after_units
    try:
        runtime_fs.write_marker(paths, paths.under(*_MARKER), json.dumps(env), 0o600)
        return True
    except (OSError, PathContainmentError, ValueError, TypeError):
        return False


def _cstr(v) -> str:
    """Coerce a cached value to a bounded display string (defensive: a future reader
    regression that let a non-string through must not blow up `head[:9]` on a GET)."""
    return v[:_STR_MAX] if isinstance(v, str) else ""


def _cint(v) -> int:
    return v if (isinstance(v, int) and not isinstance(v, bool)) else 0


def status_view(paths: Paths) -> dict:
    """Read-only, network-free, subprocess-free view for the footer / pages, computed from the cached
    marker only. Always returns a version + head to display, plus colors + `update_available`.
    Every cached field is coerced (`_cstr`/`_cint`/`bool`) BEFORE use, so even if `read_cache`
    ever regressed and let malformed data through, rendering can never raise on a GET."""
    cache = read_cache(paths)
    local = cache.get("local")
    local = local if isinstance(local, dict) else {}
    up = cache.get("upstream")
    up = up if isinstance(up, dict) else {}
    org = up.get("origin")
    org = org if isinstance(org, dict) else {}
    # CACHED-ONLY: `is_git`/`available` come from the cached `local.is_git` written by the last
    # refresh (local_state) — NEVER a live `repo_root()`/`.git` probe here, so every GET stays
    # read-only. Absent (no cache yet) -> unavailable/unknown until the startup or explicit
    # "check for updates" refresh populates it. `version` is the
    # in-process running version (not a source-tree probe), fine for display.
    is_git = bool(local.get("is_git") is True)
    version = __version__
    head = _cstr(local.get("head"))
    head_short = _cstr(local.get("head_short")) or (head[:9] if head else "")
    have_up = bool(up.get("ok") is True)
    up_ver = _cstr(up.get("upstream_version"))
    up_head = _cstr(up.get("upstream_head"))

    if not have_up:
        ver_color = commit_color = "grey"
        update_available = False
    else:
        version_changed = bool(up_ver) and up_ver != version
        commit_changed = bool(up_head) and up_head != head
        ver_color = "red" if version_changed else "green"
        commit_color = "green" if not commit_changed else ("red" if version_changed else "yellow")
        update_available = commit_changed
    return {
        "is_git": is_git,
        "available": is_git,
        "version": version, "head": head, "head_short": head_short,
        "branch": _cstr(local.get("branch")), "dirty": bool(local.get("dirty") is True),
        "have_upstream": have_up, "upstream_error": _cstr(up.get("error")),
        "upstream_version": up_ver, "upstream_head_short": _cstr(up.get("upstream_head_short")),
        "deps_changed": bool(up.get("deps_changed") is True),
        # Divergence flag from the last check's fetch (False for old caches without the field):
        # a normal --ff-only apply will REFUSE; proves divergence only, never a force-push.
        "ff_blocked": bool(up.get("ff_blocked") is True),
        # Where updates come from (the last check's `origin_info`, sanitized; kept by a failed fetch too).
        "origin_line": _cstr(org.get("line")), "origin_canonical": bool(org.get("canonical") is True),
        "checked_at": _cint(cache.get("checked_at")),
        "ver_color": ver_color, "commit_color": commit_color,
        "update_available": update_available,
        # Controller identity verdict — CACHED only (never a live check on this read).
        # Absent / unchecked -> None, rendered as "unchecked/unknown".
        "identity": _identity_view(cache.get("identity")),
        # Outcome of the last service-mediated apply (one-click web update) — CACHED only;
        # None until one has run.
        "last_apply": _last_apply_view(cache.get("last_apply")),
    }


def _identity_view(raw):
    """Bounded, shape-safe controller-identity verdict from the cached envelope: a dict
    `{checked_at:int, ok:bool, status:str, reason:str}` or None ('unchecked/unknown').
    `status` is one of `ok` / `unsafe` / `not_applicable` (anything else renders as
    'unchecked'), so presentation can render the NEUTRAL not-self-hosted case distinctly from a
    genuine security failure."""
    if not isinstance(raw, dict):
        return None
    ok = raw.get("ok")
    reason = raw.get("reason")
    if not isinstance(ok, bool):
        return None
    status = raw.get("status")
    if status not in ("ok", "unsafe", "not_applicable"):
        return None
    return {"ok": ok, "status": status,
            "reason": str(reason)[:200] if isinstance(reason, str) else "",
            "checked_at": int(raw["checked_at"]) if isinstance(raw.get("checked_at"), int) else 0}


def _last_apply_view(raw):
    """Bounded, shape-safe last-apply outcome from the cached envelope:
    `{ok:bool, summary:str, finished_at:int}` or None (no service-mediated apply yet), plus
    `after_units` `{ok, summary}` where the run recorded one; a malformed one is left out alone."""
    if not isinstance(raw, dict) or not isinstance(raw.get("ok"), bool):
        return None
    summary = raw.get("summary")
    view = {"ok": raw["ok"],
            "summary": str(summary)[:_STR_MAX] if isinstance(summary, str) else "",
            "finished_at": _cint(raw.get("finished_at"))}
    after = raw.get("after_units")
    if isinstance(after, dict) and isinstance(after.get("ok"), bool) and isinstance(after.get("summary"), str):
        view["after_units"] = {"ok": after["ok"], "summary": after["summary"][:_STR_MAX]}
    return view


# ---- apply + restart guidance -----------------------------------------------------------------

def apply_update(system: System, paths: Paths, *, force: bool = False, before_mutation=None,
                 official: str = "") -> dict:
    """Fast-forward the checkout to the upstream branch (fetching fresh). Returns a result dict:
    {ok, message, dirty, already, deps_changed, new_head_short, new_version}.

    `before_mutation(from_head, to_head, branch, deps_changed)` — if given — is invoked AFTER all
    read-only pre-checks (fetch, already-up-to-date, dirty) and IMMEDIATELY BEFORE the first command
    that advances/resets the checkout. The caller uses it to record its post-update follow-ups; if it
    RAISES, the exception propagates and NO source mutation happens (fail-closed).
      * a non-git install / unreachable upstream → ok=False with a clear message;
      * a DIRTY tree (tracked edits OR non-ignored untracked files/dirs) → ok=False, dirty=True
        (default: DON'T overwrite) unless force=True, which discards tracked changes AND EVERY
        non-ignored untracked path — including nested untracked git repos (`git clean -ffd`) — while
        leaving ignored artifacts like `.venv/`, then hard-aligns to upstream;
      * a clean but DIVERGED history → ff-only fails with a message (force to hard-reset).
    On force, if the reset succeeds but the untracked-cleanup COMMAND fails, the result is
    `{ok:True, cleanup_failed:True, cleanup_error}` — a truthful partial, never a plain success."""
    root = repo_root()
    if root is None:
        return {"ok": False, "message": "Not a git checkout — self-update is unavailable."}
    local = local_state(system)
    if local.get("head") and not local.get("branch"):
        # A detached HEAD (a developer moved the checkout): fast-forwarding it would leave it
        # detached; nothing is fetched or moved until it is back on its branch.
        return {"ok": False, "detached": True,
                "message": "The checkout is not on a branch (detached HEAD) — self-update follows "
                           "a branch; switch the checkout back to it first."}
    br = local.get("branch") or "main"
    up = check_upstream(system, br, official)
    if not up.get("ok"):
        return {"ok": False, "unreachable": True,
                "message": f"Could not reach upstream: {up.get('error', '')}"}
    ref = f"{_REMOTE}/{br}"
    unknown = not local.get("status_ok", True)
    if up["upstream_head"] and up["upstream_head"] == local.get("head") and not (
            force and (local.get("dirty") or unknown)):
        # Up to date by HEAD, but the tree decides whether the update is done: a forced cleanup cut off
        # after its reset leaves untracked files. "Already up to date" is a success only for a tree read
        # clean; else a clean finish is not confirmed (ok=False), the paths are listed, and the operator's
        # overwrite (the forced path below, run again, with fresh consent) finishes the cleanup.
        if local.get("dirty"):
            return {"ok": False, "unconfirmed": True, "changes": list(local_changes(system)),
                    "message": "The checkout is at upstream HEAD but has local changes (modified or untracked "
                               "files), so a clean finish cannot be confirmed — 'overwrite local changes' discards "
                               "them."}
        if unknown:                                   # the tree's state is not known: say so, offer the finish
            return {"ok": False, "unconfirmed": True, "status_unread": True,
                    "message": "The checkout is at upstream HEAD but its state could not be read, so a clean finish "
                               "cannot be confirmed — 'overwrite local changes' retries the update and may discard "
                               "local changes."}
        return {"ok": True, "already": True, "message": "Already up to date.", "deps_changed": False}
    if not force and not local.get("status_ok", True):
        # A status that failed or timed out (a slow card re-hashing a half-written tree) says nothing
        # about local changes: never read it as clean and advance over them.
        return {"ok": False, "status_unread": True,
                "message": "Could not read the checkout's state (git status failed or timed out) — nothing "
                           "was changed. Run the update again; if this repeats, run 'git status' in the "
                           "checkout to see why ('overwrite local changes' updates without it and discards "
                           "any local change)."}
    if local.get("dirty") and not force:
        # Name the paths in `changes` (the caller renders them as details). `message` stays SINGLE
        # LINE — it is flashed verbatim in the GUI, and the sanitizer contract forbids newlines.
        # The paths let the operator tell an accidental artifact from real work before consenting to
        # `reset --hard` + `clean -ffd`.
        return {"ok": False, "dirty": True, "changes": list(local_changes(system)),
                "message": "Local changes are present (modified or untracked files) — updating would "
                           "overwrite them. Re-run with 'overwrite local changes' to discard them "
                           "and update."}
    # Last point before the checkout is advanced/reset: let the caller record its follow-ups
    # (a raise here aborts with ZERO source mutation).
    if before_mutation is not None:
        before_mutation(local.get("head", ""), up["upstream_head"], br, bool(up.get("deps_changed")))
    cleanup_failed = False
    cleanup_error = ""
    if force:
        # Discard tracked changes + align to upstream, THEN remove every non-ignored untracked path.
        # `git clean -ffd`: -d = directories, and the DOUBLE -f also removes nested untracked git
        # repositories (a single -f skips them); ignored paths such as `.venv/` are preserved.
        m = _git(system, root, ["reset", "--hard", ref], _APPLY_TIMEOUT)
        if m.returncode == 0:
            cl = _git(system, root, ["clean", "-ffd"], _APPLY_TIMEOUT)
            if getattr(cl, "timed_out", False):
                m = cl
            elif cl.returncode != 0:
                cleanup_failed = True
                cleanup_error = _summarize_output(cl.stderr or cl.stdout) or "git clean failed"
    else:
        m = _git(system, root, ["merge", "--ff-only", ref], _APPLY_TIMEOUT)
    if getattr(m, "timed_out", False):
        # Cut off by the limit, git may have written part of the new tree. Nothing proves which bytes
        # are git's (another process may have written there meanwhile), so nothing is undone and no
        # lock is removed: the next update lists the changes and the operator decides. Other locks a
        # kill can leave (HEAD.lock, a ref's) are named by git's own error at that next update.
        lock = _index_lock(system, root)
        return {"ok": False, "timed_out": True, "lock": lock,
                "message": "Update could not be applied — git did not finish in the time it had and "
                "may have written part of the update; nothing was undone."
                + (f" Once no git runs in this checkout, remove git's leftover lock: rm {shlex.quote(lock)}."
                   " Then run" if lock else " Run")
                + " the update again; if it lists changed files, 'overwrite local changes' discards them "
                "and completes the update."}
    if m.returncode != 0:
        detail = _summarize_output(m.stderr)
        # THREE distinct outcomes share this branch, kept apart: `--overwrite` runs `reset --hard` +
        # `clean -ffd`, which for a lock file, a read-only filesystem, a full disk or a corrupt index
        # would cost the operator their untracked work and leave the real fault in place.
        if force:
            # The forced path already IS the reset; its failure is not a divergence.
            return {"ok": False,
                    "message": "Update could not be applied — resetting the checkout to upstream "
                    "failed." + (f" {detail}" if detail else "")}
        if up.get("ff_blocked") is True:
            # POSITIVELY proven by the freshly fetched ancestry (`merge-base --is-ancestor` exit 1,
            # fail-soft otherwise): only here is the reset path the actual remedy, and saying so is
            # what keeps the refusal from being a dead end.
            return {"ok": False, "needs_overwrite": True,
                    "message": DIVERGED_MESSAGE + (f" {detail}" if detail else "")}
        return {"ok": False,
                "message": "Update could not be applied — git refused the fast-forward."
                + (f" {detail}" if detail else "")}
    refresh_cache(system, paths, br, official=official)
    out = {"ok": True, "deps_changed": bool(up.get("deps_changed", False)),
           "new_head_short": up.get("upstream_head_short", ""),
           "new_version": up.get("upstream_version", "")}
    if cleanup_failed:
        out.update(cleanup_failed=True, cleanup_error=cleanup_error,
                   message="Update aligned to upstream, but some untracked files could NOT be removed "
                           "— delete them manually, then restart the console.")
    else:
        out["message"] = APPLIED_RESTART_MESSAGE
    return out


def _index_lock(system: System, root: Path) -> str:
    """The path of git's index lock when a cut git left one, else ''. Only named, never removed and
    never followed (a symlink is reported as the link): a lock in doubt is the operator's."""
    r = _git(system, root, ["rev-parse", "--git-path", "index.lock"], _LOCAL_TIMEOUT)
    if r.returncode != 0 or not r.stdout.strip():
        return ""
    lock = os.path.join(root, r.stdout.strip())       # relative to the checkout, or absolute
    return lock if os.path.lexists(lock) else ""


# The request/service path's summary; the operator flow replaces it (it restarted the console itself).
APPLIED_RESTART_MESSAGE = "Update applied — restart the web console to load it."
# A proven divergence: apply_update's, and the operator's before it would stop the running console.
DIVERGED_MESSAGE = "Update could not be applied — the local branch has diverged from upstream."

# The old name stays a tracked link to this file: a box updating from an older version syncs through it.
LOCK_FILE = "requirements.txt"


def venv_sync_argvs(python: str, root) -> list[list[str]]:
    """The venv sync of a checkout: its locked runtime dependencies and build backend, every file
    hash-checked (--force-reinstall: every locked file is reinstalled into the venv, so neither an apt copy a
    system-site venv offers at a locked version nor an older version's files or metadata stay in use), then
    LHPC itself without dependencies and without build isolation (the backend comes from the lock), so pip
    takes nothing from the index that the lock does not name."""
    root = str(root)
    return [[python, "-m", "pip", "install", "--require-hashes", "--no-deps", "--force-reinstall", "-r",
             os.path.join(root, LOCK_FILE)],
            [python, "-m", "pip", "install", "--no-deps", "--no-build-isolation", "-e", root]]


def venv_sync_command(python: str, root) -> str:
    """`venv_sync_argvs` as one shell line an operator can paste."""
    return " && ".join(shlex.join(argv) for argv in venv_sync_argvs(python, root))


def venv_sync(runner, python: str, root, timeout: float, before_stop=lambda: ""):
    """Run the venv sync's steps in order; the first failing result, else the last one.

    Ctrl-C (and a hang-up that has a handler) is held back while the steps run and takes its way out after them:
    a step runs in a process group of its own, so it would go on alone in the venv that the console is started on
    again, and ending pip half-way can leave LHPC itself without a package. When a step fails, its result is
    returned all the same: the failure and its way out are what the operator has to see. `before_stop` runs right
    before a held Ctrl-C is taken: the versions agree by then, so only a record makes the next `--apply` go on. Its text
    goes along as a note: what is left to do, and that the record could not be written."""
    held, old = [], {}

    def hold(signum, _frame):
        held.append(signum)
        if signum == signal.SIGHUP:                       # now: a failed step ends without the hang-up's own way out
            abortflag.leave_lost_terminal()
        try:
            print("Stop asked: finishing the Python packages first, then the update stops.",
                  file=sys.stderr, flush=True)
        except OSError:                                   # the terminal is gone
            pass

    if threading.current_thread() is threading.main_thread():   # signal.signal raises in any other thread
        for sig in (signal.SIGINT, signal.SIGHUP):
            if callable(signal.getsignal(sig)):                 # ignored, or ending the process at once: as it is
                old[sig] = signal.signal(sig, hold)
    try:
        result = _venv_sync_steps(runner, python, root, timeout)
    finally:
        for sig, handler in old.items():
            signal.signal(sig, handler)
    if held and result.returncode == 0:
        said = before_stop()
        try:
            old[held[0]](held[0], None)                   # the way out it would have taken
        except KeyboardInterrupt as cut:
            cut.add_note(said)
            raise
    return result


def _venv_sync_steps(runner, python: str, root, timeout: float):
    for argv in venv_sync_argvs(python, root):
        if (t := clip(timeout)) <= 0:
            return CommandResult(124, "", "", timed_out=True)   # the helper's budget is spent
        result = runner.run(argv, t)
        if result.returncode != 0:
            break
    return result

def restart_instructions(deps_changed: bool = False, deps_sync_cmd: str = "") -> dict:
    """How the operator restarts the web console after an update (lhpc never restarts itself).
    Detects a systemd user-service context via `INVOCATION_ID`. When dependencies changed,
    `deps_sync_cmd` (if given by the caller) is the EXACT editable-install command for the
    deployment — the self-hosted controller passes its deployment interpreter + checkout,
    already shell-quoted. With no controller declared, the dev fallback (`venv_sync_command` with
    `python` in the checkout `.`) is used."""
    under_systemd = bool(os.environ.get("INVOCATION_ID"))
    cmds: list[str] = []
    note = ""
    if deps_changed:
        sync = deps_sync_cmd or venv_sync_command("python", ".")
        cmds.append(f"{sync}    # sync the venv FIRST — dependencies changed (LHPC never installs "
                    "packages for you)")
        note = ("Dependencies changed in this update — run the venv sync command before (or with) the "
                "restart; otherwise the controller is updated but missing Python deps.")
    cmds.append("systemctl --user restart lhpc-web" if under_systemd
                else "stop the console (Ctrl-C) and re-run:  lhpc web")
    return {"under_systemd": under_systemd, "deps_changed": deps_changed, "commands": cmds, "note": note}
