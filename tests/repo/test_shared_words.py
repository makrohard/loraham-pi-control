"""One home per shared word: an idea the code repeats lives in one helper, and no module under lhpc/ spells it out
again. Each pattern is the one the site census uses for its word, so a site the census finds and nobody converted
fails here. A site that has to stay spelled out is allowed by file, its stripped line text and its count, each
with its reason."""
import collections
import re

import pytest

import repo_paths

ROOT = repo_paths.REPO
SKIP = ("lhpc/data/meshcore_host/",)      # a separate package: its own pyproject, it must not import lhpc
WORDS = {
    # word: (census pattern, its home)
    "up states": (r"RunState\.(RUNNING|DEGRADED), RunState\.(DEGRADED|RUNNING)", "lhpc/core/model.py"),
    "radio id": (re.escape("r[1-9][0-9]?"), "lhpc/core/commands.py"),
}
ALLOWED: dict = {
    # word: {(file, stripped line text): count}  # reason
    "up states": {},
    "radio id": {},
}


def spelled_out(pattern: str, home: str) -> collections.Counter:
    """(file, stripped line) -> count of every line of lhpc/**/*.py outside `home` that matches `pattern`."""
    rx, hits = re.compile(pattern), collections.Counter()
    for path in sorted((ROOT / "lhpc").rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        if rel != home and not rel.startswith(SKIP):
            hits.update((rel, line.strip()) for line in path.read_text().splitlines() if rx.search(line))
    return hits


@pytest.mark.parametrize("word", sorted(WORDS))
def test_a_shared_word_is_spelled_out_only_in_its_home(word):
    assert spelled_out(*WORDS[word]) == collections.Counter(ALLOWED[word])
