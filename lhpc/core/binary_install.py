"""Binary-channel install transaction — index → verify → extract → publish → probe → receipt.

Pure core (no service facade): every step is a typed, bounded operation, and every failure
leaves the runtime root either untouched or recoverable through the crash journal. The
precedent for the publish half is meshcom-qemu's fetch-qemu.sh/lib-publish.sh (stage → back up
→ rename → restore-on-failure), the precedent for the verification half is lhpc's own
descriptor-safe runtime_fs discipline.

Ordering is the security contract:

  1. the index is fetched bounded + parsed STRICTLY (schema 3 = index-v3);
  2. the entry is the newest one for this box's target (`newest_entry`): its `components` map
     must name EVERY covered component with a well-formed commit; neither those commits nor the
     build-input digests need equal this lhpc's pins (`built_from` is display-only, never the gate);
  3. the tarball is downloaded bounded, then sha256 AND size are verified BEFORE any
     extraction — nothing untrusted is unpacked on an unverified byte stream;
  4. members are validated while streaming (`zstd -dc | tarfile`): regular files/dirs only, no
     absolute paths, no `..`, no symlinks/hardlinks, and EVERY member must fall beneath a
     declared publish root — archive top levels are NEVER treated as ownership (replacing all
     of `src/` or `build/` would destroy unrelated stacks);
  5. only declared publish roots are backed up and replaced, under a three-state journal
     (prepared → publishing → committed) so a crash mid-rename is recoverable;
  6. the exec probe runs from the FINAL path (a staged probe proves nothing about the
     installed tree), with honest missing-library classification;
  7. the receipt is written LAST — an interrupted install reads "not installed", never
     "installed" (that is what makes "no rollback" safe).
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, replace

from . import netbudget, runtime_fs, source_registry, validators
from .paths import PathContainmentError, Paths

INDEX_SCHEMA = 3                  # index-v3: a list of entries per stack, newest first
_INDEX_MAX_BYTES = 1 << 20            # index-v3.json is a few KiB; 1 MiB is a generous ceiling
_ARTIFACT_MAX_BYTES = 512 << 20       # meshtastic (web assets) is the big one at ~53 MB
_HTTP_TIMEOUT_S = 60.0
_PROBE_TIMEOUT_S = 60.0
JOURNAL_REL = ("state", "binary", "install.journal.json")
JOURNAL_STATES = ("prepared", "publishing", "committed")


class BinaryInstallError(Exception):
    """Typed, operator-readable failure. `.remedy` names the source-channel fallback when the
    caller should offer it (the settled decision: an explicit confirm, never a silent switch)."""

    def __init__(self, message: str, *, remedy: str = "", offer_source: bool = True):
        super().__init__(message)
        self.message = message
        self.remedy = remedy
        self.offer_source = offer_source


@dataclass(frozen=True)
class IndexEntry:
    stack: str
    filename: str
    url: str
    sha256: str
    size: int
    components: dict
    runtime_deps: tuple[str, ...]
    target: str
    provenance: dict            # the index's own metadata (built_from, target, os, …), verbatim
    inputs: dict | None = None  # index-v3: {component: sha256 of its build-input sidecar}; v2: None
    published_at: str | None = None  # index-v3: UTC YYYY-MM-DDTHH:MM:SSZ (sorts as text); v2: None


# --- index ---------------------------------------------------------------------------------

def _open_stream(url: str, timeout: float):
    """The network door (HTTPS-only redirects). Tests stub this; every download reaches it through `_open`."""
    req = urllib.request.Request(url, headers={"User-Agent": "lhpc-binary-channel"})
    # Release assets ALWAYS redirect; urllib would happily follow https -> http, and the
    # index carries the artifact hashes, so a downgraded hop defeats the whole chain.
    # On a console request a redirect hop also gets only the time left (urllib would hand it the full timeout again).
    end = time.monotonic() + timeout if netbudget.fail_fast() else None
    opener = urllib.request.build_opener(_HttpsOnlyRedirect(end))
    return opener.open(req, timeout=timeout)


def _open(url: str, timeout: float):
    """THE opener of every download (the index, an artifact): an http:// or file:// URL never opens; with
    LHPC_BINARY_MIRROR set the file comes from the mirror, never from the network."""
    if not url.startswith("https://"):
        raise BinaryInstallError(f"refusing a non-HTTPS download URL: {url}")
    mirror = os.environ.get(MIRROR_ENV, "")
    if mirror:
        return _mirror_file(mirror, url)
    return _open_stream(url, timeout)


# --- L1: the test lab's mirror (DEC-W339) ------------------------------------------------------
# The lab sets LHPC_BINARY_MIRROR=<dir>, filled before its lanes run; production never sets it. In mirror mode the
# mirrored index is the root of trust (its sha256 and sizes still decide every artifact), so the mirror FAILS
# CLOSED: a URL outside the one release, a name not in the mirror or a traversal is a typed refusal, never a live
# fetch.

MIRROR_ENV = "LHPC_BINARY_MIRROR"
_RELEASE_DOWNLOAD = "https://github.com/makrohard/lhpc-binaries/releases/download/binaries/"


def _mirror_file(mirror: str, url: str):
    name = url[len(_RELEASE_DOWNLOAD):] if url.startswith(_RELEASE_DOWNLOAD) else ""
    if not name or "/" in name or ".." in name:
        raise BinaryInstallError(f"the binary mirror {mirror} serves only {_RELEASE_DOWNLOAD}<file>, not {url}")
    try:
        return open(os.path.join(mirror, name), "rb")
    except OSError as exc:
        raise BinaryInstallError(f"{name} is not in the binary mirror {mirror} ({exc.strerror})") from None


class _HttpsOnlyRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse any redirect that leaves HTTPS; with an `end` (a console request), every request this opener opens gets
    only the time left, and none opens past it."""

    def __init__(self, end: float | None = None):
        super().__init__()
        self.end = end

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not str(newurl).startswith("https://"):
            raise urllib.error.URLError(f"refusing a non-HTTPS redirect to {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)

    def https_request(self, req):    # urllib calls this right before it opens each request: the first and every hop
        if self.end is not None:
            req.timeout = min(req.timeout, _left(req.full_url, self.end))
        return req


# --- P1: a transfer failure is retried (DEC-W340) ---------------------------------------------

_RETRY_WAITS = (0, 5, 15, 45, 120)    # the first retry at once, then growing: about 3 min while a user waits
_DEADLINE_S = 600.0                   # one download (all its attempts and waits) ends by about then
# The bound, stated: the deadline caps every wait and every connect (the opener's timeout is the time left, at most
# 60 s; on a console request a redirect hop's connect too) and is checked before every body read; a read then waits
# at most that socket timeout, so a stalled body ends within one timeout of the deadline. A server that trickles its
# status line, headers or chunk-size lines (each byte inside the socket timeout) is bounded per read, not by the
# deadline; name resolution is not bounded at all.
# GitHub's failures (5xx, resets, stalls) are covered; the index's sha256 still decides every file.


def _transient(exc) -> bool:
    """A TRANSFER failure, worth another attempt: a 5xx, a timeout, a reset/refused/aborted connection, a DNS failure,
    a stream cut short; urllib wraps most of them in a URLError, so its reason is classified the same way. Never
    retried: a 4xx, a TLS error (no `ssl.SSLError` is one of the classes below), the HTTPS-only redirect refusal (a
    string reason), a local file error."""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code >= 500
    if isinstance(exc, urllib.error.URLError):
        exc = exc.reason
    return isinstance(exc, (TimeoutError, ConnectionError, socket.gaierror, http.client.HTTPException))


class _Deadline(BinaryInstallError):
    """The download's deadline passed."""


def _left(url: str, end: float) -> float:
    """The time left to the download's deadline, read once per decision; past it, the typed refusal."""
    left = end - time.monotonic()
    if left <= 0:
        raise _Deadline(f"download of {url} did not finish within {_DEADLINE_S:.0f} s — try again later")
    return left


def _read(resp, url: str, end: float) -> bytes:
    """One chunk of what has arrived (`read1`: a trickle cannot hold one call past the deadline), once the deadline
    is checked. A body that ends before its Content-Length is a transfer cut short: http.client returns b"" there,
    not IncompleteRead."""
    _left(url, end)
    chunk = getattr(resp, "read1", resp.read)(1 << 20)
    if not chunk and getattr(resp, "length", None):
        raise http.client.IncompleteRead(b"", resp.length)
    return chunk


_FAST_S = 10.0    # a console request's one read: connect + body
_FAST_HINT = "the page does not wait for retries; check the box's internet connection and try again"


def _once(url: str, attempt):
    """A console request's read (netbudget): ONE attempt within `_FAST_S` (or the request's time left), no retry
    waits; a transfer failure is the typed refusal naming the host."""
    host = urllib.parse.urlsplit(url).hostname or url
    limit = netbudget.limit(_FAST_S)
    if limit is None:
        raise BinaryInstallError(f"could not read {host} (the page's network time is spent): {_FAST_HINT}")
    try:
        return attempt(time.monotonic() + limit)
    except _Deadline:
        reason = f"no answer within {limit:.0f} s"
    except BinaryInstallError:
        raise
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as exc:
        if not _transient(exc):
            raise BinaryInstallError(f"download failed: {exc}") from None
        reason = exc.reason if type(exc) is urllib.error.URLError else exc     # an HTTPError names its code
    raise BinaryInstallError(f"could not read {host} ({reason}): {_FAST_HINT}")


def _retrying(url: str, attempt):
    """`attempt(end)` until it succeeds, with P1's waits after a transfer failure; any other failure, the last one,
    or the deadline ends it with the typed refusal. On a console request: one attempt (`_once`)."""
    if netbudget.fail_fast():
        return _once(url, attempt)
    end = time.monotonic() + _DEADLINE_S
    for planned in (*_RETRY_WAITS, None):
        try:
            return attempt(end)
        except BinaryInstallError:
            raise
        except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as exc:
            if planned is None or not _transient(exc):
                raise BinaryInstallError(f"download failed: {exc}") from None
            wait = min(planned, _left(url, end))
            print(f"download failed: {exc} — retrying in {wait:.0f} s", file=sys.stderr, flush=True)
            time.sleep(wait)
    raise AssertionError("unreachable")    # pragma: no cover


def _local(fn, *args):
    """A staging-file operation (open, write, close): its OSError (a full disk, a network filesystem's timeout) is
    local, so it is the typed refusal at once, never classified as a transfer failure."""
    try:
        return fn(*args)
    except OSError as exc:
        raise BinaryInstallError(f"cannot write the download: {exc}") from None


def _remove_staging(p) -> None:
    """A failed download's file goes; a removal that fails is reported, never taken for done."""
    try:
        os.unlink(p)
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise BinaryInstallError(f"could not remove the partial download {p}: {exc}") from None


def _http_get(url: str, max_bytes: int) -> bytes:
    """The index read: bounded, through the one opener, retried like an artifact."""
    def attempt(end):
        data = bytearray()
        with _open(url, min(_HTTP_TIMEOUT_S, _left(url, end))) as resp:
            while chunk := _read(resp, url, end):
                data += chunk
                if len(data) > max_bytes:
                    raise BinaryInstallError(f"download exceeds the {max_bytes} byte bound: {url}")
        return bytes(data)
    return _retrying(url, attempt)


def fetch_index(index_url: str) -> dict:
    """Bounded fetch + STRICT parse of a schema-3 (index-v3) index."""
    raw = _http_get(index_url, _INDEX_MAX_BYTES)
    try:
        idx = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise BinaryInstallError(f"binary index is not valid JSON ({exc})") from None
    if not isinstance(idx, dict) or idx.get("schema") != INDEX_SCHEMA:
        raise BinaryInstallError(
            f"binary index schema {idx.get('schema') if isinstance(idx, dict) else '?'} is not "
            f"supported (this lhpc reads schema {INDEX_SCHEMA}) — update lhpc or use --source")
    if not isinstance(idx.get("stacks"), dict):
        raise BinaryInstallError("binary index has no stacks table")
    if set(idx) != {"schema", "stacks"}:                            # index-v3 names no other key
        raise BinaryInstallError("binary index (schema 3) has keys other than schema and stacks")
    return idx


def index_entries(idx: dict, stack_id: str) -> list:
    """Every published entry for `stack_id`, newest first: index-v3's list (each entry validated;
    a malformed one refuses the whole read, never a silent skip; none published = [])."""
    lst = idx["stacks"].get(stack_id, [])
    if not isinstance(lst, list):
        raise BinaryInstallError(f"binary index list for {stack_id!r} is malformed")
    if not all(isinstance(e, dict) for e in lst):
        raise BinaryInstallError(f"binary index list for {stack_id!r} is malformed")
    return [_parse_entry(stack_id, e) for e in lst]


def _parse_entry(stack_id: str, e: dict) -> IndexEntry:
    # dict() would turn `[]` into {} and an array of pairs into a map: the schema says object.
    if not isinstance(e.get("components"), dict) or not isinstance(e.get("inputs"), dict):
        raise BinaryInstallError(f"binary index entry for {stack_id!r} is invalid (components/inputs not an object)")
    try:
        entry = IndexEntry(
            stack=stack_id, filename=str(e["filename"]), url=str(e["url"]),
            sha256=str(e["sha256"]), size=int(e["size"]),
            components=dict(e["components"]),
            runtime_deps=tuple(str(x) for x in e.get("runtime_deps", ())),
            target=str(e["target"]),
            provenance={k: e.get(k) for k in
                        ("lhpc_commit", "builder_commit", "container_digest", "smoke",
                         "built_from", "target", "os", "channel", "web_version")},
            inputs=dict(e["inputs"]),
            published_at=e.get("published_at"),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise BinaryInstallError(f"binary index entry for {stack_id!r} is invalid ({exc})") from None
    if not validators.is_hex(entry.sha256, 64):
        raise BinaryInstallError("binary index entry has a malformed sha256")
    if entry.size <= 0 or entry.size > _ARTIFACT_MAX_BYTES:
        raise BinaryInstallError(f"binary artifact size {entry.size} is out of bounds")
    if entry.filename != f"{stack_id}-{entry.sha256}.tar.zst":
        raise BinaryInstallError("binary index entry filename is not content-addressed")
    if not all(isinstance(k, str) and isinstance(v, str) for k, v in entry.components.items()):
        raise BinaryInstallError("binary index components map is malformed")
    if not all(k in entry.components and validators.is_hex(v, 64)
                      for k, v in entry.inputs.items()):
        raise BinaryInstallError("binary index inputs map is malformed")
    if not _utc_stamp(e.get("published_at")):
        raise BinaryInstallError("binary index entry has a malformed published_at")
    smoke = entry.provenance.get("smoke")
    if smoke != {"mode": "mandatory", "result": "passed"}:
        raise BinaryInstallError(
            f"binary artifact for {stack_id!r} did not pass a mandatory smoke test — refusing")
    if stack_id == WEB_STACK and not _web_fields_ok(entry):
        raise BinaryInstallError("binary index entry for the web client lacks a valid channel, "
                                 "web_version or component commit")
    return entry


WEB_STACK = "meshtastic-web"
_WEB_VERSION = re.compile(r"[A-Za-z0-9.@+_-]{1,64}")  # the publisher's label rule (lhpc-binaries lib_index.py)


def _web_fields_ok(entry: IndexEntry) -> bool:
    """A web-client entry (`select_web`) names its channel (stable|dev), a version label `web_version` and
    40-hex commits for the client and the meshtasticd its smoke ran against; missing = malformed."""
    v = entry.provenance.get("web_version")
    return (entry.provenance.get("channel") in ("stable", "dev")
            and isinstance(v, str) and bool(_WEB_VERSION.fullmatch(v))
            and all(validators.is_hex(entry.components.get(c), 40) for c in (WEB_STACK, "meshtastic")))


def _utc_stamp(v) -> bool:
    """index-v3's `published_at`: UTC `YYYY-MM-DDTHH:MM:SSZ` exactly, and a real date and time."""
    if not isinstance(v, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", v):
        return False
    try:
        time.strptime(v, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return False
    return True


class BinaryNoneCompatible(BinaryInstallError):
    """No published binary this lhpc can install (index-v3): none for this target, or the newest one does not
    cover every component this lhpc's binary spec covers. The caller names the ways out in order: self-update
    first, source second; nothing parses the message."""


class BinaryNonePaired(BinaryInstallError):
    """No `stable`/`dev` web client of that channel was smoked against the installed meshtasticd
    (`select_web`): the one typed refusal; an unreachable or malformed index stays plain."""


def newest_entry(entries: list, target: str, covers) -> IndexEntry:
    """THE binary lane's target (plan R2, D9), for install AND freshness: the newest entry for `target` by
    `published_at`, proven or not; equal stamps keep the index order (newest first). No commit or build-input
    equality: the entry must name every component in `covers` (an extra one is accepted, another lhpc's wider
    spec), else the typed refusal. A malformed covered commit in ANY entry refuses the index: a clone_required
    checkout follows the entry's commit. An entry the publisher withdrew is simply not listed."""
    for e in entries:
        bad = sorted(c for c in covers if c in e.components and not validators.is_hex(e.components[c], 40))
        if bad:
            raise BinaryInstallError(f"the published binary records a malformed commit for {', '.join(bad)} — refusing")
    mine = [e for e in entries if e.target == target]
    if not mine:
        raise BinaryNoneCompatible(f"no binary is published for {target!r}")
    best = max(mine, key=lambda e: e.published_at or "")       # max keeps the first of equal stamps
    missing = sorted(set(covers) - set(best.components))
    if missing:
        raise BinaryNoneCompatible(f"no published binary covers {', '.join(missing)} yet: install from source")
    return best


def is_newer(entry: IndexEntry, rec, entries) -> bool | None:
    """`entry` is offered over the installed receipt `rec` only when it was published later (D10: a withdrawn
    installed binary stays, never replaced by an older one). The installed artifact's publication time is its
    receipt's. A receipt an older lhpc wrote records none: its install time and every listed stamp of its sha (any
    of them may be a re-publication, under any target) are only upper bounds on that publication, so an entry
    published after the earliest of them is newer; else it cannot be ordered: None, never False (never offered,
    never "current": could not check)."""
    published = entry.published_at or ""
    installed = rec.provenance.get("published_at")
    if _utc_stamp(installed):
        return published > installed
    bound = min([time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(rec.installed_at)),
                 *(e.published_at for e in entries if e.sha256 == rec.artifact_sha256 and _utc_stamp(e.published_at))])
    return True if published > bound else None


def select_web(entries: list, channel: str, daemon_commit: str) -> IndexEntry:
    """THE web-client choice (`meshtastic-web`, index-v3): the FIRST entry (newest first) of the
    selector's `channel` whose smoke ran against the INSTALLED meshtasticd commit. Its web commit is
    never compared with a pin (a `stable`/`dev` client is by definition not the known-working one)."""
    for e in entries:
        if e.provenance.get("channel") == channel and e.components.get("meshtastic") == daemon_commit:
            return e
    raise BinaryNonePaired(
        f"no {channel} web client is published for this meshtasticd ({daemon_commit[:9] or 'none'}) "
        "— the known-working one: lhpc update meshtastic-web --source binary --yes")


def check_target(entry: IndexEntry, target: str) -> None:
    if entry.target != target:
        raise BinaryInstallError(
            f"the published binary targets {entry.target!r}, this box is {target!r}")


def missing_runtime_deps(entry: IndexEntry, dpkg_query) -> list:
    """Packages the artifact needs that are not installed. `dpkg_query(pkg) -> bool` is injected
    (the service passes a real dpkg-s probe; tests pass a fake). lhpc has no sudo, so a gap is a
    typed refusal that NAMES the apt command — never an attempted install."""
    return [p for p in entry.runtime_deps if not dpkg_query(p)]


# --- download + verify ----------------------------------------------------------------------

def download_artifact(entry: IndexEntry, dest_path) -> None:
    """STREAM the artifact to a staging file with an incremental hash, then verify sha256 AND
    size BEFORE the caller may extract anything. Streaming matters: this feature exists for
    small boxes, and buffering a 50 MB artifact in RAM on a 512 MB Zero is how you OOM the
    controller before the hash could ever reject it. A failed verification removes the file.
    A transfer failure is retried (P1, `_retrying`); each attempt starts its file, hash and count afresh."""
    if os.environ.get(MIRROR_ENV) and entry.url.rsplit("/", 1)[-1] != entry.filename:
        raise BinaryInstallError(f"the binary mirror serves {entry.filename} only at its own name, not {entry.url}")

    def attempt(end):
        h, total = hashlib.sha256(), 0           # per attempt: never a failed stream's bytes
        try:
            with _open(entry.url, min(_HTTP_TIMEOUT_S, _left(entry.url, end))) as resp:
                fh = _local(open, dest_path, "wb")
                try:
                    while chunk := _read(resp, entry.url, end):
                        total += len(chunk)
                        if total > entry.size:            # bounded by the PUBLISHED size, not a ceiling
                            raise BinaryInstallError(
                                f"artifact is larger than its published size ({entry.size}) — refusing")
                        h.update(chunk)
                        _local(fh.write, chunk)
                finally:
                    _local(fh.close)
            if total != entry.size:
                raise BinaryInstallError(f"downloaded artifact size {total} != published size {entry.size}")
            if h.hexdigest() != entry.sha256:
                raise BinaryInstallError(
                    f"artifact sha256 mismatch (got {h.hexdigest()[:12]}…, expected "
                    f"{entry.sha256[:12]}…) — refusing to extract")
        except Exception:
            _remove_staging(dest_path)
            raise
    _retrying(entry.url, attempt)


# --- extraction -------------------------------------------------------------------------------

def _under_roots(name: str, roots) -> bool:
    """A path that IS a publish root or lives beneath one."""
    return any(name == r or name.startswith(r + "/") for r in roots)


def _is_root_ancestor(name: str, roots) -> bool:
    """A DIRECTORY entry that is a parent of a publish root (e.g. `src` for
    `src/loraham-daemon/loraham_daemon`). Such directories must exist for the root to be
    placed at all, so the archive legitimately carries them — but ONLY as directories: a
    FILE outside the roots stays refused (that is the rule protecting other stacks)."""
    return any(r == name or r.startswith(name + "/") for r in roots)


# Expansion bounds (the sha256 covers the COMPRESSED bytes only).
_MAX_MEMBERS = 20000
_MAX_MEMBER_BYTES = 512 * 1024 * 1024
_MAX_TOTAL_BYTES = 1024 * 1024 * 1024


def require_zstd() -> None:
    """The artifacts are zstd tarballs and Python 3.11-3.13 has no stdlib zstd — refuse with the
    exact apt command rather than failing halfway through an extraction."""
    if shutil.which("zstd") is None:
        raise BinaryInstallError(
            "zstd is not installed — the binary channel cannot unpack published artifacts "
            "(install it with: sudo apt install -y zstd)")


def validate_and_extract(tar_path, stage_dir, publish_roots) -> list:
    """Stream the verified tarball through member validation into `stage_dir`.

    Returns the runtime-root-relative REGULAR file paths extracted. Every member must be a
    regular file or directory, relative, free of `..`, and beneath a declared publish root."""
    roots = tuple(publish_roots)
    files, seen, total, members = [], set(), 0, 0
    proc = subprocess.Popen(["zstd", "-dc", str(tar_path)], stdout=subprocess.PIPE)
    try:
        with tarfile.open(fileobj=proc.stdout, mode="r|") as tf:
            for m in tf:
                # The compressed artifact is sha256-verified, but its EXPANSION is not bounded
                # by that: a decompression bomb (or a duplicate member overwriting an
                # already-validated file) must be refused before it fills the SD card. Same
                # bounds the publisher enforces.
                members += 1
                if members > _MAX_MEMBERS:
                    raise BinaryInstallError(
                        f"artifact has more than {_MAX_MEMBERS} members")
                total += max(0, m.size)
                if m.size > _MAX_MEMBER_BYTES or total > _MAX_TOTAL_BYTES:
                    raise BinaryInstallError(
                        "artifact expands beyond the accepted size limit")
                # NOT `lstrip("./")`: that strips a CHARACTER SET and would rewrite
                # "../../x" into "x", making the traversal check below dead code.
                name = m.name.removeprefix("./")
                if not name or name == ".":
                    continue
                if m.issym() or m.islnk():
                    raise BinaryInstallError(f"artifact contains a link member: {m.name!r}")
                if not (m.isreg() or m.isdir()):
                    raise BinaryInstallError(f"artifact contains a special member: {m.name!r}")
                if m.name.startswith("/") or ".." in name.split("/"):
                    raise BinaryInstallError(f"artifact member escapes the root: {m.name!r}")
                inside = _under_roots(name, roots)
                if not inside and not (m.isdir() and _is_root_ancestor(name, roots)):
                    raise BinaryInstallError(
                        f"artifact member {name!r} is outside this stack's declared publish "
                        "roots — refusing (it could replace unrelated stacks' files)")
                if name in seen:
                    raise BinaryInstallError(f"artifact contains {name!r} twice")
                seen.add(name)
                target = os.path.join(stage_dir, name)
                if m.isdir():
                    os.makedirs(target, exist_ok=True)
                    continue
                os.makedirs(os.path.dirname(target), exist_ok=True)
                src = tf.extractfile(m)
                if src is None:
                    raise BinaryInstallError(f"artifact member {name!r} is unreadable")
                with open(target, "wb") as out:
                    shutil.copyfileobj(src, out, length=1 << 20)
                os.chmod(target, 0o755 if (m.mode & 0o111) else 0o644)
                files.append(name)
            # The end marker ends the member loop, not the stream: tar pads its last record with
            # zero bytes. Read on to EOF (closing the pipe early cut zstd off mid-write: EPIPE, a
            # nonzero exit on an intact artifact) and require every byte after the marker to be zero.
            while chunk := tf.fileobj.read(1 << 16):
                if chunk.count(0) != len(chunk):
                    raise BinaryInstallError("artifact has data after the tar end marker")
                total += len(chunk)
                if total > _MAX_TOTAL_BYTES:
                    raise BinaryInstallError("artifact expands beyond the accepted size limit")
    finally:
        if proc.stdout:
            proc.stdout.close()
        rc = proc.wait()
    if rc != 0:
        raise BinaryInstallError("artifact decompression failed (zstd)")
    if not files:
        raise BinaryInstallError("artifact contains no files")
    return sorted(files)


# --- crash journal ------------------------------------------------------------------------

def journal_path(paths: Paths):
    return paths.under(*JOURNAL_REL)


def write_journal(paths: Paths, data: dict) -> bool:
    try:
        runtime_fs.mkdir(paths, "state", "binary")
        runtime_fs.write_marker(paths, journal_path(paths), json.dumps(data, indent=1), 0o644)
        return True
    except (OSError, PathContainmentError, ValueError):
        return False


def read_journal(paths: Paths):
    """(journal|None, state) with state 'absent' | 'valid' | 'unsafe'."""
    try:
        raw = runtime_fs.read_text_regular(paths, journal_path(paths), max_bytes=_INDEX_MAX_BYTES)
    except FileNotFoundError:
        return None, "absent"
    except (OSError, PathContainmentError, ValueError):
        return None, "unsafe"
    try:
        d = json.loads(raw)
    except (ValueError, TypeError):
        return None, "unsafe"
    if (not isinstance(d, dict) or d.get("state") not in JOURNAL_STATES
            or not isinstance(d.get("stack"), str) or not isinstance(d.get("txn"), str)
            or not isinstance(d.get("roots"), list)
            or not isinstance(d.get("backups"), dict)):
        return None, "unsafe"
    # Every path in a journal is used to MOVE files — validate them like the manifest does
    # (runtime-root-relative, no escapes) instead of trusting on-disk state.
    if not all(isinstance(x, str) and validators.safe_rel(x) for x in d["roots"]):
        return None, "unsafe"
    if not all(isinstance(k, str) and validators.safe_rel(k) and isinstance(v, str) and validators.safe_rel(v)
               for k, v in d["backups"].items()):
        return None, "unsafe"
    dirs = d.get("dirs", {})
    if not isinstance(dirs, dict) or not all(
            isinstance(k, str) and validators.safe_rel(k) and isinstance(v, str) and validators.safe_rel(v)
            for k, v in dirs.items()):
        return None, "unsafe"
    clones = d.get("clones", {})                # {component: {commit, path, selector}} (`record_clone`)
    if not isinstance(clones, dict) or not all(
            isinstance(v, dict) and isinstance(v.get("commit"), str) and validators.safe_rel(v.get("path"))
            and v.get("selector", "pinned") in CLONE_SELECTORS for v in clones.values()):
        return None, "unsafe"
    made = d.get("created_dirs", [])
    if not isinstance(made, list) or not all(isinstance(x, str) and validators.safe_rel(x) for x in made):
        return None, "unsafe"
    return d, "valid"


def clear_journal(paths: Paths) -> bool:
    try:
        runtime_fs.unlink(paths, journal_path(paths))
        return True
    except FileNotFoundError:
        return True
    except (OSError, PathContainmentError, ValueError):
        return False


def open_txn(paths: Paths, stack_id: str, txn: str, *, old_receipt=None, auth=None) -> None:
    """Open the transaction BEFORE anything is changed — including the auth setting, which used
    to be blanked before any journal existed (a crash then left MeshCom open-auth with nothing
    to recover from). From here on every mutation is recorded and can be undone."""
    if not write_journal(paths, {"state": "prepared", "stack": stack_id, "txn": txn,
                                 "roots": [], "backups": {}, "created": [], "removed": {},
                                 "dirs": {}, "created_dirs": [],
                                 "old_receipt": old_receipt, "auth": auth or {},
                                 "at": time.time()}):
        raise BinaryInstallError("could not write the binary-install journal")


def _journal_update(paths: Paths, **fields) -> dict:
    j, state = read_journal(paths)
    if state != "valid" or j is None:
        raise BinaryInstallError("the binary-install journal disappeared mid-transaction")
    j.update(fields)
    if not write_journal(paths, j):
        raise BinaryInstallError("could not update the binary-install journal")
    return j


CLONE_SELECTORS = ("pinned", "stable", "dev")   # a journaled checkout's lane; a journal without one: pinned


def record_clone(paths: Paths, comp, commit: str | None, selector: str = "pinned") -> None:
    """Journal a supporting checkout's commit, its source path AND its selector BEFORE the transaction moves it
    ("" = it did not exist), so the rollback moves that very checkout back on its own lane (`restore_clones`,
    whatever the manifest says by then); None forgets it (its adoption failed and changed nothing)."""
    j, _state = read_journal(paths)
    clones = {k: v for k, v in ((j or {}).get("clones") or {}).items() if k != comp.id}
    _journal_update(paths, clones=clones if commit is None else
                    {**clones, comp.id: {"commit": commit, "path": comp.source.path, "selector": selector}})


def move_clones(svc, stack_id: str, moves, locked: bool) -> tuple[list, str]:
    """Adopt each supporting checkout in `moves` [(component, the binary's commit, its commit now or "")] at
    the binary's commit, under the held locks, inside an open binary transaction: (notes, "") or (notes so far, why
    it failed). Each checkout's commit and selector are journaled BEFORE it is moved, so the rollback (in-process or
    the next recovery) moves it back on its lane: a failed install never leaves the old binary with new run scripts."""
    from .install import new_source_active
    inst, notes = svc._installer(), []
    for comp, want, prev in moves:
        record_clone(svc._paths, comp, prev, source_registry.recorded_selector(svc._paths, comp.source.path))
        # The source lock of this path is held by an OUTER boundary (the auto-install run, `locked`) or by
        # THIS install's own guard over `_binary_source_paths`: re-acquiring it would self-contend.
        held = locked or comp.source.path in set(svc._binary_source_paths(stack_id))
        act = inst.adopt_source(comp, source="pinned", locked=held,
                                force=svc._paths.resolve_source(comp.source.path).is_dir(),
                                pinned_expected=(want, "the binary artifact's commit"))   # exact, not the pin (U9)
        if act.status == "failed":
            if not new_source_active(act):         # changed nothing: nothing to move back
                record_clone(svc._paths, comp, None)
            return notes, (f"{comp.id} needs its source checkout (run scripts live there) and it could not "
                           f"be adopted ({act.detail}).")
        notes.append(f"  adopted pinned source for {comp.id} (run scripts)")
    return notes, ""


def repair_clones(svc, stack_id: str, moves, locked: bool, old_receipt) -> tuple[list, str]:
    """The same intact artifact's repair: its supporting checkouts move to the binary's commit and its receipt's
    baseline is re-read for them, in ONE binary transaction journaled before the move (as an install's), so a
    failure or an interrupt moves them back and restores the receipt (here, or in the next binary install)."""
    from .best_effort import best_effort
    try:
        open_txn(svc._paths, stack_id, secrets.token_hex(8), old_receipt=old_receipt)
        notes, why = move_clones(svc, stack_id, moves, locked)
        why = why or rebase_receipt(svc, stack_id, [c.source.path for c, _w, _p in moves])
        if not why and not commit(svc._paths):
            why = "could not commit the binary transaction"
    except Exception as exc:                       # a journal write, a filesystem error, anything: unwound below
        notes, why = [], exc.message if isinstance(exc, BinaryInstallError) else f"unexpected {type(exc).__name__}"
    except BaseException:                          # Ctrl-C: unwind now, then let it propagate
        best_effort(lambda: svc.binary_recover(sources_locked=True),
                    what=f"checkout repair of '{stack_id}': the unwind after the interrupt failed — the next "
                         "binary install recovers it")
        raise
    if not why:
        return notes, ""
    ok, rwhy = svc.binary_recover(sources_locked=True)
    return [], why if ok else f"{why}; the previous state could not be fully restored: {rwhy}"


def inspect_clones(svc, stack_id: str, spec, commits: dict, src_cmd: str):
    """(moves, refusal | None): the supporting checkouts that must move to the binary's `commits` (the entry's to
    install it, the installed receipt's to keep it) [(component, its binary commit, its commit now or "")], or the
    refusal of an unproven or dirty one. Reads only: the plan and the apply (under its locks) ask the same
    question."""
    # HYBRID stacks: some covered components still need their PINNED clone, because the
    # artifact only overlays build OUTPUT while the run scripts live in the repo (meshcom's
    # run.sh / gps-relay.py). Adopt them first — without this the stack installs "fine" and
    # then cannot start on a box that never had the checkout. A clean checkout of ours at
    # another commit is moved to the binary's commit by the same adoption (U9: the checkout
    # follows the binary); a dirty, foreign or unproven tree is refused.
    from .service_base import ActionResult
    _moves = []                                 # (component, the binary's commit, its commit now or "")
    if spec.clone_required:
        st = svc.stack(stack_id)
        by_id = {c.id: c for c in (st.components if st else ())}
        inst = svc._installer()
        for cid in spec.clone_required:
            comp = by_id.get(cid)
            if comp is None or comp.source is None:
                continue
            dest = svc._paths.resolve_source(comp.source.path)
            want = commits[cid]                     # U9: the commit the binary was built from
            if dest.is_dir():
                # PRESENT is not PROVEN: the artifact's binaries run scripts FROM this
                # checkout, so a dev/stale/foreign tree would be executed by it. Require the
                # binary's commit via the ownership verifier.
                rec, why = source_registry.verify_identity(
                    svc._paths, svc._system, svc.config(), comp, dest,
                    components=(cid,))
                if rec is None:
                    return [], ActionResult(
                        False,
                        f"Binary install of '{stack_id}' blocked: the existing "
                        f"{comp.source.path} checkout is not provably ours ({why}).",
                        next_commands=[f"lhpc install {stack_id} --source pinned --yes"],
                        data={"binary_failed": True})
                stale = (rec.resolved_commit or "") != want
                # AT the pin is not UNMODIFIED: run.sh / gps-relay.py run FROM this tree,
                # so a locally edited copy would run operator code under a "pinned" install.
                _dirty = inst.dirty_report(dest, comp.source.path)
                if _dirty:
                    _ch = list(_dirty.tracked) + list(_dirty.untracked)
                    return [], ActionResult(
                        False,
                        f"Binary install of '{stack_id}' blocked: {comp.source.path} has "
                        "local changes — the artifact runs scripts from that checkout"
                        + (f" (it is at {(rec.resolved_commit or '?')[:9]}, the binary was built from {want[:9]})."
                           if stale else "."),
                        details=[f"  changed: {c}" for c in _ch[:5]],
                        next_commands=[src_cmd], data={"binary_failed": True})
                if not stale:   # clean and at the binary's commit: reuse it
                    continue
            _moves.append((comp, want, (rec.resolved_commit or "") if dest.is_dir() else ""))
    return _moves, None


def journaled_clones(svc, stack_id: str, clones: dict) -> tuple[list, str]:
    """(the (component, journaled commit, selector) triples the recovery moves back, refusal), by reading alone: the
    recovery and the plan of an install with that journal open give the same refusal. A checkout to move back the
    manifest no longer names at its journaled path is refused by name; one created by the install ("" commit) is not."""
    st = svc.stack(stack_id)
    by_id = {c.id: c for c in (st.components if st else ())}
    comps, lost = [], []
    for cid, rec in clones.items():              # {commit, path}: `read_journal` refuses any other shape
        prev, rel = rec["commit"], rec["path"]
        c = by_id.get(cid)
        if c is not None and c.source is not None and c.source.path == rel:
            comps.append((c, prev, rec.get("selector", "pinned")))
        elif prev:                                   # a checkout to move back that cannot be found as journaled
            lost.append(f"{cid} at {rel} (was at {prev[:9]})")
    if lost:
        return [], (f"an interrupted binary install of '{stack_id}' moved checkouts the manifest no longer names "
                    f"at that path: {'; '.join(lost)} — resolve state/binary/install.journal.json by hand")
    return comps, ""


def restore_clones(svc, stack_id: str, clones: dict) -> tuple[bool, str, dict]:
    """Move every checkout a rolled-back binary transaction moved back to its journaled commit, at its journaled
    path, on its journaled selector (a stable checkout stays stable). One that did not exist before stays as
    adopted: nothing older to return to. One the manifest no longer
    names at that path is refused by name with the journal kept: never skipped, never moved at another path. Under THAT stack's source locks, taken here (sorted;
    re-entrant when the install of that stack holds them): another stack's install never moves them under its own
    locks, and a busy lock refuses by name with the journal kept. (ok, why, the moved paths' ownership baseline read
    under those locks for the restored receipt, None when a record is damaged)."""
    from . import reslock
    from .service_base import SourceTxnBlocked
    comps, why = journaled_clones(svc, stack_id, clones)
    if why:                                    # never skipped, never redirected to another path: the journal stays
        return False, why, {}
    try:
        with svc._source_operation_guard(svc._binary_source_paths(stack_id), op="binary-recover"):
            for comp, prev, sel in comps:
                if not prev:
                    continue
                act = svc._installer().adopt_source(comp, source=sel, locked=True, force=True,
                                                     pinned_expected=(prev, "the checkout before the failed install"))
                if act.status == "failed":
                    return False, (f"the {comp.source.path} checkout could not be moved back to {prev[:9]} "
                                   f"({act.detail})"), {}
            now, why = registry_baseline(svc._paths, [c.source.path for c, _p, _s in comps])
            return True, "", None if why else now     # a damaged record: judged by the receipt that needs it
    except (reslock.ResourceBusy, SourceTxnBlocked) as busy:
        return False, (f"a binary install of '{stack_id}' was interrupted after moving its supporting checkout, "
                       f"which is busy now ({busy}): lhpc install {stack_id} --source binary --yes moves it back"), {}


def registry_baseline(paths: Paths, rels) -> tuple[dict, str]:
    """({source_rel: its ownership record's txn id now, "" = no record}, error). Every path reads it AFTER the
    binary's own checkout moves (install, same-artifact repair, rollback restore), so the receipt holds those
    moves and only a later source adoption reads as superseded. An UNSAFE record is the error: supersession
    could not be judged later."""
    baseline = {}
    for rel in rels:
        state, rec, why = source_registry.record_state(paths, rel)
        if state == "unsafe":
            return {}, why
        baseline[rel] = rec.txn_id if (state == "valid" and rec) else ""
    return baseline, ""


def rebase_receipt(svc, stack_id: str, moved_rels, now: dict | None = None) -> str:
    """After the binary's own move of these checkouts (their source paths) outside an install's receipt write (the
    same-artifact repair, the rollback restore): the installed receipt's baseline for their paths is read again
    (or `now`, read under the locks of that move). "" when done, else why not. Both callers rebase a receipt that
    must exist (the repaired artifact's, the restored previous one): one that cannot be read is the failure, never
    "nothing to rebase", so the move is not committed with the receipt naming the old ownership."""
    from . import binary_receipt as brx
    _state, rec, _why = brx.receipt_state(svc._paths, stack_id)
    if rec is None:
        return f"the binary receipt could not be read after its checkout moved ({_why or _state})"
    rels = [r for r in moved_rels if r in rec.registry_baseline]
    now, why = ({r: now[r] for r in rels if r in now}, "") if now is not None else registry_baseline(svc._paths, rels)
    if why or not now:
        return why
    if not brx.write_receipt(svc._paths, replace(rec, registry_baseline={**rec.registry_baseline, **now})):
        return "the binary receipt could not be rewritten after its checkout moved"
    return ""


def backup_path(txn: str, rel: str) -> str:
    return f"state/binary/.backup-{txn}/{rel.replace('/', '__')}"


def displace(paths: Paths, txn: str, rels) -> dict:
    """Move existing files aside INTO the transaction (journaled BEFORE the move). Used for the
    previous meshtastic venv and for files only the OLD artifact owned — without this they were
    unlinked with no way back."""
    j, state = read_journal(paths)
    if state != "valid" or j is None:
        raise BinaryInstallError("the binary-install journal disappeared mid-transaction")
    # Any NON-DIRECTORY leaf, symlinks included: a virtualenv's `bin/python3` is a symlink, and
    # leaving those behind made `python3 -m venv` believe the environment still existed — it then
    # skipped ensurepip and the next step failed with "pip install failed". `os.replace` moves the symlink itself; a dangling one is moved too.
    planned = {rel: backup_path(txn, rel) for rel in rels
               if os.path.lexists(paths.under(*rel.split("/")))
               and not os.path.isdir(paths.under(*rel.split("/")))}
    if not planned:
        return {}
    _journal_update(paths, removed={**j.get("removed", {}), **planned})
    for rel, bak_rel in sorted(planned.items()):
        bak = paths.under(*bak_rel.split("/"))
        os.makedirs(os.path.dirname(bak), exist_ok=True)
        os.replace(paths.under(*rel.split("/")), bak)
    return planned


def displace_dir(paths: Paths, txn: str, rel_dir: str) -> bool:
    """Move a whole DIRECTORY aside into the transaction (journaled before the move).

    Used for a provisioned virtualenv: it is half symlinks pointing outside the runtime root,
    so it can neither be owned file-by-file nor emptied leaf-by-leaf through the runtime path
    guard. One rename moves it intact — no traversal, no symlink ever followed — and an unwind
    renames it straight back, which is the only way a failed provisioning can hand the operator
    their WORKING venv again (displacing only the regular files left
    `bin/python3` behind, `python3 -m venv` then skipped ensurepip, and pip was missing)."""
    live = paths.under(*rel_dir.split("/"))
    if not os.path.isdir(live) or os.path.islink(live):
        return False
    j, state = read_journal(paths)
    if state != "valid" or j is None:
        raise BinaryInstallError("the binary-install journal disappeared mid-transaction")
    bak_rel = backup_path(txn, rel_dir.rstrip("/") + ".dir")
    _journal_update(paths, dirs={**j.get("dirs", {}), rel_dir: bak_rel})
    bak = paths.under(*bak_rel.split("/"))
    os.makedirs(os.path.dirname(bak), exist_ok=True)
    os.replace(live, bak)
    return True


def note_created_dir(paths: Paths, rel_dir: str) -> None:
    """Record a directory this transaction CREATES from nothing (a first-time venv), BEFORE the
    first command runs. `displace_dir` covers the replace case; without this, a hard crash
    mid-provisioning left a half-built directory that no journal, receipt or recovery knew
    about."""
    j, state = read_journal(paths)
    if state != "valid" or j is None:
        raise BinaryInstallError("the binary-install journal disappeared mid-transaction")
    _journal_update(paths,
                    created_dirs=sorted(set(j.get("created_dirs", [])) | {rel_dir}))
def publish(paths: Paths, stack_id: str, stage_dir, files, txn: str) -> None:
    """Promote the staged artifact FILE BY FILE inside the OPEN transaction.

    A MERGE, never a directory replacement: a publish root may live inside a git checkout, and
    replacing that directory destroys tracked files. Displaced files are journaled with their
    backups; files this run CREATES are journaled too (no backup — recovery deletes them)."""
    if not files:
        raise BinaryInstallError("artifact populated none of the declared publish roots")
    j, _st = read_journal(paths)
    backups, created = {}, list((j or {}).get("created", []))
    for rel in files:
        if os.path.isfile(paths.under(*rel.split("/"))):
            backups[rel] = backup_path(txn, rel)
        else:
            created.append(rel)
    _journal_update(paths, state="publishing", roots=list(files),
                    backups=backups, created=sorted(set(created)))
    for rel, bak_rel in sorted(backups.items()):
        bak = paths.under(*bak_rel.split("/"))
        os.makedirs(os.path.dirname(bak), exist_ok=True)
        os.replace(paths.under(*rel.split("/")), bak)
    for rel in files:
        live = paths.under(*rel.split("/"))
        os.makedirs(os.path.dirname(live), exist_ok=True)
        os.replace(os.path.join(stage_dir, rel), live)


def commit(paths: Paths) -> bool:
    """THE commit point — only after probes passed and the new receipt is durable. `committed`
    must be DURABLE before any backup is dropped: until it is, recovery must still be able to
    unwind (deleted backups + a half-written journal is unrecoverable)."""
    j, state = read_journal(paths)
    if state != "valid" or j is None:
        return state == "absent"
    if not write_journal(paths, {**j, "state": "committed"}):
        return False                       # keep the backups — the caller unwinds
    return drop_txn(paths, j)


def rollback_files(paths: Paths, j: dict) -> tuple[bool, str]:
    """FILE half of recovery (the service layer owns receipt + auth).

    ORDER IS THE CONTRACT: remove what this transaction created, then restore DIRECTORIES, then
    restore FILES. A displaced file can live INSIDE a displaced directory — the artifact's own
    binary sits in the source checkout a channel switch sets aside — so restoring files first
    would put them back only for the directory restore to wipe them.
    """
    for rel in sorted(j.get("created", []), key=len, reverse=True):
        try:
            live = paths.under(*rel.split("/"))
            if os.path.isfile(live):
                os.unlink(live)
        except (OSError, PathContainmentError, ValueError) as exc:
            return False, f"could not remove {rel!r} while unwinding an install ({exc})"
    for rel_dir in sorted(j.get("created_dirs", []), key=len, reverse=True):
        try:
            live = paths.under(*rel_dir.split("/"))
            if os.path.isdir(live) and not os.path.islink(live):
                shutil.rmtree(live)          # created by THIS run — nothing of the operator's
        except (OSError, PathContainmentError, ValueError) as exc:
            return False, (f"could not remove the {rel_dir!r} directory this install created "
                           f"({exc})")
    for rel_dir, bak_rel in sorted(j.get("dirs", {}).items()):
        try:
            live = paths.under(*rel_dir.split("/"))
            bak = paths.under(*bak_rel.split("/"))
            if not os.path.isdir(bak):
                continue
            if os.path.isdir(live) and not os.path.islink(live):
                # whatever this run built there is ours and unfinished — the operator's working
                # directory is the one in the backup
                shutil.rmtree(live, ignore_errors=True)
            os.makedirs(os.path.dirname(live), exist_ok=True)
            os.replace(bak, live)
        except (OSError, PathContainmentError, ValueError) as exc:
            return False, (f"could not restore the {rel_dir!r} directory after an interrupted "
                           f"install ({exc})")
    for rel, bak_rel in sorted({**j.get("backups", {}), **j.get("removed", {})}.items()):
        try:
            live = paths.under(*rel.split("/"))
            bak = paths.under(*bak_rel.split("/"))
            if os.path.exists(bak):
                if os.path.isfile(live):
                    os.unlink(live)
                os.makedirs(os.path.dirname(live), exist_ok=True)
                os.replace(bak, live)
        except (OSError, PathContainmentError, ValueError) as exc:
            return False, f"could not restore {rel!r} after an interrupted install ({exc})"
    return True, ""


def drop_txn(paths: Paths, j: dict) -> bool:
    """Delete the transaction's backups and clear its journal."""
    shutil.rmtree(paths.under(*f"state/binary/.backup-{j.get('txn', '')}".split("/")),
                  ignore_errors=True)
    return clear_journal(paths)


def run_probe(paths: Paths, argv) -> str:
    """Run one post-install probe from the FINAL path. Returns the first output line; raises
    with an honest classification when the failure is a missing shared library."""
    binary = paths.under(*argv[0].split("/"))
    if not os.path.isfile(binary) or not os.access(binary, os.X_OK):
        raise BinaryInstallError(f"installed binary {argv[0]} is missing or not executable")
    cmd = [str(binary), *argv[1:]]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=_PROBE_TIMEOUT_S,
                             check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise BinaryInstallError(f"could not run {argv[0]} ({exc})") from None
    out = (res.stdout or "").strip() or (res.stderr or "").strip()
    if res.returncode != 0:
        blob = f"{res.stdout}\n{res.stderr}"
        if "error while loading shared libraries" in blob or "cannot open shared object" in blob:
            missing = blob.split("error while loading shared libraries:", 1)[-1].strip()
            raise BinaryInstallError(
                f"the downloaded binary cannot run on this system — missing library: "
                f"{missing.splitlines()[0] if missing else 'unknown'}")
        raise BinaryInstallError(
            f"the downloaded binary failed its check ({argv[0]} exited {res.returncode})")
    return (out.strip().splitlines() or [""])[0]


# --- receipt ----------------------------------------------------------------------------------

def build_receipt(paths: Paths, stack_id: str, entry: IndexEntry, files, proof_paths,
                  registry_baseline: dict, probe: str, owned_dirs=()):
    """Build the receipt for a completed transaction. Every listed file gets a hash (the
    receipt validator requires the two sets to match exactly); `published_at` is recorded for `is_newer`."""
    from . import binary_receipt as brx
    hashes = {rel: brx.sha256_file(paths, rel) for rel in files}
    return brx.BinaryReceipt(
        stack=stack_id, artifact_sha256=entry.sha256, artifact_size=entry.size,
        filename=entry.filename, url=entry.url, components=dict(entry.components),
        provenance={**entry.provenance, "published_at": entry.published_at}, files=tuple(files), file_hashes=hashes,
        proof_paths=tuple(proof_paths), registry_baseline=dict(registry_baseline),
        probe=probe, owned_dirs=tuple(owned_dirs))
