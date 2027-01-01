"""The testlab lane takes its transfers from copies acquired before it.

The lane's Python packages, Chromium and the Meshtastic web client's archive are acquired in a
workflow step of their own (with `backoff`), proved complete with no network, and read by the lane
with no index, through PLAYWRIGHT_BROWSERS_PATH and through LHPC_MESHTASTIC_WEB_TARBALL. On
2026-11-08 the browser lane's reset fetched the web client live and a GitHub 504 failed all 53 of
its tests (testlab 42477209850, first attempt).
"""
from __future__ import annotations

import os
import re
import subprocess
import sys

import pytest
import yaml

import repo_paths

REPO = repo_paths.REPO
WORKFLOW = (REPO / ".github" / "workflows" / "testlab.yml").read_text()
LANE_INSTALL = REPO / ".github" / "scripts" / "lab-lane-install.sh"
PIP_INSTALL = "pip install"            # the command the guards look for (or must not find)
NO_INDEX = f"{PIP_INSTALL} -q --no-index --find-links /xfer/wheels"


def _step(name: str) -> str:
    """The text of one workflow step, from its `- name:` line to the next step's."""
    m = re.search(rf"^      - name: {re.escape(name)}\n(.*?)(?=^      - name: |^  \S|\Z)",
                  WORKFLOW, re.MULTILINE | re.DOTALL)
    assert m, f"no step {name!r} in testlab.yml"
    return m.group(1)


def test_the_testlab_lane_fetches_no_package_browser_or_web_client_itself():
    lane = _step("Run the lab lanes in the image")
    assert "export PLAYWRIGHT_BROWSERS_PATH=/xfer/ms-playwright" in lane
    assert "export LHPC_MESHTASTIC_WEB_TARBALL=/xfer/meshtastic-web/web.tar" in lane
    assert ". /tmp/repo/.github/scripts/lab-lane-install.sh" in lane
    assert '-v "$PWD/xfer":/xfer:ro' in lane
    assert PIP_INSTALL not in lane and "playwright install" not in lane


def test_the_lane_install_reads_only_the_acquired_wheels():
    assert LANE_INSTALL.is_file(), "no lab-lane-install.sh: the lane installs from an index"
    installs = [ln for ln in LANE_INSTALL.read_text().splitlines() if ln.startswith(PIP_INSTALL)]
    assert len(installs) == 3 and all(NO_INDEX in ln for ln in installs), installs


def test_the_product_pip_steps_do_not_inherit_no_index():
    """The lane's no-index is on its own installs only. A pip configuration (a pip.conf in the
    lab user's HOME, which the product's command runner passes on) also reached the product's
    pip steps, and the acceptance lane's meshcore builds found no wheel (testlab 42493471891)."""
    text = LANE_INSTALL.read_text() + _step("Run the lab lanes in the image")
    for config in ("pip.conf", ".config/pip", "pip config", "PIP_", "XDG_CONFIG_HOME"):
        assert config not in text, f"the lane writes a pip configuration ({config})"


def test_the_acquisition_and_its_offline_proof_come_before_the_lane():
    names = ("Acquire the lane's Python packages, Chromium and web client (transfer backoff)",
             "Prove the lane's packages, Chromium and web client are complete (no network)",
             "Run the lab lanes in the image")
    assert all(f"      - name: {n}" in WORKFLOW for n in names)
    order = [WORKFLOW.index(f"      - name: {n}") for n in names]
    assert order == sorted(order)
    proof = _step("Prove the lane's packages, Chromium and web client are complete (no network)")
    assert "--network none" in proof and ". .github/scripts/lab-lane-install.sh" in proof
    acquire = _step("Acquire the lane's Python packages, Chromium and web client (transfer backoff)")
    assert 'echo "$web_sha  xfer/meshtastic-web/web.tar" | sha256sum -c -' in [ln.strip() for ln in acquire.splitlines()]
    assert "mirror-sources.py web-tarball" in acquire


def test_the_slow_build_lane_installs_with_no_index():
    lane = _step("Slow-target build")
    for target in ("-e .", "-e ./testlab", "pytest"):
        assert f"{NO_INDEX} {target}" in lane
    assert f"backoff {PIP_INSTALL}" not in lane


