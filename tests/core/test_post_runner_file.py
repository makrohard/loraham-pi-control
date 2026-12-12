"""The detached post-start runner is a file (lhpc/core/post_runner.py); a launcher is that file with its 7 data
lines written by the renderer."""

import ast
import os
import re

import pytest

from lhpc.core import commands, post_runner, runtime_fs
from lhpc.core.paths import PathContainmentError, Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService

DATA_NAMES = ("STEPS", "_POS_VALUES", "BINDING", "GATED", "META", "ROOT", "RESULT_REL")
KINDS = ["delay", "exec", "tcp_wait", "tcp_send", "log_wait"]
BINDING = {"main_launch_id": "main-1", "main_pid": 4194999, "main_starttime": 7, "main_pgid": 4194999,
           "main_sid": 4194999}
META = {"stack": "meshtastic", "note": "a\\1b"}          # a backslash a replacement string would rewrite


def _every_kind_launcher(tmp_path) -> str:
    """A launcher holding every step kind, a binding, meta and a result path. The tcp_send lines end in a
    newline, so the written step list holds a backslash."""
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    comp = svc.stack("meshtastic").component("meshtastic")
    steps = [
        {"kind": "delay", "seconds": 1},
        {"kind": "exec", "argv": ["set-position", "--setlat", "51.5", "--setlon", "-0.1"], "label": "position"},
        {"kind": "tcp_wait", "port": "4403", "timeout": 5},
        {"kind": "tcp_send", "port": "4403", "data": "--txpower {daemon:power}\n", "probe": "--info\n",
         "probe_line": "TXPWR {value} dBm", "probe_expect": "{daemon:power}", "ack_line": "TX power set",
         "refused_line": "TX power refused"},
        {"kind": "log_wait", "path": "{runtime}/logs/console.log", "pattern": "ready", "timeout": 5},
    ]
    return commands.render_post_launcher(
        steps, comp, svc.stack_config("meshtastic"), svc.config().operator, str(tmp_path), "/src", "433",
        binding=BINDING, gated=True, meta=META, result_path=str(tmp_path / "state" / "post" / "r.json"),
        daemon={"power": "14"})


def test_launcher_is_the_file_with_its_slots_filled(tmp_path):
    """Every launcher line is the runner file's line, except the 7 data lines: each is written once, as
    `NAME = repr(value)`, with the value the render was given."""
    file_lines = commands._POST_RUNNER.split("\n")
    launcher_lines = _every_kind_launcher(tmp_path).split("\n")
    assert len(launcher_lines) == len(file_lines), "a written value broke a line"
    expected = {"_POS_VALUES": ["-0.1", "51.5"], "BINDING": BINDING, "GATED": True, "META": META,
                "ROOT": str(tmp_path), "RESULT_REL": ("state", "post", "r.json")}
    written = []
    for file_line, line in zip(file_lines, launcher_lines, strict=True):
        data = re.fullmatch(rf"({'|'.join(DATA_NAMES)}) = .*", file_line)
        if data is None:
            assert line == file_line
            continue
        name = data.group(1)
        written.append(name)
        if name != "STEPS":
            assert line == f"{name} = {expected[name]!r}"
            continue
        steps = ast.literal_eval(line.removeprefix("STEPS = "))
        assert line == f"STEPS = {steps!r}"
        assert [s["kind"] for s in steps] == KINDS
        assert steps[3]["data"] == "--txpower 14\n" and steps[3]["probe"] == "--info\n"
    assert sorted(written) == sorted(DATA_NAMES)


def _runner_accepts(monkeypatch, root, rel) -> bool:
    """The runner's walker: accept = an fd list (closed here), refuse = None."""
    monkeypatch.setattr(post_runner, "ROOT", str(root))
    monkeypatch.setattr(post_runner, "RESULT_REL", rel)
    fds = post_runner._walk_parent()
    if fds is None:
        return False
    post_runner._close_all(fds)
    return True


def _runtime_fs_accepts(root, rel) -> bool:
    """The controller's walker, not creating: accept = the context enters, refuse = PathContainmentError."""
    try:
        with runtime_fs._walk_parent(Paths(runtime_root=root), root.joinpath(*rel), create=False):
            return True
    except PathContainmentError:
        return False


@pytest.mark.parametrize(("case", "accepted"), [
    ("plain parent", True),
    ("symlinked root", True),
    ("symlinked parent", False),
    ("non-directory parent", False),
])
def test_the_two_walkers_agree(tmp_path, monkeypatch, case, accepted):
    """The runner cannot import lhpc, so it carries its own copy of runtime_fs._walk_parent; both give the same
    answer on the same tree: the root may be a symlink, a parent under it may not be one, nor a file."""
    real = tmp_path / "real"
    (real / "state").mkdir(parents=True)
    (real / "file").write_text("x")
    os.symlink(real / "state", real / "link")
    os.symlink(real, tmp_path / "root-link")
    root, parent = {"plain parent": (real, "state"), "symlinked root": (tmp_path / "root-link", "state"),
                    "symlinked parent": (real, "link"), "non-directory parent": (real, "file")}[case]
    rel = (parent, "r.json")
    assert (_runner_accepts(monkeypatch, root, rel), _runtime_fs_accepts(root, rel)) == (accepted, accepted)
