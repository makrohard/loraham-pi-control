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
    "utc stamp": (re.escape("%Y-%m-%dT%H:%M:%SZ"), "lhpc/core/utcstamp.py"),
    "own rid": (r"getattr\(.+, *['\"]rid['\"], *(''|\"\")\)", "lhpc/core/commands.py"),
}
ALLOWED: dict = {
    # word: {(file, stripped line text): count}  # reason
    "up states": {},
    "radio id": {},
    "utc stamp": {   # module budget at its limit: the import line would wrap (plan R-F): stays
        ("lhpc/core/service_auto_install.py",
         'marker["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())'): 2,
        ("lhpc/core/service_auto_install.py", 'marker["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ",'): 1,
    },
    "own rid": {   # module budget at its limit and no plain `from . import` line to join (plan R-F): stays
        ("lhpc/core/service_identity.py",
         'if band and not getattr(inst, "rid", "") and self.stack_bands(self.stack_of(target) or target):'): 1,
        ("lhpc/core/service_restart_marker.py",
         'mkey = _instances.key(sid, inst if getattr(inst, "rid", "") else _instances.copy_of(self, sid, band=cfg_band)[0])'
         '  # K5'): 1,
        ("lhpc/core/service_restart_marker.py", 'rid = getattr(inst, "rid", "")'): 1,
    },
}


def spelled_out(pattern: str) -> collections.Counter:
    """(file, stripped line) -> count of every line of lhpc/**/*.py that matches `pattern`."""
    rx, hits = re.compile(pattern), collections.Counter()
    for path in sorted((ROOT / "lhpc").rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        if not rel.startswith(SKIP):
            hits.update((rel, line.strip()) for line in path.read_text().splitlines() if rx.search(line))
    return hits


@pytest.mark.parametrize("word", sorted(WORDS))
def test_a_shared_word_is_spelled_out_only_in_its_home(word):
    pattern, home = WORDS[word]
    hits = spelled_out(pattern)
    outside = collections.Counter({k: n for k, n in hits.items() if k[0] != home})
    assert outside == collections.Counter(ALLOWED[word])
    assert any(f == home for f, _ in hits), f"anchor: the scan finds the word in its home {home}"