def test_the_slow_build_lane_reads_the_web_client_from_a_copy():
    """The timed Meshtastic build fetched the web client itself: a GitHub error in it failed the lane (testlab job
    142282477840). It is acquired and sha256-checked before the lane, like the build's other transfers."""
    acquire = _step("Acquire the timed operations' transfers (timed, recorded, never judged)")
    assert 'backoff curl -fsSL -H "Authorization: Bearer QQ==" -o xfer/meshtastic-web/web.tar "$web_url"' in acquire
    assert "mirror-sources.py web-tarball" in acquire
    assert 'echo "$web_sha  xfer/meshtastic-web/web.tar" | sha256sum -c -' in [ln.strip() for ln in acquire.splitlines()]
    lane = _step("Slow-target build")
    assert "export LHPC_MESHTASTIC_WEB_TARBALL=/xfer/meshtastic-web/web.tar" in [ln.strip() for ln in lane.splitlines()]
    assert '-v "$PWD/xfer":/xfer:ro' in lane


@pytest.mark.parametrize("version, place", [("8.1.1", "ghcr.io"), ("8.1.1.5-gabcdef12", "github.com/makrohard/lhpc-binaries")])
def test_the_web_tarball_is_the_scripts_own_url_and_the_manifests_pin(tmp_path, version, place):
    """A release and a commit have a place each: the lab fetches from the one that the script itself would ask."""
    sha = "5a" * 32
    (tmp_path / "scripts").mkdir()
    script = (REPO / "lhpc" / "data" / "scripts" / "meshtastic-web-assets.sh").read_text()
    (tmp_path / "scripts" / "meshtastic-web-assets.sh").write_text(script)
    manifest = tmp_path / "manifest.toml"
    manifest.write_text(re.sub(r'(meshtastic-web-assets\.sh", "[^"]+"), "[^"]+", "[0-9a-f]{64}"', rf'\1, "{version}", "{sha}"',
                               (REPO / "lhpc" / "data" / "manifest.example.toml").read_text()))
    r = subprocess.run([sys.executable, str(REPO / ".github" / "scripts" / "mirror-sources.py"), "web-tarball", str(manifest)],
                       capture_output=True, text=True, check=False)
    assert r.returncode == 0, r.stderr
    [line] = [u for u in re.findall(r'URL="([^"]+)"', script) if f"//{place}/" in u]
    assert r.stdout.split() == [line.replace("${EXPECTED}", sha), sha]


def test_mirror_sources_runs_alone_as_the_proof_steps_run_it():
    """The proof steps mount only .github/scripts, at /scripts: the script runs as
    /scripts/mirror-sources.py, one level below the root. On 2026-11-08 a module-level path
    computed from its own location (`parents[2]`) failed every verb there with an IndexError
    (testlab 42490401009). Its source runs here under that very file name."""
    src = (REPO / ".github" / "scripts" / "mirror-sources.py").read_text()
    run = ("import sys; src = sys.stdin.read(); "
           "sys.argv = ['/scripts/mirror-sources.py', 'name', 'https://github.com/x/y.git']; "
           "g = {'__name__': '__main__', '__file__': '/scripts/mirror-sources.py'}; "
           "exec(compile(src, '/scripts/mirror-sources.py', 'exec'), g)")
    r = subprocess.run([sys.executable, "-c", run], input=src, capture_output=True, text=True,
                       check=False)
    assert r.returncode == 0 and r.stdout.strip() == "github.com_x_y.git", r.stderr[-400:]


@pytest.mark.parametrize("name", ["LHPC_MESHTASTIC_WEB_TARBALL", "GRAYWOLF_BASE_URL"])
def test_a_download_scripts_local_copy_reaches_a_step_through_the_command_runner(tmp_path, name):
    """The product's command runner drops variables it does not list; the web client's and Graywolf's
    own offline input must reach it, or the lab's copy is ignored and the step fetches live."""
    probe = ("from lhpc.core.probes.backends import RealCommandRunner; "
             f"print(RealCommandRunner().run(['sh', '-c', 'echo \"[${name}]\"'],"
             " 30).stdout, end='')")
    env = {**os.environ, name: str(tmp_path / "copy")}
    out = subprocess.run([sys.executable, "-c", probe], env=env, capture_output=True, text=True,
                         timeout=60, check=False).stdout
    assert out.strip() == f"[{tmp_path / 'copy'}]"


