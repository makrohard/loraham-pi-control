"""The `slow-build` job's JUnit gate, run as the job runs it.

pytest exits 0 when every case skips, so the job's own gate decides whether a run measured
anything. It is a heredoc inside `.github/workflows/testlab.yml`; this extracts that exact text
and runs it over synthetic JUnit files and baselines.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

import repo_paths

WORKFLOW = repo_paths.REPO / ".github" / "workflows" / "testlab.yml"
ROOT = repo_paths.REPO
PROBE = r"lhpc-ci-0-0-disk-\d+"          # the disk probe's container: this run's prefix (no run id here: 0-0)
PROBE_GLOB = "lhpc-ci-0-0-disk-*"
STACKS = ("kiss", "chat")
MEASURED = ('[[measured]]\ncomponent = "c"\nop = "clone"\nseconds = 1\nkey = "pin:x"\n'
            'source = "zero2w"\nhost = "h"\nlhpc = "v0.11.0 (abc1234)"\ndate = 2026-10-01\n'
            'evidence = "e"\n')
BOOT = "bootstrap: no row A yet — 2 operations unmeasured: a build, b clone"


def _gate() -> str:
    text = WORKFLOW.read_text()
    m = re.search(r"^( *)python3 - slowevidence/junit-slow-build\.xml \S+ <<'PY'\n(.*?)^\1PY$",
                  text, re.M | re.S)
    assert m, "the slow-build JUnit gate heredoc is gone from testlab.yml"
    return textwrap.dedent(m.group(2))


def _case(name: str, state: str = "passed", msg: str = "") -> str:
    inner = {"passed": "", "skipped": f'<skipped type="pytest.skip" message="{msg}"/>',
             "failure": '<failure message="boom"/>'}[state]
    return f'<testcase classname="t" name="{name}">{inner}</testcase>'


def _run(tmp_path: Path, cases: list[str], baseline: str) -> subprocess.CompletedProcess:
    junit, base = tmp_path / "junit.xml", tmp_path / "baseline.toml"
    junit.write_text(f'<testsuites><testsuite name="pytest">{"".join(cases)}'
                     "</testsuite></testsuites>")
    base.write_text(baseline)
    return subprocess.run([sys.executable, "-", str(junit), str(base)], input=_gate(),
                          capture_output=True, text=True, check=False)


def _row_c(state: str = "passed", msg: str = "") -> list[str]:
    return ([_case("test_slow_build_env", state, msg)]
            + [_case(f"test_slow_build_stack[{s}]", state, msg) for s in STACKS]
            + [_case("test_slow_build_selfupdate", state, msg),
               _case("test_slow_build_selfupdate_cut_from_0138", state, msg)])


def _judging(state: str = "passed", msg: str = "") -> list[str]:
    return [_case("test_slow_build_calibrated", state, msg),
            _case("test_slow_build_budget", state, msg)]


def test_an_all_skipped_run_is_refused_even_while_bootstrapping(tmp_path):
    r = _run(tmp_path, _row_c("skipped", BOOT) + _judging("skipped", BOOT), "")
    assert r.returncode == 1 and "test_slow_build_env (skipped)" in r.stdout, r.stdout


def test_bootstrap_skips_with_passed_row_c_are_accepted(tmp_path):
    r = _run(tmp_path, _row_c() + _judging("skipped", BOOT), "[excluded]\n")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "::warning::bootstrap" in r.stdout


def test_a_bootstrap_skip_is_refused_once_one_entry_is_measured(tmp_path):
    r = _run(tmp_path, _row_c() + _judging("skipped", BOOT), MEASURED)
    assert r.returncode == 1, r.stdout
    assert "test_slow_build_calibrated (skipped)" in r.stdout
    assert "test_slow_build_budget (skipped)" in r.stdout


def test_bootstrap_accepts_only_its_own_skip_reason(tmp_path):
    r = _run(tmp_path, _row_c() + _judging("skipped", "slow-build lane is opt-in"), "")
    assert r.returncode == 1 and "test_slow_build_budget (skipped)" in r.stdout, r.stdout


def test_a_failed_or_missing_row_c_case_is_refused(tmp_path):
    failed = _row_c()
    failed[1] = _case("test_slow_build_stack[kiss]", "failure")
    r = _run(tmp_path, failed + _judging("skipped", BOOT), "")
    assert r.returncode == 1 and "test_slow_build_stack[kiss] (failure)" in r.stdout, r.stdout
    r = _run(tmp_path, _row_c()[:1] + _judging(), MEASURED)
    assert r.returncode == 1 and "test_slow_build_stack[*] (missing)" in r.stdout, r.stdout


def test_the_cut_update_from_0138_is_a_required_case(tmp_path):
    """The proof of the "Upgrading from 0.13.x" step is a row-C case like the rest: missing, it
    fails the job instead of passing unseen."""
    r = _run(tmp_path, _row_c()[:-1] + _judging(), MEASURED)
    assert r.returncode == 1 and "test_slow_build_selfupdate_cut_from_0138 (missing)" in r.stdout, r.stdout


def test_a_fully_passed_run_is_accepted(tmp_path):
    r = _run(tmp_path, _row_c() + _judging(), MEASURED)
    assert r.returncode == 0 and "::warning::" not in r.stdout, r.stdout + r.stderr


# ---- the throttle (Correction 7): at least as slow as the Zero on every axis -----------------

def _job_env() -> dict[str, str]:
    text = WORKFLOW.read_text()
    job = text[text.index("\n  slow-build:\n"):]
    block = re.search(r"^    env:\n(.*?)^    steps:", job, re.MULTILINE | re.DOTALL)
    assert block, "the slow-build job has no env block"
    return dict(re.findall(r'^      (SLOW_\w+): "([^"]*)"', block.group(1), re.MULTILINE))


def test_the_throttle_is_named_and_reaches_the_container_and_the_lane():
    """Every axis is named, applied by `docker run` and handed to the lane, whose
    `test_slow_build_env` proves each one is in force (cpu.max, memory.max, io.max). The CPU quota
    is sized per run (F13) by a step before the lane; the other axes are the job's constants."""
    env = _job_env()
    assert set(env) == {"SLOW_MEM", "SLOW_SWAP", "SLOW_WRITE_IOPS", "SLOW_READ_IOPS"}, env
    text = WORKFLOW.read_text()
    job = text[text.index("\n  slow-build:\n"):]
    sizing = job.index('python3 testlab/slowbuild/cpu_quota.py --image "$IMG" --name "${LHPC_CI_PREFIX}quota-$$" >> "$GITHUB_ENV"\n')
    assert job.index('echo "IMG=$IMG" >> "$GITHUB_ENV"') < sizing < job.index("- name: Slow-target build")
    run = job[job.index("crun --user root \\\n            --cpus="):job.index("test -s slowevidence")]
    for flag in ('--cpus="$SLOW_CPUS"', '--memory="$SLOW_MEM"', '--memory-swap="$SLOW_SWAP"',
                 "$SLOW_IO_FLAGS", "-e SLOW_CPUS -e SLOW_MEM -e SLOW_WRITE_IOPS -e SLOW_READ_IOPS",
                 "-e SLOW_IO_ROOT_DISK",
                 "SLOW_WRITE_IOPS=$SLOW_WRITE_IOPS SLOW_READ_IOPS=$SLOW_READ_IOPS",
                 "SLOW_IO_ROOT_DISK=$SLOW_IO_ROOT_DISK"):
        assert flag in run, flag
    assert '--device-write-iops $d:$SLOW_WRITE_IOPS --device-read-iops $d:$SLOW_READ_IOPS' in text
    assert 'echo "SLOW_IO_FLAGS=$flags" >> "$GITHUB_ENV"' in text
    assert 'echo "SLOW_IO_ROOT_DISK=' in text


