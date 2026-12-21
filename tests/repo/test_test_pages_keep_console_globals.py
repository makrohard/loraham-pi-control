"""A test that runs script in a console page never assigns a window global the console's own scripts set (`window.X =`
in lhpc/adapters/web/static/*.js). The backup panel's browser test once kept its record in `window.lhpcShown`, the
function every in-tree poller calls (shown.js); once the Time panel ticked on the same page, each tick threw and the
test went red on the page's console error.

A census over the test trees (tests/README.md rule 1, exception): a new test that assigns one of those names fails here."""
import re

import repo_paths

STATIC = repo_paths.REPO / "lhpc" / "adapters" / "web" / "static"
TEST_TREES = (repo_paths.TESTS, repo_paths.REPO / "testlab" / "tests")
ASSIGN = re.compile(r"\bwindow\.([A-Za-z_$][\w$]*)\s*=(?!=)")


def _assigned(paths):
    return {(name, str(p.relative_to(repo_paths.REPO))) for p in paths for name in ASSIGN.findall(p.read_text())}


def test_console_globals_are_found():
    names = {name for name, _ in _assigned(STATIC.glob("*.js"))}
    assert {"lhpcShown", "lhpcDaemonState"} <= names, names          # the census sees the scripts' globals


def test_no_test_assigns_a_console_global():
    console = {name for name, _ in _assigned(STATIC.glob("*.js"))}
    tests = _assigned(p for tree in TEST_TREES for p in tree.rglob("*.py"))
    assert sorted(hit for hit in tests if hit[0] in console) == []
