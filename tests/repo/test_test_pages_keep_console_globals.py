"""A test that runs script in a console page never assigns a window global the console's own scripts set (`window.X =`
in lhpc/adapters/web/static/*.js). A test that sets `window.lhpcShown`, the function shown.js gives the in-tree
pollers, makes every call to it on that page throw, and the test fails on that error.

A census over the test trees that no driven path can prove for every test (tests/README.md rule 1, exception): a
browser test that takes one of those names fails only when the page calls it during the test, so a new one fails
here. It sees `window.X =` assignments only. Behavioural twin: testlab/tests/browser/test_backup_console_flow.py,
which watches the backup banners on the stacks page while the Time panel ticks."""
import re

import repo_paths

STATIC = repo_paths.REPO / "lhpc" / "adapters" / "web" / "static"
TEST_TREES = (repo_paths.TESTS, repo_paths.REPO / "testlab" / "tests")
ASSIGN = re.compile(r"\bwindow\.([A-Za-z_$][\w$]*)\s*=(?!=)")


def _assigned(paths):
    return {(name, str(p.relative_to(repo_paths.REPO)))
            for p in paths for name in ASSIGN.findall(p.read_text(encoding="utf-8"))}


def test_console_globals_are_found():
    names = {name for name, _ in _assigned(STATIC.glob("*.js"))}
    assert {"lhpcShown", "lhpcDaemonState"} <= names, names          # the census sees the scripts' globals


def test_no_test_assigns_a_console_global():
    console = {name for name, _ in _assigned(STATIC.glob("*.js"))}
    tests = _assigned(p for tree in TEST_TREES for p in tree.rglob("*.py"))
    assert sorted(hit for hit in tests if hit[0] in console) == []