def test_the_cpu_quota_is_below_the_zero_breakeven():
    """Row C at 0.5 CPUs took 57.8 s on the cpu part, the Zero 99.7 s (testlab run 37148794385,
    row A 2026-10-03); the part is CPU-time bound, so the Zero's quota is 0.5 x 57.8 / 99.7. A
    quota above it is a container faster than the Zero by construction. The per-run quota never
    exceeds its ceiling (testlab/tests/unit/test_slow_build_cpu_quota.py), which stays below."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "cpu_quota", repo_paths.REPO / "testlab" / "slowbuild" / "cpu_quota.py")
    cpu_quota = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cpu_quota)
    assert 0 < cpu_quota.CEILING <= 0.5 * 57.8 / 99.7
    assert int(_job_env()["SLOW_WRITE_IOPS"]) <= 134    # the Zero's 65536 synced files / 489.8 s


# ---- the disks to throttle (Correction 8): a required disk resolves, or nothing is measured ----

def _resolve_step() -> str:
    text = WORKFLOW.read_text()
    m = re.search(r"^( *)- name: Resolve the disks to throttle\n\1  run: \|\n(.*?)\n\n",
                  text, re.M | re.S)
    assert m, "the slow-build job's disk-resolving step is gone from testlab.yml"
    return textwrap.dedent(m.group(2))


def _mountinfo(upper: str | None) -> str:
    """The lab container's root line in /proc/self/mountinfo: an overlay with `upper`, or (None)
    a root that is not an overlay."""
    if upper is None:
        return "1313 1134 254:1 / / rw,relatime - ext4 /dev/vda1 rw\n"
    return (f"1313 1134 0:104 / / rw,relatime - overlay overlay rw,lowerdir=/l1:/l2,"
            f"upperdir={upper},workdir=/w\n")


def _resolve(tmp_path: Path, storage: str, upper: str | None, vanish: bool = False,
             run_d_rc: int = 0):
    """The step, as the runner runs it (`bash -e`), with a stub `docker` naming `storage` and
    reporting the container root `_mountinfo(upper)`, and a pass-through `sudo`. With `vanish`,
    the upperdir is deleted when its container goes, as Docker deletes it: at the exit of a
    `run --rm`, or at `rm -f` of a detached container. Every docker call is logged to
    `tmp_path/docker.log`. `run_d_rc` is the exit status of `run -d`, which prints its id
    either way. The probe's container is this run's name (`PROBE`): exec and rm take nothing else."""
    stub = tmp_path / "bin"
    stub.mkdir()
    (tmp_path / "mountinfo").write_text(_mountinfo(upper))
    mountinfo, log = tmp_path / "mountinfo", tmp_path / "docker.log"
    gone = f"rm -rf '{upper}'" if vanish else ":"
    (stub / "docker").write_text(
        f'#!/bin/sh\necho "$*" >> {log}\ncase $1 in\n'
        f"info) case $* in *DockerRootDir*) echo {storage} ;; *) exit 9 ;; esac ;;\n"
        f'run) case " $* " in *" -d "*) echo cid0; exit {run_d_rc} ;; *) cat {mountinfo}; {gone} ;; esac ;;\n'
        f'exec) case $2 in {PROBE_GLOB}) cat {mountinfo} ;; *) exit 9 ;; esac ;;\n'
        f'rm) case "$2 $3" in "-f "{PROBE_GLOB}) {gone} ;; *) exit 9 ;; esac ;;\n'
        "*) exit 9 ;;\nesac\n")
    (stub / "sudo").write_text('#!/bin/sh\n[ "$1" = -n ] && shift\nexec "$@"\n')
    for f in ("docker", "sudo"):
        (stub / f).chmod(0o755)
    env_file = tmp_path / "github_env"
    env_file.write_text("")
    env = {"PATH": f"{stub}:/usr/bin:/bin:/usr/sbin:/sbin", "GITHUB_ENV": str(env_file),
           "IMG": "lhpc-testlab:ci", "SLOW_WRITE_IOPS": "120", "SLOW_READ_IOPS": "1200"}
    r = subprocess.run(["bash", "-e", "-c", _resolve_step()], env=env, capture_output=True,
                       text=True, check=False, cwd=ROOT)       # it sources .github/scripts/containers.sh
    return r, env_file.read_text()


def _tools():
    if not all(Path(p).exists() for p in ("/usr/bin/findmnt", "/usr/bin/lsblk", "/proc/swaps")):
        pytest.skip("findmnt / lsblk / /proc/swaps are not available here")


def _major_minor(path: Path) -> str | None:
    """The MAJ:MIN of `path`'s filesystem when it is a block device here, else None."""
    probe = subprocess.run(["findmnt", "-n", "-o", "MAJ:MIN", "--target", str(path)],
                           capture_output=True, text=True, check=False).stdout.split()
    return probe[0] if probe and Path(f"/sys/dev/block/{probe[0]}").exists() else None


