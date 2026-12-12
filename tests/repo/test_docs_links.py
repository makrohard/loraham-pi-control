"""The Markdown pages keep their links and their table of contents true: every relative link or
image points at a tracked file, every `#anchor` into a page names one of its headings, and each
docs page opens its `## ` sections with a `## Contents` that lists every other one
(docs/maintenance.md R6).

It reads only the tracked Markdown pages and the list of tracked files, never production code.
Out of scope (R12): the vendored rnode-flasher README, CHANGELOG.md and THIRD-PARTY-NOTICES.md.
"""

import re
import subprocess
from urllib.parse import unquote

import pytest
import repo_paths

ROOT = repo_paths.REPO

_OUT_OF_SCOPE = {"CHANGELOG.md", "THIRD-PARTY-NOTICES.md",
                 "lhpc/data/meshchat-dist/rnode-flasher/README.md"}
_TOC_PAGES = {"README.md", "MAINTAINING.md", "CONTRIBUTING.md", "demo/README.md", "testlab/README.md"}

_LINK = re.compile(r"\[[^\]]*\]\(<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\)")
_CODE_SPAN = re.compile(r"`+[^`]*`+")
_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")


def _tracked():
    out = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"],
                         capture_output=True, text=True, check=True).stdout
    return {p for p in out.split("\0") if p}


def _pages(tracked):
    return sorted(p for p in tracked if p.endswith(".md") and p not in _OUT_OF_SCOPE)


def _lines(page):
    """(line number, text) outside fenced code blocks."""
    fence = None
    for n, line in enumerate((ROOT / page).read_text().splitlines(), 1):
        mark = line.lstrip()[:3]
        if fence is None and mark in ("```", "~~~"):
            fence = mark
            continue
        if fence is not None:
            if mark == fence:
                fence = None
            continue
        yield n, line


def _slug(title):
    """GitHub's heading anchor: link text kept, lower case, punctuation dropped, spaces to '-'."""
    title = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", title)
    title = re.sub(r"<[^>]+>", "", title).lower()
    return re.sub(r"[^\w\- ]", "", title).replace(" ", "-")


def _headings(page):
    """(level, title, anchor) in page order; a repeated anchor gets GitHub's -1, -2 suffix."""
    seen, out = {}, []
    for _, line in _lines(page):
        m = _HEADING.match(line)
        if m:
            base = _slug(m.group(2))
            n = seen.get(base, 0)
            seen[base] = n + 1
            out.append((len(m.group(1)), m.group(2), base if n == 0 else f"{base}-{n}"))
    return out


def _links(pages):
    """(page, line, target) of each relative link or image, also one whose text wraps onto the next line."""
    for page in pages:
        kept = {n: _CODE_SPAN.sub("", line) for n, line in _lines(page)}
        text = "\n".join(kept.get(n, "") for n in range(1, max(kept, default=0) + 1))
        for m in _LINK.finditer(text):
            if not re.match(r"^[a-z][a-z0-9+.-]*:", m.group(1)):
                yield page, text.count("\n", 0, m.start()) + 1, m.group(1)


def _resolve(page, path):
    """The tracked path a relative link names, or None when it leaves the repository."""
    parts = []
    for part in (page.rsplit("/", 1)[0].split("/") if "/" in page else []) + unquote(path).split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if not parts:
                return None
            parts.pop()
        else:
            parts.append(part)
    return "/".join(parts)


@pytest.mark.needs_git_checkout
def test_every_relative_link_points_at_a_tracked_file():
    tracked = _tracked()
    dirs = {p.rsplit("/", i)[0] for p in tracked for i in range(1, p.count("/") + 1)}
    pages = _pages(tracked)
    links = list(_links(pages))
    assert links and any(page == "docs/cli.md" for page, _, _ in links)
    broken = []
    for page, n, target in links:
        path = target.partition("#")[0]
        if path and _resolve(page, path) not in tracked | dirs:
            broken.append(f"{page}:{n} {target}")
    assert not broken, "links to no tracked file:\n" + "\n".join(broken)


@pytest.mark.needs_git_checkout
def test_every_anchor_into_a_page_names_one_of_its_headings():
    tracked = _tracked()
    pages = _pages(tracked)
    anchored = [(page, n, target) for page, n, target in _links(pages) if "#" in target]
    assert anchored and any(page == "docs/cli.md" for page, _, _ in anchored)
    anchors, broken = {}, []
    for page, n, target in anchored:
        path, _, anchor = target.partition("#")
        dest = _resolve(page, path) if path else page
        if not dest or not dest.endswith(".md") or dest not in tracked:
            continue
        if dest not in anchors:
            anchors[dest] = {a for _, _, a in _headings(dest)}
        if unquote(anchor) not in anchors[dest]:
            broken.append(f"{page}:{n} {target}")
    assert not broken, "anchors that name no heading:\n" + "\n".join(broken)


@pytest.mark.needs_git_checkout
def test_contents_opens_each_page_and_lists_every_section():
    pages = [p for p in _pages(_tracked()) if p.startswith("docs/") or p in _TOC_PAGES]
    assert "docs/cli.md" in pages and "README.md" in pages
    wrong = []
    for page in pages:
        sections = [(title, anchor) for level, title, anchor in _headings(page) if level == 2]
        if not sections:
            wrong.append(f"{page}: no '## Contents' (no '## ' section at all)")
            continue
        if sections[0][0] != "Contents":
            wrong.append(f"{page}: first '## ' is {sections[0][0]!r}, not 'Contents'")
            continue
        h2 = [n for n, line in _lines(page) if (m := _HEADING.match(line)) and len(m.group(1)) == 2]
        end = h2[1] if len(h2) > 1 else float("inf")
        listed = {target[1:] for _, n, target in _links([page]) if h2[0] < n < end and target.startswith("#")}
        missing = [title for title, anchor in sections[1:] if anchor not in listed]
        if missing:
            wrong.append(f"{page}: '## Contents' does not list {missing}")
    assert not wrong, "\n".join(wrong)
