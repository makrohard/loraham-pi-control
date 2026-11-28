"""The classifier of a failed transfer: is a step's decisive line a network or server failure?

Stdlib only (`re`): it imports nothing of the lab or of lhpc, so any script can load it by path.
"""
from __future__ import annotations

import re

# The contract with the release bot (agreed 2026-10-16): the FIRST line of the assertion message
# is exactly `EXTERNAL-UNAVAILABLE what=<token>`, <token> = [a-z0-9][a-z0-9_.:-]*, and the tool's
# own error line follows. The bot SEARCHES for it in the JUnit failure; it never coexists with a
# `STACK-REGRESSION` line.

# The DECISIVE line of a failed step: the last error line its own output ends with.
_DECISIVE = re.compile(r"^\s*(?:\[failed\]|ERR\b|ERROR:|error:|fatal:|curl: \(\d+\)"
                       r"|PackageException:)|download failed")
# A decisive line that says WHY a transfer failed, and the why is the network or the server: a
# name that does not resolve, a connection refused, reset or timed out, an HTTP 5xx (PlatformIO's
# own line form only: `PackageException: Got the unrecognized status code '504' …`). An HTTP 4xx
# (a binary not yet published, a repository that is gone) is NOT a transfer: it is never retried.
_TRANSPORT = re.compile(
    r"Could not resolve host|Failed to connect|Connection (?:refused|reset|timed out)|timed out"
    r"|Temporary failure in name resolution|Name or service not known|Network is unreachable"
    r"|ConnectionError|ReadTimeoutError|ConnectTimeoutError|urlopen error \[Errno"
    r"|(?:returned error|HTTP [Ee]rror):? 5\d\d"
    r"|PackageException: Got the unrecognized status code '5\d\d'"
    r"|curl: \((?:5|6|7|28|35|52|56)\)")
_CURL = re.compile(r"curl: \(\d+\)")
# pip's outage shape: its retries ran out on a connection error, and only then it reports that
# no version satisfies the requirement (pip 25 and 26 end on the second of these two lines) and
# lists no version it saw. A version that does not exist has no exhausted retry, or a version list:
# an index that answered (another one may still have timed out).
_PIP_EXHAUSTED = re.compile(r"Retry\(total=0\b.*(?:NewConnectionError|ConnectTimeoutError"
                            r"|ReadTimeoutError|NameResolutionError|name resolution)")
_PIP_FIND = re.compile(r"Could not find a version that satisfies the requirement")
_PIP_NOT_FOUND = re.compile(_PIP_FIND.pattern + r"|No matching distribution found for")
_PIP_VERSIONS = re.compile(r"\(from versions: (?!none\))")
_PIP_REQUIREMENT = re.compile(r"(?:the requirement|distribution found for) ([A-Za-z0-9][A-Za-z0-9._-]*)")
_PIP_RETRY_PROJECT = re.compile(r"/([^/\s]+)/'?\s*$")         # the index page a retry was for: .../simple/<project>/


def external_unavailable(what: str, text: str) -> str:
    """`EXTERNAL-UNAVAILABLE what=<what>` + the decisive line + a newline when the step's
    DECISIVE line — its last error line — is a failed transfer, else "". A transfer error the
    step recovered from earlier does not count: only the line the step ended with decides."""
    lines = text.splitlines()
    at = next((i for i in range(len(lines) - 1, -1, -1) if _DECISIVE.search(lines[i])), None)
    if at is None:
        return ""
    line = lines[at].strip()
    if "download failed" in line and not _TRANSPORT.search(line):
        # graywolf-fetch.sh's own last word names no reason: curl's line before it does.
        cause = next((x.strip() for x in reversed(lines[:at]) if _CURL.search(x)), "")
        if _TRANSPORT.search(cause):
            line = f"{line} ({cause})"
    if not (_TRANSPORT.search(line) or _pip_outage(lines, at)):
        return ""
    return f"EXTERNAL-UNAVAILABLE what={what}\n{' '.join(line.split())[:300]}\n"


def _pip_project(text: str) -> str:
    """A project name as an index names it (PEP 503: case-folded, runs of -_. as one -)."""
    return re.sub(r"[-_.]+", "-", text).lower()


def _pip_outage(lines: list, at: int) -> bool:
    """The decisive line `lines[at]` is pip's "no version" after the retries of THAT attempt ran out for THAT
    project, and the nearest "Could not find a version" line (that one or above it) lists no version. The attempt
    starts after the "no version" lines of an earlier pip call above it; a retry counts only when its index page is
    the decisive requirement's project. Known limit: one attempt that timed out on one index and found no such
    project on another reads as an outage; pip's output cannot tell the two apart."""
    m = _PIP_REQUIREMENT.search(lines[at])
    if not (_PIP_NOT_FOUND.search(lines[at]) and m):
        return False
    own = at - 1 if at and not _PIP_FIND.search(lines[at]) and _PIP_FIND.search(lines[at - 1]) else at   # its pair
    start = next((i + 1 for i in range(own - 1, -1, -1) if _PIP_NOT_FOUND.search(lines[i])), 0)
    project = _pip_project(m.group(1))
    if not any(_PIP_EXHAUSTED.search(x) and (r := _PIP_RETRY_PROJECT.search(x)) and _pip_project(r.group(1)) == project
               for x in lines[start:at]):
        return False
    find = next((x for x in reversed(lines[:at + 1]) if _PIP_FIND.search(x)), "")
    return not _PIP_VERSIONS.search(find)
