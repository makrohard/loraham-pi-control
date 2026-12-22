"""LHPC asks the running Reticulum node through ONE client, lhpc/data/scripts/rns-node-rpc.py, which never binds a port
and never constructs a Reticulum. RNS's own command-line clients (rnstatus, rnpath, ...) construct one: when the node's
port is taken but refuses connections they start an instance of their own from the node's config and bring its radio
up behind the node. So no file of the `lhpc` package invokes one of them, nor constructs `RNS.Reticulum(` itself.
The lab's lanes keep the same rule: their one client of the node, testlab/lhpc_testlab/data/rns-path-request.py,
constructs a Reticulum with no interface of its own. The only other construction there is the lab's second node,
testlab/lhpc_testlab/data/rns-second-node.py: its own config, no shared instance, one TCP link to the running node.

An invocation is an argv element naming the tool (`"rnstatus"` with its closing quote, also inside a `"bin" / "<tool>"`
path join) or a `bin/<tool>` path; a name in prose or backticks is none. The canaries below prove each form is caught."""
import re
from importlib import resources

import pytest

import repo_paths

TOOLS = "rnstatus|rnpath|rnprobe|rncp|rnx|rnid|rnsd"
_Q = "[\"']"
PATTERN = re.compile(rf"{_Q}({TOOLS}){_Q}|\bbin/({TOOLS})\b|\bRNS\.Reticulum\(")   # a "bin" / "<tool>" join: quoted
SUFFIXES = (".py", ".sh", ".toml")


def _package_files(top):
    for entry in top.iterdir():
        if entry.is_dir():
            yield from _package_files(entry)
        elif entry.name.endswith(SUFFIXES):
            yield entry


def _hits(text):
    return [n for n, line in enumerate(text.splitlines(), 1) if PATTERN.search(line)]


def test_no_package_file_invokes_an_rns_command_line_client_or_builds_a_reticulum():
    top = resources.files("lhpc")
    files = list(_package_files(top))
    hits = [f"{f}:{n}" for f in files for n in _hits(f.read_text(encoding="utf-8", errors="replace"))]
    assert hits == [] and any(f.name == "rns-node-rpc.py" for f in files), hits   # anchor: the client was scanned


# The lab's lanes and their package. Out of this scope, each for its reason: testlab/hardware and its tests (their own
# guard, testlab/tests/hardware/test_kit_files.py), testlab/tests/unit and tests/ (fakes, stubs and canaries naming the
# tools), .github/scripts/check-node-rpc.py (runs rnsd and the pinned clients on purpose, loopback, no radio).
LAB = ("testlab/lhpc_testlab", "testlab/tests/release", "testlab/tests/acceptance", "testlab/tests/browser",
       "testlab/tests/slowbuild")
LAB_ALLOWED = {
    # the one lab client of the node: a Reticulum with an empty [interfaces], attached or exit 2
    ("testlab/lhpc_testlab/data/rns-path-request.py",
     "reticulum = RNS.Reticulum(configdir=client_dir, loglevel=RNS.LOG_ERROR, require_shared_instance=True)"),
    # the lab's second node, no client of the first: its own config, no shared instance, one TCPClientInterface
    ("testlab/lhpc_testlab/data/rns-second-node.py",
     "reticulum = RNS.Reticulum(configdir=config_dir, loglevel=RNS.LOG_ERROR)     # held: the node lives with it"),
    # an install check: the node's venv has RNS's tools (a file test, nothing runs)
    ("testlab/tests/release/test_release_verify.py",
     'rnstatus = svc.paths.resolve_source(rns.source.path) / ".venv" / "bin" / "rnstatus"'),
}


def test_no_lab_lane_file_invokes_an_rns_command_line_client_but_the_one_lab_client():
    scanned = {top: list(_package_files(repo_paths.REPO / top)) for top in LAB}
    assert all(scanned.values()), [top for top, files in scanned.items() if not files]   # every folder was scanned
    hits = {(str(f.relative_to(repo_paths.REPO)), line.strip())
            for files in scanned.values() for f in files
            for line in f.read_text(encoding="utf-8", errors="replace").splitlines() if PATTERN.search(line)}
    assert hits == LAB_ALLOWED                       # the client's own construction among them: it was scanned


def test_the_scan_takes_every_python_shell_and_toml_file_at_any_depth(tmp_path):
    for rel in ("a.py", "b.sh", "c.toml", "d.md", "e.json", "sub/deeper/f.py", "sub/g.sh"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("")
    assert sorted(str(f.relative_to(tmp_path)) for f in _package_files(tmp_path)) == [
        "a.py", "b.sh", "c.toml", "sub/deeper/f.py", "sub/g.sh"]


@pytest.mark.parametrize("line", [
    'run([str(src / ".venv" / "bin" / "rnstatus"), "--config", d])',
    "argv = ['rnpath', '-t', dest]",
    'cmd = f"{venv}/bin/rnprobe {dest}"',
    "argv = ['rnx', '-x', command]",
    'reticulum = RNS.Reticulum(configdir, require_shared_instance=True)',
    "src / '.venv' / 'bin' / 'rnsd'",
])
def test_every_invocation_form_is_caught(line):
    assert _hits(line) == [1]


@pytest.mark.parametrize("line", [
    "the node's interface list (as `rnstatus -j` would show it)",
    'purpose = "rnsd-equivalent shared instance for the box"',
    "rnstatus.py :181-209 are rnstatus's words",
    "RNS.Reticulum is never constructed here",
])
def test_prose_is_not_an_invocation(line):
    assert _hits(line) == []
