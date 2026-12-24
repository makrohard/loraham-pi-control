"""The WSL2 guest seam (.github/doc-run/wsl-guest.sh) as doc-run.sh calls it: argv[0] of DOC_RUN_SSH with guest.sh's
ssh options put after it (doc-run.sh "G_SSH=..."), against a fake wsl.exe that records what it was given."""
import re
import subprocess

import pytest
import yaml

import repo_paths

WRAPPER = repo_paths.REPO / ".github" / "doc-run" / "wsl-guest.sh"
GUEST = repo_paths.REPO / ".github" / "lane-b" / "guest.sh"
FAKE_WSL = """#!/usr/bin/env bash
printf '%s\\n' "$@" > "$FAKE_DIR/argv"
cat > "$FAKE_DIR/stdin"
exit "$(cat "$FAKE_DIR/rc")"
"""


def _g(tmp_path, words, *, stdin="", rc=0, distro=None):
    """`g <words>` with G_SSH built as doc-run.sh builds it from DOC_RUN_SSH=<the wrapper>; returns (process, argv
    the fake wsl.exe got, its stdin)."""
    (tmp_path / "bin").mkdir()
    fake = tmp_path / "bin" / "wsl.exe"
    fake.write_text(FAKE_WSL)
    fake.chmod(0o755)
    (tmp_path / "rc").write_text(f"{rc}\n")
    script = f"""set -euo pipefail
WORK={tmp_path}; EV={tmp_path}; . {GUEST}
read -r -a G_SSH <<< "{WRAPPER}"   # G_SSH as doc-run.sh:75-77 builds it
G_SSH=("${{G_SSH[0]}}" "${{SSH_ALIVE[@]}}" "${{G_SSH[@]:1}}")
g "$@"
"""
    env = {"PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin", "FAKE_DIR": str(tmp_path)}
    if distro:
        env["WSL_GUEST_DISTRO"] = distro
    p = subprocess.run(["bash", "-c", script, "g", *words], input=stdin, capture_output=True, text=True, env=env,
                       timeout=60, check=False)
    argv = (tmp_path / "argv").read_text().splitlines() if (tmp_path / "argv").exists() else None
    got = (tmp_path / "stdin").read_text() if (tmp_path / "stdin").exists() else None
    return p, argv, got


def test_the_ssh_options_are_dropped_and_the_words_run_joined_as_ssh_runs_them(tmp_path):
    p, argv, _ = _g(tmp_path, ["cat", "/proc/sys/kernel/random/boot_id", "/proc/1/stat"])
    assert p.returncode == 0, p.stderr
    assert argv == ["-d", "Debian", "-u", "lhpc", "--cd", "~", "-e", "bash", "-c",
                    "cat /proc/sys/kernel/random/boot_id /proc/1/stat"]


def test_a_guest_side_dollar_reaches_the_guest_verbatim(tmp_path):
    _, argv, _ = _g(tmp_path, ['printf %s "$HOME"'])                           # doc-run.sh's staging-home call
    assert argv[-3:] == ["bash", "-c", 'printf %s "$HOME"']
    assert argv[-4] == "-e"                                                    # no default shell parses it first


def test_one_quoted_command_stays_one_command(tmp_path):
    _, argv, _ = _g(tmp_path, ['mkdir -p doc-run && cat > doc-run/001.sh'])
    assert argv[-1] == "mkdir -p doc-run && cat > doc-run/001.sh"


def test_stdin_reaches_the_guest(tmp_path):
    _, _, got = _g(tmp_path, ["tar -xf - -C doc-run/mirrors"], stdin="tar bytes\n")
    assert got == "tar bytes\n"


@pytest.mark.parametrize("rc", [1, 75, 255])
def test_the_guest_commands_status_is_the_seams_status(tmp_path, rc):
    p, _, _ = _g(tmp_path, ["false"], rc=rc)
    assert p.returncode == rc


def test_the_distro_is_the_named_one(tmp_path):
    _, argv, _ = _g(tmp_path, ["true"], distro="Debian-13")
    assert argv[:2] == ["-d", "Debian-13"]


def test_no_command_words_is_a_usage_error_and_reaches_no_guest(tmp_path):
    p, argv, _ = _g(tmp_path, [])
    assert p.returncode == 2 and "usage" in p.stderr
    assert argv is None


