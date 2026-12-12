"""An upper-case module constant is assigned once: a second top-level assignment silently replaces the first for every
user in the module (the kit's console drain waited the RNS exchange's 3 s box quiet instead of its own 1 s)."""
from __future__ import annotations

import ast

from repo_paths import REPO as ROOT

TREES = ("lhpc", "testlab", "tests", "tools")


def _names(target):
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, (ast.Tuple, ast.List)):
        return [n for t in target.elts for n in _names(t)]
    return []


def duplicates(source):
    """{NAME: [lines]} of every upper-case name assigned more than once in the module's top-level body."""
    lines = {}
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets = [node.target]
        else:
            continue
        for name in (n for t in targets for n in _names(t)):
            if name.isupper():
                lines.setdefault(name, []).append(node.lineno)
    return {name: at for name, at in lines.items() if len(at) > 1}


def test_the_check_sees_tuple_and_annotated_assignments():
    assert duplicates("A, B = 1, 2\nC: int = 3\nB = 4\nC: int = 5\nd = 6\nd = 7\n") == {"B": [1, 3], "C": [2, 4]}


def test_no_module_assigns_an_upper_case_constant_twice():
    found, walked = [], set()
    for tree in TREES:
        for path in sorted((ROOT / tree).rglob("*.py")):
            rel = path.relative_to(ROOT)
            if any(p.startswith(".") or p == "__pycache__" for p in rel.parts):
                continue
            walked.add(rel.as_posix())
            for name, at in duplicates(path.read_text(encoding="utf-8")).items():
                found.append(f"{rel}: {name} lines {at}")
    assert "testlab/hardware/peer.py" in walked and "lhpc/version.py" in walked   # the walk reached the trees
    assert found == []
