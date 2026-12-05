#!/usr/bin/env python3
"""Wait, bounded, until the binary index has an entry for <target> for every binary stack.

install-pc runs docs/install-pc.md on a fresh PC; its stack install takes the newest binary for the box's
target (binary_install.newest_entry). On a release push the binaries publish is a later train step, so this
step waits for it rather than failing the page run. It checks exactly what the install takes: the same
newest_entry over the same index. Ready -> exit 0. Not published yet (BinaryNoneCompatible) -> look again
every `interval` s, up to `bound` s, then exit 1. Any other refusal (a malformed index, a refused fetch) ->
exit 1 at once.

Usage: binaries_ready.py <target>    e.g. amd64-trixie, amd64-resolute
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from lhpc.core import binary_install as bi
from lhpc.core import manifest
from lhpc.core.service_binary_channel import _TARGETS


def binary_stacks() -> list:
    """The manifest stacks that declare a binary; every target builds each of them."""
    return [stack for stack in manifest.load_manifest() if getattr(stack, "binary", None) is not None]


def not_ready(target: str, fetch) -> list:
    """The binary stacks the index has no installable entry for <target> yet."""
    left = []
    for stack in binary_stacks():
        try:
            bi.newest_entry(bi.index_entries(fetch(stack.binary.index_url), stack.id), target, stack.binary.covers)
        except bi.BinaryNoneCompatible:
            left.append(stack.id)
    return left


def main(argv, fetch=bi.fetch_index, sleep=time.sleep, clock=time.monotonic, interval=300, bound=7200) -> int:
    if len(argv) != 1 or argv[0] not in _TARGETS:
        print(f"usage: binaries_ready.py <target>  (one of: {', '.join(_TARGETS)})", file=sys.stderr)
        return 2
    target, end = argv[0], clock() + bound
    while True:
        try:
            left = not_ready(target, fetch)
        except bi.BinaryInstallError as exc:
            print(f"binary index: {exc}", file=sys.stderr)
            return 1
        if not left:
            print(f"binary index: {target} has an entry for {', '.join(s.id for s in binary_stacks())}")
            return 0
        if clock() >= end:
            print(f"binary index: no {target} entry for {', '.join(left)} after {bound // 60} min "
                  "(the binaries publish is a train step)", file=sys.stderr)
            return 1
        print(f"binary index: no {target} entry for {', '.join(left)} yet; again in {interval} s", flush=True)
        sleep(interval)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