def _on_disk(tmp_path: Path) -> Path:
    """A directory whose filesystem is a block device here: the test's own, the root's or /boot's
    (a tmpfs or btrfs has an anonymous MAJ:MIN)."""
    for d in (tmp_path, Path("/"), Path("/boot")):
        if _major_minor(d):
            return d
    pytest.skip("no directory on a block device here")


@pytest.mark.parametrize("storage", ["no/such/storage", "/proc"])   # missing; no block device
def test_an_unresolvable_required_disk_stops_the_job_before_any_measurement(tmp_path, storage):
    """Correction 8, finding 2: Docker's storage on no resolvable disk was skipped (`return 0`)
    and the job ran unthrottled on the other disks. Now it stops, naming the path, and hands the
    measuring step no throttle to run with."""
    _tools()
    storage = str(tmp_path / storage)
    r, env = _resolve(tmp_path, storage, str(_on_disk(tmp_path)))
    assert r.returncode == 1, r.stdout + r.stderr
    assert (f"::error::STOP: backing device of {storage} could not be "
            "resolved — the throttle cannot be applied") in r.stdout, r.stdout
    assert "SLOW_IO_FLAGS" not in env and "SLOW_IO_ROOT_DISK" not in env
    assert re.search(rf"(?m)^rm -f {PROBE}$", (tmp_path / "docker.log").read_text())   # removed on the way out