# The x86 leg (docs/testlab.md "The x86 leg"): one step list for both testlab jobs, the stacks of each runner's
# target, and never in a release run. Asserted on the PARSED workflow (aliases resolved), by key.
_MIRROR_STEP = "Acquire the binaries the lanes install (mirror, transfer backoff)"
_VERIFY_STEP = "Prove the binary mirror is complete (no network)"


def _jobs() -> dict:
    return yaml.safe_load(WORKFLOW)["jobs"]


def _named(job: dict, name: str) -> dict:
    steps = [s for s in job["steps"] if s.get("name") == name]
    assert len(steps) == 1, f"{len(steps)} steps named {name!r}"
    return steps[0]


def test_the_x86_leg_runs_the_testlab_steps_on_an_x86_runner_outside_release_runs():
    jobs = _jobs()
    assert set(jobs) == {"testlab", "testlab-x86", "release-verify", "release-verify-x86", "slow-build",
                         "lighthouse", "lighthouse-merge"}
    arm, x86 = jobs["testlab"], jobs["testlab-x86"]
    assert (arm["runs-on"], arm["timeout-minutes"]) == ("ubuntu-24.04-arm", 120)
    assert not {"if", "continue-on-error", "strategy"} & set(arm), sorted(arm)
    assert arm["env"]["BIN_STACKS"] == "meshcom meshtastic"
    assert x86["steps"] == arm["steps"] and len(arm["steps"]) >= 10
    assert x86["runs-on"] == "ubuntu-24.04" and x86["timeout-minutes"] <= arm["timeout-minutes"]
    assert x86["continue-on-error"] is True
    assert x86["env"]["BIN_STACKS"] == arm["env"]["BIN_STACKS"]
    release = re.fullmatch(r"\$\{\{ (.+) \}\}", jobs["release-verify"]["if"])
    assert release, jobs["release-verify"]["if"]
    assert x86["if"] == "${{ !(" + release.group(1) + ") }}"
    assert [n for n, j in jobs.items() if "continue-on-error" in j] == ["testlab-x86"]
    assert [n for n, j in jobs.items() if "strategy" in j] == ["lighthouse"]      # its page shards
    assert jobs["slow-build"]["needs"] == "testlab"


def test_the_pc_check_runs_the_release_steps_on_x86_in_a_run_of_its_own():
    """The PC check is release-verify's own step list on an x86_64 runner, and only a dispatch with `pc_verify`
    runs it, in its own concurrency group: a release run (a `main` push or the release automation's
    `release_verify` dispatch) never carries it, so a red PC job cannot hold or re-run-block the Pi's release job,
    and a PC dispatch on the same ref neither cancels nor waits behind it."""
    doc = yaml.safe_load(WORKFLOW)
    jobs = doc["jobs"]
    assert "release-verify-x86" in jobs, sorted(jobs)
    pi, pc = jobs["release-verify"], jobs["release-verify-x86"]
    assert pc["steps"] == pi["steps"] and len(pi["steps"]) >= 5
    assert (pc["runs-on"], pc["timeout-minutes"]) == ("ubuntu-24.04", 90)
    assert pc["if"] == "${{ inputs.pc_verify }}"
    assert "continue-on-error" not in pc and "continue-on-error" not in pi
    pc_input = doc[True]["workflow_dispatch"]["inputs"]["pc_verify"]       # PyYAML reads the key `on` as True
    assert (pc_input["type"], pc_input["default"]) == ("boolean", False)
    assert "${{ inputs.pc_verify && '-pc' || '' }}" in doc["concurrency"]["group"]


@pytest.mark.parametrize("name, group", [
    ("ci.yml", "ci-${{ github.workflow }}-${{ github.ref }}"),
    ("testlab.yml", "testlab-${{ github.ref }}${{ inputs.pc_verify && '-pc' || '' }}")])
