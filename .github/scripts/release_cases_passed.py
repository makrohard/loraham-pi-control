#!/usr/bin/env python3
"""Exit 0 only when every required release case PASSED in the release lane's JUnit.

pytest exits 0 when cases are skipped, so a release run in which required cases never ran (the lane's opt-in
variable lost, a skip without an earlier failure) would end green. This step makes the job's conclusion say
it: a required name that is missing, or has any testcase with a failure, error or skipped child, fails the
job with one `::error::` line per name. An unreadable JUnit or required list fails it too. Cases the list
does not name are not judged. Standard library only: it runs on the runner, outside the lab image.

Usage: release_cases_passed.py <junit.xml> <required-release-cases.json>
"""
from __future__ import annotations

import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

ORDER = ("failed", "error", "skipped")       # the reason named when a case has several


def outcome(case: ET.Element) -> str:
    for tag, word in (("failure", "failed"), ("error", "error"), ("skipped", "skipped")):
        if case.find(tag) is not None:
            return word
    return "passed"


def not_passed(root: ET.Element, required: list[str]) -> list[tuple[str, str]]:
    """(name, reason) for every required name that did not pass, in the list's order."""
    seen: dict[str, set[str]] = {}
    for case in root.iter("testcase"):
        seen.setdefault(case.get("name", ""), set()).add(outcome(case))
    out = []
    for name in required:
        got = seen.get(name)
        if not got:
            out.append((name, "missing"))
        elif got != {"passed"}:
            out.append((name, next(w for w in ORDER if w in got)))
    return out


def unreadable(path: str, exc: Exception) -> int:
    print(f"::error::release cases unreadable ({path})")
    print(f"{path}: {exc}", file=sys.stderr)
    return 1


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: release_cases_passed.py <junit.xml> <required-release-cases.json>", file=sys.stderr)
        return 2
    try:
        required = json.loads(Path(argv[1]).read_text())["required_cases"]
        if not isinstance(required, list) or not required or not all(isinstance(n, str) for n in required):
            raise ValueError("required_cases is not a non-empty list of names")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return unreadable(argv[1], exc)
    try:
        root = ET.parse(argv[0]).getroot()
    except (OSError, ET.ParseError) as exc:
        return unreadable(argv[0], exc)
    bad = not_passed(root, required)
    for name, reason in bad:
        print(f"::error::required release case {name} did not pass: {reason}")
    if bad:
        return 1
    print(f"every required release case passed ({len(required)})")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