def test_disk_of_fails_loudly_on_an_unresolvable_path(tmp_path):
    _tools()
    fn = re.search(r"^disk_of\(\) \{\n.*?^\}\n", _resolve_step(), re.M | re.S)
    assert fn, "disk_of() is gone from the step"
    r = subprocess.run(["bash", "-c", fn.group(0) + 'disk_of "$1"', "-", str(tmp_path / "x")],
                       capture_output=True, text=True, check=False)
    assert r.returncode == 1 and r.stdout == "", r.stdout
    assert f"backing device of {tmp_path}/x could not be resolved" in r.stderr, r.stderr


def test_a_resolvable_storage_disk_is_throttled_and_named_to_the_lane(tmp_path):
    _tools()
    disk = _on_disk(tmp_path)
    r, env = _resolve(tmp_path, str(disk), str(disk))
    assert r.returncode == 0, r.stdout + r.stderr
    flags = re.search(r"^SLOW_IO_FLAGS=(.*)$", env, re.M).group(1)
    root = re.search(r"^SLOW_IO_ROOT_DISK=(\d+:\d+)$", env, re.M)
    assert root, env
    disk = re.search(r"--device-write-iops (/dev/\S+):120 --device-read-iops \1:1200", flags)
    assert disk, flags


def test_the_writable_layer_is_the_upperdir_the_container_reports(tmp_path):
    """Correction 9: the writable layer's disk is measured from a lab container's own root mount
    (the overlay's upperdir), never derived from the storage driver's name. A reported upperdir
    on no resolvable disk stops the job, although Docker's storage resolves; one that resolves is
    the disk named to the lane."""
    _tools()
    disk = _on_disk(tmp_path)
    upper = str(tmp_path / "no" / "such" / "upper")
    r, env = _resolve(tmp_path, str(disk), upper)
    assert r.returncode == 1, r.stdout + r.stderr
    assert (f"::error::STOP: backing device of {upper} could not be resolved — the throttle "
            "cannot be applied") in r.stdout, r.stdout
    assert "SLOW_IO_FLAGS" not in env and "SLOW_IO_ROOT_DISK" not in env


