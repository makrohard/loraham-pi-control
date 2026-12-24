#!/usr/bin/env python3
"""The doc-run's verdict on a red block: a failed transfer (EXTERNAL-UNAVAILABLE) or a failure.

    classify.py steplog <block log>                 the log path of the build step LHPC typed as
                                                    failed (its last `[failed] build` line), or nothing
    classify.py <what> <block log> [<step log>]     prints `EXTERNAL-UNAVAILABLE what=<what>` and the
                                                    decisive line, exit 0; exit 1 when it is no transfer

The rule is the lab's (testlab/lhpc_testlab/transfer_line.py) and the typed-failure pattern is
lhpc's (lhpc/core/build_regression.py), both loaded by path: stdlib only, no install needed.
What only a doc-run meets is added here: a block's output mixes LHPC's own summary lines (`OK`/`ERR`,
bootstrap-deps.sh's dry-run verdict) with the tools' lines, so those summaries are dropped (they are
never the decisive line), and apt runs in a block, so apt's lines are judged too. A decisive line naming a local address is never
a transfer. One summary is judged itself: an auto-install refused only because GitHub's releases API did not answer.
"""
from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


tl = _load("transfer_line", REPO / "testlab" / "lhpc_testlab" / "transfer_line.py")
br = _load("build_regression", REPO / "lhpc" / "core" / "build_regression.py")

_LHPC_STATUS = re.compile(r"^(?:OK|ERR) {2,}\S")             # lhpc/adapters/cli/main.py `_render`
_APT_SUMMARY = re.compile(r"^E: (?:Some (?:index )?files failed to download|Unable to fetch some archives)"
                          r"|^ERROR: dry-run: apt could not resolve")           # bootstrap-deps.sh's own summary
_APT_FETCH = re.compile(r"^([EW]): Failed to fetch \S+\s{2,}(.*)$")
_APT_NO_PACKAGE = re.compile(r"^E: (?:Unable to locate package \S+|Package '\S+' has no installation"
                             r" candidate)")
_APT_DECISIVE = re.compile(r"^E: ")
# apt's why after the URL, when it is the network or the server: a name that does not resolve, no
# connection, or an HTTP 5xx. A 404 (a package or a suite that is gone) is not a transfer.
_APT_NETWORK = re.compile(r"Could not resolve|Temporary failure resolving|Could not connect to|Unable to connect to"
                          r"|Connection timed out|Connection failed|^5\d\d\b")
_LOCAL = re.compile(r"(?<![\w.:\[-])(?:127\.0\.0\.1|localhost|\[::1\]|::1)(?=$|[^\w.:-]|:\d)")

# `lhpc auto-install` refuses before it installs anything when a source has no version to go to
# (lhpc/core/service_auto_install.py); the reason per source follows, one line each (lhpc/core/stable_lane.py `resolve`).
_REFUSED = re.compile(r"^ERR {2,}Refusing the auto-install run: incompatible source resolutions")
_NO_ANSWER = re.compile(r"releases could not be checked \S+ try again later"
                        r" \(GitHub API: (?:no answer|HTTP (?:403|429|5\d\d))\)$")


def step_log(block_log: str) -> str:
    found = list(br.TYPED_BUILD_FAILURE.finditer(block_log))
    return found[-1].group(2) if found else ""


def _apt_network(line: str) -> bool:
    m = _APT_FETCH.match(line)
    return bool(m and _APT_NETWORK.search(m.group(2)))


def _releases_unanswered(block_log: str) -> str:
    """The first source's line when the block's last ERR line is that refusal and every line after it gives GitHub's
    missing answer as the reason, else ""."""
    lines = [ln for ln in block_log.splitlines() if ln.strip()]
    at = max((i for i, ln in enumerate(lines) if ln.startswith("ERR ")), default=None)
    if at is None or not _REFUSED.match(lines[at]):
        return ""
    reasons = [ln.strip() for ln in lines[at + 1:]]
    return reasons[0] if reasons and all(_NO_ANSWER.search(r) for r in reasons) else ""


def external(what: str, block_log: str, step: str = "") -> str:
    """The EXTERNAL-UNAVAILABLE lines when the block failed on a transfer, else ""."""
    if why := _releases_unanswered(block_log):
        return f"EXTERNAL-UNAVAILABLE what={what}\n{why[:300]}\n"
    lines = [ln for ln in (step or block_log).splitlines()
             if not (_LHPC_STATUS.match(ln) or br.TYPED_BUILD_FAILURE.search(ln)
                     or _APT_SUMMARY.match(ln))]
    at = next((i for i in range(len(lines) - 1, -1, -1)
               if _APT_DECISIVE.match(lines[i]) or tl._DECISIVE.search(lines[i])), None)
    if at is None:
        return ""
    line = lines[at].strip()
    if _APT_DECISIVE.match(line):
        # "no package" is an outage when an index fetch failed on the network or the server, never on a local
        # address (a local mirror or proxy). Known limit: one index that failed + a package in none of the others
        # reads the same; apt's output cannot tell the two apart.
        transfer = _apt_network(line) or bool(
            _APT_NO_PACKAGE.match(line)
            and any(ln.startswith("W: ") and _apt_network(ln) and not _LOCAL.search(ln) for ln in lines))
        ext = f"EXTERNAL-UNAVAILABLE what={what}\n{' '.join(line.split())[:300]}\n" if transfer else ""
    else:
        ext = tl.external_unavailable(what, "\n".join(lines))
    if ext and _LOCAL.search(ext.splitlines()[1]):
        return ""
    return ext


def main(argv: list[str]) -> int:
    if len(argv) == 2 and argv[0] == "steplog":
        print(step_log(Path(argv[1]).read_text(errors="replace")))
        return 0
    if len(argv) not in (2, 3):
        print(__doc__, file=sys.stderr)
        return 2
    step = Path(argv[2]).read_text(errors="replace") if len(argv) == 3 else ""
    ext = external(argv[0], Path(argv[1]).read_text(errors="replace"), step[-20000:])
    sys.stdout.write(ext)
    return 0 if ext else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
