"""The WSL2 guest seam (.github/doc-run/wsl-guest.sh) as doc-run.sh calls it: argv[0] of DOC_RUN_SSH with guest.sh's
ssh options put after it (doc-run.sh "G_SSH=..."), against a fake wsl.exe that records what it was given."""
import subprocess

import pytest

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
    p, argv, _ = _g(tmp_path, ["cat", "/proc/sys/kernel/random/boot_id"])
    assert p.returncode == 0, p.stderr
    assert argv == ["-d", "Debian", "-u", "lhpc", "--cd", "~", "-e", "bash", "-c",
                    "cat /proc/sys/kernel/random/boot_id"]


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