def test_the_lane_is_named_the_disk_of_the_reported_upperdir(tmp_path):
    _tools()
    disk = _on_disk(tmp_path)
    r, env = _resolve(tmp_path, str(disk), str(disk))
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"writable layer (measured): {disk}" in r.stdout, r.stdout
    whole = Path(os.path.realpath(f"/sys/dev/block/{_major_minor(disk)}"))
    whole = whole.parent if (whole / "partition").exists() else whole
    named = re.search(r"^SLOW_IO_ROOT_DISK=(.*)$", env, re.M).group(1)
    assert named == (whole / "dev").read_text().strip(), (named, whole)


def test_a_container_root_that_is_not_an_overlay_stops_the_job(tmp_path):
    """No upperdir, no measurement: the job stops instead of guessing the layer's disk."""
    _tools()
    disk = _on_disk(tmp_path)
    r, env = _resolve(tmp_path, str(disk), None)
    assert r.returncode == 1, r.stdout + r.stderr
    assert ("::error::STOP: the lab container's root is not an overlay with an upperdir — its "
            "writable layer's disk cannot be measured") in r.stdout, r.stdout
    assert "SLOW_IO_FLAGS" not in env and "SLOW_IO_ROOT_DISK" not in env
    assert re.search(rf"(?m)^rm -f {PROBE}$", (tmp_path / "docker.log").read_text())   # removed on the way out


