"""testlab's `waiting` input: lhpc-binaries builds that are not public yet are installed by the lanes as if they were.
`.github/scripts/acquire-binaries.sh` runs whole against a folder per release (a fake `gh`),
and the product itself says which entry of the filled mirror it installs."""
import hashlib
import json
import os
import subprocess

import pytest
import repo_paths
import yaml

from lhpc.core import binary_install as bi

REPO = repo_paths.REPO
PI, PC = "aarch64-trixie", "amd64-trixie"
COVERS = ("meshcom-qemu",)
GH = """#!/usr/bin/env python3
import os, pathlib, shutil, sys
a, rel = sys.argv[1:], pathlib.Path(os.environ["RELEASES_DIR"], sys.argv[3])
with open(os.environ["GH_LOG"], "a") as fh:
    fh.write(" ".join(a) + "\\n")
if a[:2] == ["release", "view"]:
    print("\\n".join(p.name for p in rel.iterdir()))
elif a[:2] == ["release", "download"]:
    shutil.copy(rel / a[a.index("-p") + 1], a[a.index("-D") + 1])
else:
    sys.exit(f"unexpected gh {a}")
"""


class Lab:
    """The two releases as folders, and one run of the acquire step of a job with BIN_STACKS=meshcom."""

    def __init__(self, tmp_path):
        self.tmp, self.release, self.stacks = tmp_path, tmp_path / "rel" / "binaries", {"meshcom": []}
        for d in (tmp_path / "rel", self.release, tmp_path / "rel" / "binaries-2", tmp_path / "bin", tmp_path / "rt"):
            d.mkdir()
        for tool, body in (("gh", GH), ("uname", "#!/bin/sh\necho aarch64\n")):
            (tmp_path / "bin" / tool).write_text(body)
            (tmp_path / "bin" / tool).chmod(0o755)

    def build(self, run, published_at="2026-12-01T00:00:00Z", target=PI, waiting=False,
              release="binaries"):
        """The meshcom build of a build-binary run: its artifact in that release, its entry public or waiting."""
        data = f"{run} {target}".encode()
        sha = hashlib.sha256(data).hexdigest()
        name = f"meshcom-{sha}.tar.zst"
        (self.release.parent / release / name).write_bytes(data)
        entry = {"filename": name,
                 "url": f"https://github.com/makrohard/lhpc-binaries/releases/download/{release}/{name}",
                 "sha256": sha, "size": len(data), "components": dict.fromkeys(COVERS, "a" * 40), "inputs": {},
                 "target": target, "smoke": {"mode": "mandatory", "result": "passed"}, "published_at": published_at,
                 "build_run": f"{run}.1"}
        if waiting:
            (self.release / f"waiting-{run}.json").write_text(json.dumps({"schema": 3, "stacks": {"meshcom": [entry]}}))
        else:
            self.stacks["meshcom"].append(entry)
        return sha

    def acquire(self, waiting):
        (self.release / "index-v3.json").write_text(json.dumps({"schema": 3, "stacks": self.stacks}))
        env = {"PATH": f"{self.tmp / 'bin'}:{os.environ['PATH']}", "HOME": str(self.tmp), "BIN_STACKS": "meshcom",
               "RUNNER_TEMP": str(self.tmp / "rt"), "GITHUB_ENV": str(self.tmp / "github_env"),
               "RELEASES_DIR": str(self.release.parent), "GH_LOG": str(self.tmp / "gh.log")}
        if waiting is not None:
            env["WAITING_RUNS"] = waiting
        return subprocess.run(["bash", ".github/scripts/acquire-binaries.sh"], cwd=REPO, env=env, capture_output=True,
                              text=True, timeout=60, check=False)

    def installs(self):
        """The sha256 of the entry the product installs from the filled mirror."""
        mirror = self.tmp / "rt" / "binmirror"
        idx = json.loads((mirror / "index-v3.json").read_text())
        got = bi.newest_entry(bi.index_entries(idx, "meshcom"), PI, COVERS)
        assert hashlib.sha256((mirror / got.filename).read_bytes()).hexdigest() == got.sha256
        return got.sha256

    def gh_calls(self):
        log = self.tmp / "gh.log"
        return log.read_text().splitlines() if log.exists() else []


@pytest.mark.parametrize("public_at", ["2026-12-02T00:00:00Z", "2099-01-01T00:00:00Z"], ids=["later", "in-the-future"])
def test_a_waiting_build_is_what_the_lane_installs(tmp_path, public_at):
    """Also when a build that went public later is there, or one with a time that is still to come (a clock that ran
    ahead): the waiting one is the one to be tested."""
    lab = Lab(tmp_path)
    lab.build(5)
    lab.build(6, published_at=public_at)
    mine = lab.build(7, published_at="2026-12-01T00:00:00Z", waiting=True)
    lab.build(8, target=PC, waiting=True)
    r = lab.acquire("7 8")
    assert r.returncode == 0, r.stdout + r.stderr
    assert lab.installs() == mine


@pytest.mark.parametrize("ids", ["9 10", "10 9"])
def test_of_two_waiting_builds_the_later_run_is_the_one_tested(tmp_path, ids):
    """publish-waiting makes the later run the newest public build, whatever the order of the ids."""
    lab = Lab(tmp_path)
    lab.build(9, waiting=True)
    later = lab.build(10, waiting=True)
    r = lab.acquire(ids)
    assert r.returncode == 0, r.stdout + r.stderr
    assert lab.installs() == later