def test_only_a_topic_branchs_runs_share_a_group(name, group):
    """GitHub keeps one waiting run per group and drops it when the next comes: with one group per branch, a third push
    to dev dropped the second one's run. The run id outside cons/* gives each run its own group; on cons/* a newer run
    cancels the older one."""
    doc = yaml.safe_load((REPO / ".github" / "workflows" / name).read_text())
    own = "${{ !startsWith(github.ref, 'refs/heads/cons/') && format('-{0}', github.run_id) || '' }}"
    assert doc["concurrency"] == {"group": group + own,
                                  "cancel-in-progress": "${{ startsWith(github.ref, 'refs/heads/cons/') }}"}


def test_both_binary_mirror_steps_take_the_jobs_stacks():
    arm = _jobs()["testlab"]
    assert _named(arm, _MIRROR_STEP)["run"] == "bash .github/scripts/acquire-binaries.sh"
    for text in ((REPO / ".github" / "scripts" / "acquire-binaries.sh").read_text(), _named(arm, _VERIFY_STEP)["run"]):
        run = "\n".join(line.split("#", 1)[0] for line in text.splitlines())
        assert "$BIN_STACKS" in run
        assert "meshcom" not in run and "meshtastic" not in run
    verify = [line.strip() for line in _named(arm, _VERIFY_STEP)["run"].splitlines()]
    assert 'python3 /scripts/mirror-binaries.py verify /binmirror "$BIN_TARGET" $BIN_STACKS' in verify


def test_the_slow_build_lane_reads_the_binaries_from_the_same_mirror():
    """Its lab reset binary-installs the same stacks: the testlab job's two mirror steps, before the lane, and the lane
    reads them through LHPC_BINARY_MIRROR, never live (testlab 50669873748: a live index fetch that timed out for half
    an hour ran every reset out)."""
    jobs = _jobs()
    slow, arm = jobs["slow-build"], jobs["testlab"]
    assert slow["env"]["BIN_STACKS"] == arm["env"]["BIN_STACKS"]
    names = [s.get("name") for s in slow["steps"]]
    assert names.index(_MIRROR_STEP) < names.index(_VERIFY_STEP) < names.index("Slow-target build")
    for name in (_MIRROR_STEP, _VERIFY_STEP):
        assert _named(slow, name) == _named(arm, name), name
    lane = _named(slow, "Slow-target build")["run"]
    assert '-v "$BIN_MIRROR":/binmirror:ro' in lane
    assert "export LHPC_BINARY_MIRROR=/binmirror" in [line.strip() for line in lane.splitlines()]


@pytest.mark.parametrize("starts", [True, False])
def test_a_browser_that_does_not_start_ends_the_release_lane_before_its_cases(tmp_path, starts):
    """The lane's own lines, from the browser's install to pytest, with a `python` that prints the browser's path or
    fails at its start. A red lane without a case has no JUnit, so the release bot blames no stack."""
    script = next(s for s in _jobs()["release-verify"]["steps"] if s.get("name") == "Release verification")["run"]
    lane = script.split("<<'LANE'\n")[1].split("\nLANE\n")[0]
    assert lane.startswith("set -e\n")
    at = lane.index("backoff python -m playwright install chromium\n")
    assert "backoff pip install -q pytest playwright\n" in lane[:at]
    fake = tmp_path / "python"
    fake.write_text(f"""#!/bin/sh
case "$*" in
  "-m playwright install chromium") echo installed >> {tmp_path}/did;;
  -c*) {"echo /its/browser" if starts else "exit 1"};;
  "-m pytest "*) echo "cases with $SMOKE_BROWSER" >> {tmp_path}/did;;
esac
""")
    fake.chmod(0o755)
    r = subprocess.run(["bash", "-c", 'set -e\nbackoff() { "$@"; }\n' + lane[at:]], cwd=tmp_path, capture_output=True,
                       text=True, env={"PATH": f"{tmp_path}:/usr/bin:/bin"})
    assert (r.returncode == 0) is starts, r.stderr
    assert (tmp_path / "did").read_text() == "installed\n" + ("cases with /its/browser\n" if starts else "")


def test_the_release_jobs_fail_when_a_required_case_did_not_pass():
    """pytest exits 0 with skipped cases, so the step right after the lane judges the JUnit against the required list
    and fails the job unless every required case passed; no `if:` and no continue-on-error, so the job's conclusion
    is that judgement. The PC check runs the same step list (test above)."""
    steps = _jobs()["release-verify"]["steps"]
    at = [s.get("name") for s in steps].index("Release verification")
    assert steps[at + 1] == {
        "name": "Every required release case passed",
        "run": "python3 .github/scripts/release_cases_passed.py releaseevidence/junit-release.xml "
               "testlab/lhpc_testlab/data/required-release-cases.json"}