def test_the_upperdir_is_resolved_while_its_container_lives(tmp_path):
    """Correction 10: the upperdir exists only while its container does, and findmnt resolves
    no missing path. Correction 9 read it from a `docker run --rm` that had already exited, so
    every real run stopped; the job now keeps the container alive until the required disks have
    resolved, then removes it."""
    _tools()
    if not _major_minor(tmp_path):
        pytest.skip("the test's directory is not on a block device here")
    upper = tmp_path / "overlay2" / "id0" / "diff"
    upper.mkdir(parents=True)
    r, env = _resolve(tmp_path, str(tmp_path), str(upper), vanish=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"writable layer (measured): {upper}" in r.stdout, r.stdout
    assert re.search(r"^SLOW_IO_ROOT_DISK=\d+:\d+$", env, re.M), env
    log = (tmp_path / "docker.log").read_text().splitlines()
    name = log[1].split(" ")[3]
    assert re.fullmatch(PROBE, name) and log[1].split(" ") == ["run", "-d", "--name", name, "lhpc-testlab:ci", "sleep", "300"], log
    assert log[-1] == f"rm -f {name}", log
    assert not upper.exists()       # the stub deleted it with its container, as Docker does


def test_a_probe_container_that_fails_to_start_is_still_removed(tmp_path):
    """Correction 11: `docker run -d` can create a container, print its id and exit non-zero.
    The step owns the container's name before the call (lhpc_start), so the job stops naming the
    failure and the container is removed by that name."""
    _tools()
    disk = _on_disk(tmp_path)
    r, env = _resolve(tmp_path, str(disk), str(disk), run_d_rc=125)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "::error::STOP: the probe container did not start (docker run rc 125)" in r.stdout, r.stdout
    assert "SLOW_IO_FLAGS" not in env and "SLOW_IO_ROOT_DISK" not in env
    log = (tmp_path / "docker.log").read_text().splitlines()
    assert re.fullmatch(f"rm -f {PROBE}", log[-1]), log


# ---- the lane's container: what it copies, and what a failed lane prints ----------------------

def _container_script() -> str:
    """The `bash -lc` script the Slow-target build step runs inside the throttled container."""
    text = WORKFLOW.read_text()
    step = text[text.index("- name: Slow-target build\n"):]
    m = re.search(r'"\$IMG" bash -lc \'\n(.*?)\n *\'\n', step, re.S)
    assert m, "the slow-target build step's container script is gone from testlab.yml"
    return textwrap.dedent(m.group(1))


def _run_container_script(tmp_path: Path, su_rc: int, peak: bool = True,
                          unreadable: str | None = None) -> tuple[subprocess.CompletedProcess, Path]:
    """Run that script with its container paths moved under tmp_path; `su` and `chown` are stubs
    (no lab user here), the cgroup files are a fake with one OOM kill counted (memory.peak only
    with `peak`). `unreadable` names a checkout directory the copy cannot read."""
    src, tmp, out, cg, bin_ = (tmp_path / d for d in ("repo", "tmp", "out", "cgroup", "bin"))
    for d in (tmp, out, cg, bin_):
        d.mkdir()
    for f in ("lhpc/__init__.py", ".git/HEAD", "lane.sh", "srcmirror/x.git/objects/pack/p.pack",
              "xfer/wheels/w.whl", "slowevidence/transfers.toml"):
        (src / f).parent.mkdir(parents=True, exist_ok=True)
        (src / f).write_text("x\n")
    (cg / "memory.events").write_text("oom 1\noom_kill 1\n")
    if peak:
        (cg / "memory.peak").write_text("436207616\n")
    (bin_ / "su").write_text(f"#!/bin/sh\nprintf '%s\\n' \"$@\" > {tmp_path}/su.log\nexit {su_rc}\n")
    (bin_ / "chown").write_text("#!/bin/sh\nexit 0\n")
    for f in ("su", "chown"):
        (bin_ / f).chmod(0o755)
    paths = {"/tmp/": f"{tmp}/", "/repo": str(src), "/out": str(out), "/sys/fs/cgroup/": f"{cg}/"}
    script = re.sub(r"/tmp/|/repo\b|/out\b|/sys/fs/cgroup/", lambda m: paths[m.group(0)],
                    _container_script())
    env = {"PATH": f"{bin_}:{os.environ['PATH']}", "HOME": str(tmp_path)}
    if unreadable:
        (src / unreadable).chmod(0)
    try:
        r = subprocess.run(["bash", "--noprofile", "--norc", "-c", script], env=env,
                           capture_output=True, text=True, timeout=60)
    finally:                        # every copy of the entry keeps its mode: pytest must clean them
        for d in tmp_path.rglob("*") if unreadable else ():
            if d.is_dir():
                d.chmod(0o755)
    return r, tmp / "repo"


def test_the_lane_gets_the_checkout_without_the_mounted_transfers(tmp_path):
    """srcmirror/ and xfer/ (hundreds of MB) are mounted at /srcmirror and /xfer; copied as well,
    their page cache is charged to the 416m container before the lane starts. The lane gets the
    checkout only."""
    r, copy = _run_container_script(tmp_path, su_rc=0)
    assert r.returncode == 0, r.stdout + r.stderr
    assert (copy / "lhpc" / "__init__.py").is_file() and (copy / ".git" / "HEAD").is_file()
    for d in ("srcmirror", "xfer", "slowevidence"):
        assert not (copy / d).exists(), d
    user, flag, cmd = (tmp_path / "su.log").read_text().splitlines()
    assert (user, flag, cmd.split()[-1]) == ("lhpclab", "-c", str(tmp_path / "tmp" / "lane.sh"))
    assert "oom_kill" not in r.stdout + r.stderr


def test_a_failed_lane_prints_the_memory_counters_and_keeps_its_status(tmp_path):
    """A lane killed by a signal leaves no trace in its own output; the container's memory.events
    (oom_kill among them) does, and the lane's status stays the step's."""
    r, _ = _run_container_script(tmp_path, su_rc=137)
    assert r.returncode == 137, r.stdout + r.stderr
    assert "oom_kill 1\n" in r.stdout and "436207616\n" in r.stdout, r.stdout


def test_a_missing_counter_file_keeps_the_lane_status(tmp_path):
    """A kernel without memory.peak still prints memory.events, and the step keeps the lane's 137."""
    r, _ = _run_container_script(tmp_path, su_rc=137, peak=False)
    assert r.returncode == 137, r.stdout + r.stderr
    assert "oom_kill 1\n" in r.stdout, r.stdout


@pytest.mark.needs_nonroot
def test_a_partial_copy_stops_the_step_before_the_lane(tmp_path):
    """tar exits 2 on an unreadable entry while the extracting tar still exits 0: under pipefail
    the step stops there, and the lane never starts on a partial checkout."""
    r, _ = _run_container_script(tmp_path, su_rc=0, unreadable="lhpc")
    assert r.returncode != 0, r.stdout + r.stderr
    assert not (tmp_path / "su.log").exists()
