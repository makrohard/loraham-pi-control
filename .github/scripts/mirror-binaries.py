#!/usr/bin/env python3
"""The lhpc-binaries artifacts the testlab lanes install, served from a local mirror (L1, DEC-W339).

    mirror-binaries.py list <index-v3.json> <target> <stack>...    release and file name of every entry of those
                                                                   stacks for <target>, one per line; exit 1 if a
                                                                   stack has none or a url names another release
    mirror-binaries.py public <index-v3.json> <run id>             exit 0 if an entry of that build-binary run is listed
    mirror-binaries.py add <index-v3.json> <run id> <waiting.json> put that run's waiting entry into the index as its
                                                                   newest; exit 1 if the file holds anything else
    mirror-binaries.py verify <dir> <target> <stack>...            <dir>/index-v3.json and every listed file are
                                                                   there with the index's sha256 and size; exit 1
                                                                   if not

The workflow downloads index-v3.json and the listed files before the lanes with `gh release download` (the API
asset URL with the job's token, wrapped in the transfer backoff: GitHub's browser download URLs answered 504 on
2026-11-08), proves the mirror complete in a container with no network, and mounts it read-only for the lanes
with LHPC_BINARY_MIRROR set; the product then reads the mirror and fails closed on a file it lacks
(lhpc/core/binary_install.py `_mirror_file`). Every candidate of the target is listed, not only the one the product
picks: the choice stays the product's, inside the lane, from its own inputs. Stdlib only: it runs on the CI host.
"""
from __future__ import annotations

import hashlib
import json
import sys
import time
from pathlib import Path


def entries(index_path, target: str, stacks) -> list[dict]:
    idx = _index(index_path)
    out = []
    for s in stacks:                     # each stack needs its own entry: one cannot cover for another's absence
        mine = [e for e in idx["stacks"].get(s, []) if e.get("target") == target]
        if not mine:
            raise SystemExit(f"{index_path}: no entry of {s} for {target}: nothing to mirror")
        out += mine
    return out


def release(entry: dict) -> str:
    """The release the entry's `url` names: one of the two that hold packages (lhpc/core/binary_install.py
    `_RELEASES`), with the entry's own file name behind it."""
    for rel in ("binaries", "binaries-2"):
        if entry["url"] == f"https://github.com/makrohard/lhpc-binaries/releases/download/{rel}/{entry['filename']}":
            return rel
    raise SystemExit(f"{entry['filename']}: not at its name in the release binaries or binaries-2: {entry['url']}")


def _index(path) -> dict:
    idx = json.loads(Path(path).read_text(encoding="utf-8"))
    if idx.get("schema") != 3 or not isinstance(idx.get("stacks"), dict):
        raise SystemExit(f"{path}: not an index-v3 (schema 3 with a stacks table)")
    return idx


def _of_run(idx: dict, run: str) -> list[tuple[str, dict]]:
    """The (stack, entry) pairs that build-binary run published (`build_run` is <run id>.<attempt>)."""
    return [(s, e) for s, es in idx["stacks"].items() for e in es
            if str(e.get("build_run", "")).partition(".")[0] == run]


def add(index_path, run: str, waiting_path) -> None:
    """The product installs the entry with the latest `published_at`, and the first of equal ones. So the added one goes
    first and gets the present time, or the latest one of its stack when that is later (a clock that ran ahead): no
    public build must be tested in its place."""
    idx, waiting = _index(index_path), _index(waiting_path)
    found = _of_run(waiting, run)
    if len(found) != 1 or sum(map(len, waiting["stacks"].values())) != 1:
        raise SystemExit(f"{waiting_path}: not exactly one entry, of build-binary run {run}")
    stack, entry = found[0]
    public = idx["stacks"].get(stack, [])
    entry["published_at"] = max([time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                 *(e.get("published_at") or "" for e in public)])
    idx["stacks"][stack] = [entry, *public]
    Path(index_path).write_text(json.dumps(idx), encoding="utf-8")
    print(f"waiting build of run {run} added: {entry['filename']}")


def _sha256(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as fh:
        while chunk := fh.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def verify(d: Path, target: str, stacks) -> list[str]:
    bad = []
    for e in entries(d / "index-v3.json", target, stacks):
        p = d / e["filename"]
        if not p.is_file():
            bad.append(f"{e['filename']}: missing")
        elif p.stat().st_size != e["size"] or _sha256(p) != e["sha256"]:
            bad.append(f"{e['filename']}: size or sha256 differs from the index")
    return bad


def main(argv) -> int:
    if len(argv) >= 4 and argv[0] == "list":
        print("\n".join(f"{release(e)} {e['filename']}" for e in entries(argv[1], argv[2], argv[3:])))
        return 0
    if len(argv) == 3 and argv[0] == "public":
        return 0 if _of_run(_index(argv[1]), argv[2]) else 1
    if len(argv) == 4 and argv[0] == "add":
        add(*argv[1:])
        return 0
    if len(argv) >= 4 and argv[0] == "verify":
        bad = verify(Path(argv[1]), argv[2], argv[3:])
        print("\n".join(bad) or "binary mirror complete")
        return 1 if bad else 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