def test_each_testlab_job_uploads_its_logs_under_its_own_name():
    jobs = _jobs()
    names = set()
    for job in ("testlab", "testlab-x86", "release-verify", "release-verify-x86"):
        assert job in jobs, sorted(jobs)
        uploads = [s for s in jobs[job]["steps"] if s.get("uses", "").startswith("actions/upload-artifact@")]
        assert len(uploads) == 1, job
        assert uploads[0]["with"]["name"] == "testlab-logs-${{ github.job }}", job
        names.add(uploads[0]["with"]["name"].replace("${{ github.job }}", job))
    assert names == {"testlab-logs-testlab", "testlab-logs-testlab-x86",
                     "testlab-logs-release-verify", "testlab-logs-release-verify-x86"}     # the bot reads the third


def _mirror_step(tmp_path, machine: str, stacks: str) -> tuple[subprocess.CompletedProcess, list[list[str]]]:
    """The mirror step's own shell, as a Linux runner runs a `run:` with no `shell:` (`bash -e`), with fakes for
    uname, gh and python3. Returns the process and each fake call's argv, one word per field (tab-separated in the
    log), so a quoted "$BIN_STACKS" (one word) and its expansion (one word per stack) differ."""
    fakes = tmp_path / "bin"
    fakes.mkdir()
    log = tmp_path / "argv.log"
    for tool, body in (("uname", f'echo {machine}'), ("gh", ':'), ("python3", ':')):
        (fakes / tool).write_text(f'#!/bin/sh\n{{ printf %s {tool}; for a in "$@"; do printf "\\t%s" "$a"; done; '
                                  f'echo; }} >> "{log}"\n{body}\n')
        (fakes / tool).chmod(0o755)
    env = {"PATH": f"{fakes}:{os.environ['PATH']}", "RUNNER_TEMP": str(tmp_path / "rt"),
           "GITHUB_ENV": str(tmp_path / "github_env"), "BIN_STACKS": stacks, "HOME": str(tmp_path)}
    (tmp_path / "rt").mkdir()
    run = _named(_jobs()["testlab"], _MIRROR_STEP)["run"]
    proc = subprocess.run(["bash", "-e", "-c", run], cwd=REPO, env=env,
                          capture_output=True, text=True, timeout=60, check=False)
    calls = [line.split("\t") for line in log.read_text().splitlines()] if log.exists() else []
    return proc, calls


@pytest.mark.parametrize(("machine", "target"), [("aarch64", "aarch64-trixie"), ("x86_64", "amd64-trixie")])
def test_the_mirror_step_takes_the_target_of_the_runners_machine(tmp_path, machine, target):
    proc, _calls = _mirror_step(tmp_path, machine, "meshcom")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert f"BIN_TARGET={target}" in (tmp_path / "github_env").read_text().splitlines()


def test_the_mirror_step_stops_on_a_machine_with_no_binaries_target(tmp_path):
    proc, calls = _mirror_step(tmp_path, "riscv64", "meshcom")
    assert proc.returncode == 1
    assert "::error::STOP: no lhpc-binaries target for machine riscv64" in proc.stdout
    assert [c[0] for c in calls] == ["uname", "uname"]        # the case and its STOP line; no gh, no python3


@pytest.mark.parametrize(("machine", "stacks", "listed"), [
    ("aarch64", "meshcom meshtastic", ["aarch64-trixie", "meshcom", "meshtastic"]),   # the arm job: one word each
    ("x86_64", "meshcom", ["amd64-trixie", "meshcom"]),
])
def test_the_mirror_step_lists_only_the_jobs_stacks(tmp_path, machine, stacks, listed):
    proc, calls = _mirror_step(tmp_path, machine, stacks)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    lists = [c for c in calls if c[:3] == ["python3", ".github/scripts/mirror-binaries.py", "list"]]
    assert lists == [["python3", ".github/scripts/mirror-binaries.py", "list",
                      f"{tmp_path}/rt/binmirror/index-v3.json", *listed]]