# ---- the workflow: every step bounded, so the result line survives a hung stage (G2 391 B1, N2, N3) ----------------------

WORKFLOW = repo_paths.REPO / ".github" / "workflows" / "wsl2-probe.yml"


def _job():
    return yaml.safe_load(WORKFLOW.read_text())["jobs"]["probe"]


def _step(key, value):
    return next(s for s in _job()["steps"] if s.get(key) == value)


def test_every_step_has_its_own_bound_and_all_fit_in_the_jobs():
    job = _job()
    bounds = [s.get("timeout-minutes") for s in job["steps"]]
    assert all(isinstance(b, int) and b > 0 for b in bounds), bounds
    assert sum(bounds) <= job["timeout-minutes"], (sum(bounds), job["timeout-minutes"])


def test_the_result_line_names_each_stage_with_that_stages_own_bound():
    by_id = {s["id"]: s["timeout-minutes"] for s in _job()["steps"] if "id" in s}
    stages = re.findall(r"(\w+):(\d+):(\$\{\{ [^}]+ \}\})", _step("name", "The result line")["env"]["STAGES"])
    assert [(n, int(b)) for n, b, _ in stages] == [("wsl", by_id["wsl"]), ("systemd", by_id["sysd"]), ("page", by_id["page"])]
    assert [o for _, _, o in stages] == ["${{ steps.wsl.outcome }}", "${{ steps.sysd.outcome }}", "${{ steps.page.outcome }}"]


def test_the_host_id_stays_out_of_the_uploaded_evidence():
    page = _step("id", "page")["run"]
    assert 'hid=$(cygpath -u "$RUNNER_TEMP")/host-id' in page and 'DOC_RUN_HOST_ID="$hid"' in page
    assert "$EV/host-id" not in page


def test_the_probe_runs_on_the_events_of_the_pc_install_test():
    def on(name):                                        # PyYAML reads the key `on` as True
        wf = yaml.safe_load((WORKFLOW.parent / name).read_text())
        return wf.get(True, wf.get("on"))
    probe, pc = on("wsl2-probe.yml"), on("install-pc.yml")
    assert set(probe) == set(pc) and probe["push"] == pc["push"], (probe, pc)


# ---- the checkout on NTFS: sysfs fixture paths hold ':' (run 46568564587 died at checkout, no block ran) -----------

FIXTURE_COLON_PATH = "tests/data/usb_sysfs/meshstick/bus/usb/devices/1-1.3:1.0/bInterfaceClass"


def _ntfs_invalid(path):
    """A path Windows cannot write: a reserved character, a part ending in '.' or ' ', or a device name."""
    return any(re.search(r'[<>:"|?*\\]', part) or part.endswith((".", " "))
               or re.fullmatch(r"(?i)(con|prn|aux|nul|com\d|lpt\d)(\..*)?", part) for part in path.split("/"))


@pytest.mark.parametrize("path, want", [
    ("1-1.3:1.0/x", True), ("a/aux.txt", True), ("a/b. /c", True), ("docs/install-pc.md", False),
])
def test_ntfs_invalid_names_what_windows_cannot_write(path, want):
    assert bool(_ntfs_invalid(path)) is want


def test_the_checkout_settings_keep_ntfs_invalid_paths_off_disk():
    # red-before (aff87f50): no `with` on the checkout step, the settings step without protectNTFS
    checkout = next(s for s in _job()["steps"] if s.get("uses", "").startswith("actions/checkout@"))
    assert checkout["with"] == {"sparse-checkout": "/*\n!/tests/\n", "sparse-checkout-cone-mode": False}
    assert _step("name", "Git settings for the checkout")["run"] == (
        "git config --global core.autocrlf false\ngit config --global core.protectNTFS false\n")


@pytest.mark.needs_git_checkout
def test_every_ntfs_invalid_path_lies_under_the_skipped_tests_tree():
    tracked = subprocess.run(["git", "-C", str(repo_paths.REPO), "ls-files", "-z"], capture_output=True, text=True,
                             check=True).stdout.split("\0")
    flagged = {p for p in tracked if p and _ntfs_invalid(p)}
    assert FIXTURE_COLON_PATH in flagged
    outside = {p for p in flagged if not p.startswith("tests/")}
    assert outside == set()