@pytest.mark.parametrize("waiting", [False, True], ids=["public", "waiting"])
def test_a_package_comes_from_the_release_its_url_names(tmp_path, waiting):
    """The older one is in `binaries`, the newer one in `binaries-2`; the mirror gets both."""
    lab = Lab(tmp_path)
    lab.build(5)
    newer = lab.build(6, published_at="2026-12-02T00:00:00Z", waiting=waiting, release="binaries-2")
    r = lab.acquire("6" if waiting else "")
    assert r.returncode == 0, r.stdout + r.stderr
    assert lab.installs() == newer and len(list((tmp_path / "rt" / "binmirror").glob("*.zst"))) == 2


@pytest.mark.parametrize("waiting", [None, "", " "], ids=["unset", "empty", "blank"])
def test_without_run_ids_the_lane_installs_the_public_build(tmp_path, waiting):
    lab = Lab(tmp_path)
    public = lab.build(5)
    lab.build(7, waiting=True)
    r = lab.acquire(waiting)
    assert r.returncode == 0, r.stdout + r.stderr
    assert lab.installs() == public and not [c for c in lab.gh_calls() if "waiting" in c]


def test_a_build_that_went_public_meanwhile_is_taken_from_the_public_index(tmp_path):
    """A lab job that is run again after the move finds the waiting file gone."""
    lab = Lab(tmp_path)
    moved = lab.build(7)
    r = lab.acquire("7")
    assert r.returncode == 0, r.stdout + r.stderr
    assert lab.installs() == moved


def test_a_run_with_no_build_stops_the_job_at_once(tmp_path):
    """Never the public build instead: the lane would pass for a build it did not see."""
    lab = Lab(tmp_path)
    lab.build(5)
    r = lab.acquire("7")
    assert r.returncode == 1 and "build-binary run 7 has neither a waiting file nor a public entry" in r.stdout
    assert not (tmp_path / "rt" / "binmirror.txt").exists()


@pytest.mark.parametrize("ids", ["7,8", "$(id)", "../7", "7;8", "*"])
def test_other_text_than_run_ids_is_refused_before_any_fetch(tmp_path, ids):
    lab = Lab(tmp_path)
    r = lab.acquire(ids)
    assert r.returncode == 1 and "waiting takes build-binary run ids" in r.stdout and lab.gh_calls() == []


@pytest.mark.parametrize("change", ["another run", "a second entry"])
def test_a_waiting_file_that_holds_anything_else_is_refused(tmp_path, change):
    lab = Lab(tmp_path)
    lab.build(5)
    lab.build(7, waiting=True)
    p = lab.release / "waiting-7.json"
    idx = json.loads(p.read_text())
    entry = idx["stacks"]["meshcom"][0]
    if change == "another run":
        entry["build_run"] = "77.1"
    else:
        idx["stacks"]["daemon"] = [dict(entry, build_run="9.1")]
    p.write_text(json.dumps(idx))
    r = lab.acquire("7")
    assert r.returncode == 1 and "not exactly one entry, of build-binary run 7" in r.stderr


def test_a_build_run_again_after_its_first_try_went_public_is_the_one_tested(tmp_path):
    """publish-waiting moves what the waiting file holds, so the lab takes the file first as well."""
    lab = Lab(tmp_path)
    lab.build(7)
    entry_sha = lab.build(77, waiting=True)
    p = lab.release / "waiting-77.json"
    p.write_text(p.read_text().replace('"77.1"', '"7.2"'))
    p.rename(lab.release / "waiting-7.json")
    r = lab.acquire("7")
    assert r.returncode == 0, r.stdout + r.stderr
    assert lab.installs() == entry_sha


# ---- the workflow around it ----
ACQUIRE = "Acquire the binaries the lanes install (mirror, transfer backoff)"
PROVE = "Prove the binary mirror is complete (no network)"


def _job(name):
    job = yaml.safe_load((REPO / ".github" / "workflows" / "testlab.yml").read_text())["jobs"][name]
    return job, {s.get("name"): s for s in job["steps"]}, [s.get("name") for s in job["steps"]]


@pytest.mark.parametrize("name", ["testlab", "testlab-x86", "slow-build", "release-verify", "release-verify-x86"])
def test_every_job_that_installs_binaries_gets_the_run_ids(name):
    _, steps, _ = _job(name)
    assert steps[ACQUIRE]["env"]["WAITING_RUNS"] == "${{ inputs.waiting }}"
    assert steps[ACQUIRE]["run"] == "bash .github/scripts/acquire-binaries.sh"


@pytest.mark.parametrize("name", ["release-verify", "release-verify-x86"])
def test_the_release_lane_reads_the_mirror_only_for_waiting_builds(name):
    """Its judgement covers every stack with a binary channel, so all of them are in the mirror. Without `waiting` the
    two steps do not run, BIN_MIRROR is unset, and the lane installs from the public release as a box does."""
    from lhpc.core import manifest
    job, steps, order = _job(name)
    assert set(job["env"]["BIN_STACKS"].split()) == {s.id for s in manifest.load_manifest() if s.binary is not None}
    assert order.index(ACQUIRE) < order.index(PROVE) < order.index("Release verification")
    assert steps[ACQUIRE]["if"] == steps[PROVE]["if"] == "${{ inputs.waiting }}"
    lane = "\n".join(x for x in steps["Release verification"]["run"].splitlines() if not x.lstrip().startswith("#"))
    assert 'if [ -n "${BIN_MIRROR:-}" ]; then binmirror=(-v "$BIN_MIRROR":/binmirror:ro); fi' in lane
    assert '"${binmirror[@]}"' in lane.partition("\nLANE\n")[2]
    assert "if [ -d /binmirror ]; then export LHPC_BINARY_MIRROR=/binmirror; fi" in lane.partition("\nLANE\n")[0]
