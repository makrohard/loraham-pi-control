"""Locate packaged data assets under ``lhpc/data/`` (manifest, defaults, profile catalogue, config templates).

They load through ``importlib.resources``, never ``Path(__file__).parents[...]``: an installed wheel has no
repository root.
"""

from __future__ import annotations

import hashlib
from importlib import resources
from pathlib import Path

_PACKAGE = "lhpc"
_DATA = "data"


def asset_path(name: str) -> Path:
    """Filesystem path to ``lhpc/data/<name>`` (works for the normal unzipped
    install and the source tree). For zipped installs use ``asset_text``."""
    return Path(str(resources.files(_PACKAGE) / _DATA / name))


def asset_text(name: str) -> str:
    """Text of a packaged data file (zip-safe)."""
    return (resources.files(_PACKAGE) / _DATA / name).read_text(encoding="utf-8")


# Not the asset: what the interpreter and pip leave inside a directory they consume. pip (since 21.3) builds a
# local directory in place, leaving `build/` and `*.egg-info/` in the package data, so a digest taken before the
# install would never match the one after it.
_DIGEST_SKIP_DIRS = frozenset({"__pycache__", "build", "dist"})
_DIGEST_SKIP_DIR_SUFFIXES = (".egg-info", ".dist-info")
_DIGEST_SKIP_SUFFIXES = (".pyc", ".pyo")

# digest cache: resolved asset path -> (stat fingerprint, sha256). `is_built` runs on rendered pages and every
# start, so a large web dist is digested again only when a stat walk says it may have changed. An in-place edit
# that keeps every size and mtime goes unnoticed until restart; package data is never edited that way.
_digest_cache: dict = {}


def _digest_members(root: Path):
    """The regular files a directory asset consists of, in sorted relative-path order."""
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root)
        if (any(part in _DIGEST_SKIP_DIRS or part.endswith(_DIGEST_SKIP_DIR_SUFFIXES)
                for part in rel.parts) or p.suffix in _DIGEST_SKIP_SUFFIXES):
            continue
        if p.is_symlink() or not p.is_file():
            continue
        yield rel, p


def _fingerprint(root: Path) -> tuple:
    """Stats only, no reads: (size, mtime) of a file; (count, total size, newest mtime) of a tree."""
    if root.is_file():
        st = root.stat()
        return (st.st_size, st.st_mtime_ns)
    n = total = newest = 0
    for _rel, p in _digest_members(root):
        st = p.stat()
        n += 1
        total += st.st_size
        newest = max(newest, st.st_mtime_ns)
    return (n, total, newest)


def clear_digest_cache() -> None:
    _digest_cache.clear()


def asset_digest(name: str) -> str:
    """sha256 of a packaged asset's content: what a build step that consumes it gets.

    A file digests as its bytes; a directory as each regular file under it in sorted relative-path order, as
    `<relative path> NUL <bytes> NUL`, so a rename, an added file and a changed byte all change it. Bytecode
    caches and symlinks are skipped: they are not what ships. Raises FileNotFoundError for a missing asset; the
    caller decides whether that is "not built" or a failed build."""
    root = asset_path(name)
    if root.is_symlink() or not (root.is_file() or root.is_dir()):
        raise FileNotFoundError(f"packaged asset not found: {name!r}")
    key = str(root)
    fp = _fingerprint(root)
    hit = _digest_cache.get(key)
    if hit is not None and hit[0] == fp:
        return hit[1]
    h = hashlib.sha256()
    if root.is_file():
        h.update(root.read_bytes())
    else:
        for rel, p in _digest_members(root):
            h.update(rel.as_posix().encode("utf-8"))
            h.update(b"\0")
            h.update(p.read_bytes())
            h.update(b"\0")
    digest = h.hexdigest()
    _digest_cache[key] = (fp, digest)
    return digest