@pytest.mark.parametrize("stages, want", [
    ("wsl:25:success systemd:15:failure page:55:skipped",
     "WSL2-PROBE RESULT: stage systemd ended failure (failed, or timed out after its bound of 15 min)"),
    ("wsl:25:success systemd:15:success page:55:cancelled",
     "WSL2-PROBE RESULT: stage page ended cancelled (failed, or timed out after its bound of 55 min)"),
    ("wsl:25:success systemd:15:success page:55:success",
     "WSL2-PROBE RESULT: WSL2 kernel k-WSL2, Debian VERSION_ID 13, systemd running; doc-run 001-005: no verdict ; no block ran"),
], ids=["systemd-hung", "page-hung", "all-ran"])
def test_the_result_line_names_a_stage_that_ended_before_its_own_line(tmp_path, stages, want):
    # red-before (19957bbd): a hung stage gave "doc-run 001-005: no verdict", the stage unnamed
    ev, summary = tmp_path / "ev", tmp_path / "summary"
    env = {"PATH": "/usr/bin:/bin", "EV": str(ev), "GITHUB_STEP_SUMMARY": str(summary), "STAGES": stages,
           "KERNEL": "k-WSL2", "VER": "13", "STATE": "running"}
    r = subprocess.run(["bash", "-c", _step("name", "The result line")["run"]], env=env, capture_output=True, text=True,
                       timeout=30, check=False)
    assert r.returncode == 0, r.stderr
    assert (ev / "result.txt").read_text() == want + "\n" == summary.read_text()


def test_a_stage_that_wrote_its_own_result_line_keeps_it(tmp_path):
    # G2 391 fold read F2: the page step writes "no python3 on the driver" and exits 1 (outcome failure); the result
    # step keeps that line and adds nothing to the summary (without the guard it was "stage page ended failure ...")
    ev, summary = tmp_path / "ev", tmp_path / "summary"
    ev.mkdir(); own = "WSL2-PROBE RESULT: no python3 on the driver\n"
    (ev / "result.txt").write_text(own); summary.write_text("")
    env = {"PATH": "/usr/bin:/bin", "EV": str(ev), "GITHUB_STEP_SUMMARY": str(summary),
           "STAGES": "wsl:25:success systemd:15:success page:55:failure", "KERNEL": "k-WSL2", "VER": "13", "STATE": "running"}
    r = subprocess.run(["bash", "-c", _step("name", "The result line")["run"]], env=env, capture_output=True, text=True,
                       timeout=30, check=False)
    assert r.returncode == 0, r.stderr
    assert (ev / "result.txt").read_text() == own and summary.read_text() == ""


@pytest.mark.parametrize("verdict, red", [
    ("DOC-RUN-OK blocks=5\nrc=0\n", False), ("DOC-RUN-FAILED block=005 (not up within 1200s)\nrc=1\n", True),
    ("EXTERNAL-UNAVAILABLE what=doc-run-stage-apt\nrc=75\n", True), ("", True),
], ids=["passed", "a-block-failed", "a-download-ran-out", "no-verdict"])
def test_the_probe_is_red_unless_the_page_passed(tmp_path, verdict, red):
    # after the upload, so that a red run keeps its evidence
    *_, upload, last = _job()["steps"]
    assert upload["uses"].startswith("actions/upload-artifact@") and last["if"] == "steps.page.outcome == 'success'"
    (tmp_path / "verdict.txt").write_text(verdict)
    (tmp_path / "result.txt").write_text("the result line\n")
    r = subprocess.run(["bash", "-e", "-c", last["run"]], env={"PATH": "/usr/bin:/bin", "EV": str(tmp_path)},
                       capture_output=True, text=True, timeout=30, check=False)
    assert (r.returncode != 0) is red and r.stdout == "the result line\n", r.stderr


def test_a_driver_without_python3_ends_in_its_own_result_line():
    assert ('python3 --version | tee -a "$EV/runner.txt" || {\n'
            '  echo "WSL2-PROBE RESULT: no python3 on the driver" | tee "$EV/result.txt" >> "$GITHUB_STEP_SUMMARY"; exit 1; }'
            ) in _step("id", "page")["run"]
