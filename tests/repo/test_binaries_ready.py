"""install-pc's bounded wait for the binaries publish (.github/scripts/binaries_ready.py): it checks the same
newest_entry the page's stack install takes, waits only while that says "none published yet", and each matrix
row's target is the one binary_target() gives on that OS. The seam is the injected fetch; the clock and sleep
are fakes, so no network and no real time."""
import importlib.util

import pytest
import repo_paths
import yaml

from lhpc.core import binary_install as bi
from lhpc.core import manifest
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService

SCRIPT = repo_paths.REPO / ".github" / "scripts" / "binaries_ready.py"
WORKFLOW = repo_paths.REPO / ".github" / "workflows" / "install-pc.yml"
TARGET = "amd64-trixie"
# os-release of each matrix image (Debian 13's names its codename; Ubuntu 26.04 as tests/host/test_platforms.py)
OS_RELEASE = {"debian13": 'ID=debian\nVERSION_ID="13"\nVERSION_CODENAME=trixie\n',
              "ubuntu2604": 'ID=ubuntu\nID_LIKE=debian\nVERSION_ID="26.04"\nVERSION_CODENAME=resolute\n'}


def _script():
    spec = importlib.util.spec_from_file_location("binaries_ready", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _entry(stack_id, target):
    covers = next(s for s in manifest.load_manifest() if s.id == stack_id).binary.covers
    name = f"{stack_id}-{'f' * 64}.tar.zst"
    return {"filename": name, "url": f"https://example.invalid/{name}", "sha256": "f" * 64, "size": 10,
            "components": dict.fromkeys(covers, "a" * 40), "inputs": {}, "target": target,
            "smoke": {"mode": "mandatory", "result": "passed"},
            "published_at": "2026-11-30T08:00:00Z"}


def _index(**targets):
    """stack id -> the target its one entry is for."""
    return {"schema": bi.INDEX_SCHEMA, "stacks": {sid: [_entry(sid, t)] for sid, t in targets.items()}}


class Fakes:
    """fetch serves index n after n sleeps (the last one stays); sleep moves the clock; a runaway loop fails."""

    def __init__(self, *indexes):
        self.indexes, self.now, self.sleeps = indexes, 0.0, 0

    def fetch(self, url):
        return self.indexes[min(self.sleeps, len(self.indexes) - 1)]

    def sleep(self, s):
        self.sleeps += 1
        assert self.sleeps < 100, "the wait never ends"
        self.now += s

    def clock(self):
        return self.now

    def main(self, *argv):
        return _script().main(list(argv), fetch=self.fetch, sleep=self.sleep, clock=self.clock,
                              interval=300, bound=1200)


def test_ready_at_once_exits_0_without_a_sleep():
    f = Fakes(_index(daemon=TARGET, meshtastic=TARGET, meshcom=TARGET))
    assert f.main(TARGET) == 0 and f.sleeps == 0


def test_published_while_waiting_exits_0_after_one_sleep():
    f = Fakes(_index(daemon=TARGET, meshtastic=TARGET, meshcom="aarch64-trixie"),
              _index(daemon=TARGET, meshtastic=TARGET, meshcom=TARGET))
    assert f.main(TARGET) == 0 and f.sleeps == 1


def test_a_stack_still_missing_past_the_bound_exits_1_naming_it(capsys):
    f = Fakes(_index(daemon=TARGET, meshtastic=TARGET, meshcom="amd64-resolute"))
    assert f.main(TARGET) == 1 and f.sleeps == 4
    assert "no amd64-trixie entry for meshcom after 20 min (the binaries publish is a train step)" \
        in capsys.readouterr().err


def test_a_malformed_index_exits_1_at_once(capsys):
    f = Fakes({"schema": bi.INDEX_SCHEMA, "stacks": {"daemon": "not a list"}})
    assert f.main(TARGET) == 1 and f.sleeps == 0
    assert "malformed" in capsys.readouterr().err


def test_a_target_the_builder_does_not_publish_for_is_a_usage_error():
    assert Fakes(_index()).main("amd64-bookworm") == 2
    assert Fakes(_index(daemon="aarch64-trixie", meshtastic="aarch64-trixie", meshcom="aarch64-trixie")) \
        .main("aarch64-trixie") == 0                                  # the Pi target is one of them


def test_a_pc_target_waits_for_every_binary_stack():
    assert _script().not_ready(TARGET, lambda url: _index(daemon=TARGET, meshcom=TARGET)) == ["meshtastic"]


@pytest.mark.parametrize("row", yaml.safe_load(WORKFLOW.read_text())["jobs"]["doc-run"]["strategy"]["matrix"]
                         ["include"], ids=lambda r: r["os"])
def test_each_matrix_row_waits_for_the_target_its_os_installs(tmp_path, row):
    files = {"/etc/os-release": OS_RELEASE[row["os"]], "/proc/sys/kernel/arch": "x86_64\n"}
    box = ControllerService(system=FakeSystem(files=files, paths={"/lib64/ld-linux-x86-64.so.2"}).system,
                            paths=Paths(runtime_root=tmp_path))
    assert row["target"] == box.binary_target()


def test_the_page_step_runs_after_the_wait_in_a_venv_with_the_pinned_deps():
    steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["doc-run"]["steps"]
    names = [s.get("name", "") for s in steps]
    wait = names.index("The binary index lists ${{ matrix.target }} for its binary stacks")
    assert wait < next(i for i, n in enumerate(names) if n.startswith("The page, block by block"))
    # each matrix row waits for its own target (unset breaks set -u, a fixed one waits for the other OS's binaries)
    assert steps[wait]["env"] == {"TARGET": "${{ matrix.target }}"}
    # lhpc imports its pinned dependencies (cryptography): the runner's bare python3 has none of them
    assert steps[wait]["run"].splitlines() == [
        "set -euo pipefail",
        ". .github/scripts/retry.sh",
        'python3 -m venv "$RUNNER_TEMP/binaries-ready"',
        'retry 3 "$RUNNER_TEMP/binaries-ready/bin/pip" install -q --require-hashes --no-deps -r requirements.lock',
        '"$RUNNER_TEMP/binaries-ready/bin/python" .github/scripts/binaries_ready.py "$TARGET"',
    ]
