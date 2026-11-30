"""LHPC asks the running Reticulum node through ONE client, lhpc/data/scripts/rns-node-rpc.py, which never binds a port
and never constructs a Reticulum. RNS's own command-line clients (rnstatus, rnpath, ...) construct one: when the node's
port is taken but refuses connections they start an instance of their own from the node's config and bring its radio
up behind the node. So no file of the `lhpc` package invokes one of them, nor constructs `RNS.Reticulum(` itself.

An invocation is an argv element naming the tool (`"rnstatus"` with its closing quote, also inside a `"bin" / "<tool>"`
path join) or a `bin/<tool>` path; a name in prose or backticks is none. The canaries below prove each form is caught."""
import re
from importlib import resources

import pytest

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
