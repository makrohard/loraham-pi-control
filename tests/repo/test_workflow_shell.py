"""Every shell block in a workflow must actually parse.

A comment inside the release lane's `docker run … bash -lc '…'` once contained an apostrophe.
It ended the single-quoted string, and the job died in sixty seconds with "unexpected EOF while
looking for matching quote" — after building the lab image, before running a single test. Nothing
caught it, because a workflow's shell is never parsed until the runner runs it.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import textwrap
from collections import Counter

import pytest
import yaml

import repo_paths

WORKFLOWS = repo_paths.WORKFLOWS


def _run_blocks(text: str):
    """(line number, script) for every `run:`, a block by its indentation or a one-line command. No YAML
    parser: the messages name the line, which a parsed file no longer has."""
    lines, out = text.splitlines(), []
    for i, line in enumerate(lines):
        if one := re.match(r"^\s*-?\s*run:\s+([^|>\s].*)$", line):
            out.append((i + 1, one.group(1)))
            continue
        m = re.match(r"^(\s*)-?\s*run:\s*[|>]-?\s*$", line)
        if not m:
            continue
        indent, body = len(m.group(1)), []
        for nxt in lines[i + 1:]:
            if nxt.strip() and len(nxt) - len(nxt.lstrip()) <= indent:
                break
            body.append(nxt)
        # DEDENTED, as the YAML block scalar is before the runner sees it. Without this a
        # here-document terminator keeps its indentation and never matches, which reads as a
        # syntax error in a file that is perfectly correct.
        out.append((i + 1, textwrap.dedent("\n".join(body))))
    return out


def test_the_scan_finds_the_blocks_it_is_meant_to_check():
    """A scan that silently matched nothing would pass for ever."""
    found = sum(len(_run_blocks(w.read_text())) for w in WORKFLOWS)
    assert WORKFLOWS, "no workflows found at all"
    assert found >= 5, f"only {found} run blocks found — the scan has stopped seeing them"


@pytest.mark.parametrize("workflow", WORKFLOWS, ids=lambda w: w.name)
def test_every_workflow_shell_block_parses(workflow):
    blocks = list(_run_blocks(workflow.read_text()))
    assert blocks                                                     # something is checked
    for line_no, script in blocks:
        r = subprocess.run(["bash", "-n"], input=script, text=True, capture_output=True,
                           check=False)
        assert r.returncode == 0, (
            f"{workflow.name} line {line_no}: the shell does not parse — "
            f"{r.stderr.strip().splitlines()[-1] if r.stderr.strip() else 'no message'}")


def test_a_comment_in_a_workflow_shell_block_carries_no_quote():
    """`bash -n` is not enough, and this is why.

    A double quote in a comment inside a nested `su … -c "…"` string ended that string early.
    What was left still PARSED — it installed a virtualenv and exited 0 — so the lane reported
    success in seventy seconds having never run a test. A syntax check cannot see that; the only
    cheap defence is to keep quotes out of comments in these blocks entirely.
    """
    offenders = []
    for workflow in WORKFLOWS:
        for line_no, script in _run_blocks(workflow.read_text()):
            for offset, line in enumerate(script.splitlines()):
                stripped = line.strip()
                if stripped.startswith("#") and ('"' in stripped or "'" in stripped):
                    offenders.append(f"{workflow.name}:{line_no + offset}: {stripped[:60]}")
    assert not offenders, ("a quote inside a shell comment can end the string it sits in:\n"
                           + "\n".join(offenders))


# --- .github/scripts/retry.sh ------------------------------------------------------------------
#
# The helper exists so an outage at jsDelivr, PyPI or GitHub cannot redden a gate. It is
# deliberately unable to classify failures: it cannot tell a transport fault from a real defect,
# and a retry that guesses is how a red verdict becomes green. Its safety comes from WHERE it is
# used, which the last test here pins.

RETRY = repo_paths.REPO / ".github" / "scripts" / "retry.sh"


def _retry(script: str):
    """Run a snippet with the helper sourced and no delay, so these cost no wall-clock time."""
    return subprocess.run(
        ["bash", "-c", f'. "{RETRY}"\n{script}'],
        capture_output=True, text=True, env={"PATH": "/usr/bin:/bin", "RETRY_DELAY": "0"},
    )


def test_the_retry_helper_parses():
    assert subprocess.run(["bash", "-n", str(RETRY)], capture_output=True).returncode == 0


def test_a_command_that_succeeds_runs_exactly_once():
    r = _retry('n=0; c() { n=$((n+1)); }; retry 3 c; echo "attempts=$n status=$?"')
    assert "attempts=1 status=0" in r.stdout


def test_a_command_that_succeeds_on_the_third_attempt_is_a_success():
    r = _retry('n=0; c() { n=$((n+1)); [ "$n" -ge 3 ]; }; retry 3 c; echo "attempts=$n status=$?"')
    assert "attempts=3 status=0" in r.stdout


def test_exhausting_the_attempts_returns_the_commands_own_status():
    """Not merely non-zero: the caller's `set -e` and any `||` handling read this number, and a
    retry that laundered 7 into 1 would hide which failure actually happened."""
    r = _retry('c() { return 7; }; retry 2 c; echo "status=$?"')
    assert "status=7" in r.stdout


def test_the_helper_does_not_wrap_a_verdict():
    """The one rule that keeps this helper honest. `pip-audit` exits 1 on a REAL vulnerability and
    `pytest` exits 1 on a REAL failure, so retrying either converts a true red into green. Only
    idempotent acquisition may be wrapped: an apt install only as `--download-only` (a retried install
    unpacks and configures again after a local failure).

    The check reads the PROGRAM being retried, not the whole line: `retry 3 pip install .[dev]
    pip-audit` installs the auditor and is fine, while `retry 3 pip-audit .` would run it and is
    not. A substring match cannot tell those apart.

    A program inside a shell function is not seen here: the pip-audit step's own test is
    test_pip_audit_is_run_again_only_when_it_gave_no_verdict.
    """
    assert WORKFLOWS                                                  # something is checked
    assert _workflow_problems(WORKFLOWS) == []


def _workflow_problems(paths: list) -> list:
    """`<file>:<line> <what is wrong>: <line>` for each line of the workflow files that retries a verdict or an install."""
    return [f"{wf.name}:{lineno} {why}: {line.strip()}"
            for wf in paths for lineno, line in enumerate(wf.read_text().splitlines(), 1)
            if (why := _retried_problem(line))]


# sudo's short options that take an operand (sudo(8)): the operand is popped with them, never read as the program. A
# long option, an attached operand (`-uroot`) or a quoted operand is refused as unsupported rather than guessed; sudo's
# VAR=value operands are skipped.
_SUDO_OPERAND = {"-u", "-g", "-h", "-p", "-C", "-D", "-r", "-t", "-U", "-T"}


def _skip_assignments(argv: list) -> list:
    """Pops the leading VAR=value words of `argv` and returns them."""
    words = []
    while argv and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", argv[0]):
        words.append(argv.pop(0))
    return words


def _retried_problem(line: str) -> str:
    """"" when the line retries nothing or only an acquisition, else what is wrong with it."""
    stripped = line.strip()
    if stripped.startswith("#"):
        return ""
    m = re.search(r"\b(?:retry\s+\d+|backoff)\s+(.*)", stripped)
    if not m:
        return ""
    argv = m.group(1).split()
    _skip_assignments(argv)                                   # leading VAR=value assignments, then the program
    if not argv:
        return "retries nothing"
    if argv[0] == "sudo":                                     # the program sudo runs
        argv, operands = argv[1:], []
        while argv and argv[0].startswith("-"):
            flag = argv.pop(0)
            if flag in _SUDO_OPERAND:
                if not argv:
                    return "retries an unsupported sudo form"
                operands.append(argv.pop(0))
            elif not re.fullmatch(r"-[A-Za-z]+", flag) or set(flag[1:]) & {f[1] for f in _SUDO_OPERAND}:
                return "retries an unsupported sudo form"
        operands += _skip_assignments(argv)                   # sudo's own VAR=value operands
        if any(q in word for word in operands for q in "'\""):   # a quoted operand: where it ends is not read here
            return "retries an unsupported sudo form"
        if not argv:
            return "retries nothing"
    # the program by the basename the shell runs (quotes and escapes removed); known limit: a program that is only a
    # variable (`"$PY"`) is not judged
    program, rest = os.path.basename(re.sub(r"[\"'\\]", "", argv[0])), " ".join(argv[1:])
    if program in {"apt-get", "apt"} and re.search(r"\binstall\b", rest) and "--download-only" not in rest:
        return "retries an install"
    if (program in {"pip-audit", "pytest", "bandit", "ruff"}
            or (program in {"python", "python3"} and "-m pytest" in rest)
            or (program == "node" and "tests/" in rest)):
        return "retries a verdict"
    return ""


@pytest.mark.parametrize("line, why", [
    ("retry 3 sudo apt-get install -y x", "retries an install"),
    ("retry 3 sudo -u root apt-get install -y x", "retries an install"),         # the operand is not the program
    ("retry 3 sudo -E -u root apt-get install -y x", "retries an install"),
    ("retry 3 sudo -u root apt-get install --download-only -y x", ""),
    ("retry 3 sudo -uroot apt-get install -y x", "retries an unsupported sudo form"),   # an attached operand
    ("retry 3 sudo -u", "retries an unsupported sudo form"),
    ("retry 3 sudo --user root apt-get install -y x", "retries an unsupported sudo form"),
    ("retry 3 sudo apt-get update", ""),
    ("retry 3 sudo -n DEBIAN_FRONTEND=noninteractive apt-get install -y x", "retries an install"),  # sudo's VAR=value
    ("retry 3 sudo -n DEBIAN_FRONTEND=noninteractive apt-get install --download-only -y x", ""),
    ('retry 3 sudo -p "Password: " apt-get install -y x', "retries an unsupported sudo form"),   # quoted operands
    ("retry 3 sudo -p 'Password: ' apt-get install --download-only -y x", "retries an unsupported sudo form"),
    ('retry 3 sudo -n MSG="a b" apt-get install -y x', "retries an unsupported sudo form"),
    ('retry 3 sudo -n "apt-get" install -y x', "retries an install"),        # a quoted, escaped or path program
    ('retry 3 sudo -n "apt-get" install --download-only -y x', ""),
    ('retry 3 "apt-get" install -y x', "retries an install"),
    ("retry 3 \\apt-get install -y x", "retries an install"),
    ('retry 3 "/usr/bin/apt-get" install -y x', "retries an install"),
    ('retry 3 "$VENV/bin/pytest" tests/', "retries a verdict"),
    ('retry 3 "$RUNNER_TEMP/lockvenv/bin/python" -m pip install -q --require-hashes --no-deps -r requirements.txt',
     ""),                                                                   # ci.yml's own retried acquisition
])
def test_the_retry_guard_reads_the_program_sudo_runs(line, why):
    assert _retried_problem(line) == why


def test_the_workflow_scan_names_each_unsafe_retry_by_file_line_and_reason(tmp_path):
    unsafe = ["retry 3 sudo -n DEBIAN_FRONTEND=noninteractive apt-get install -y x",
              'retry 3 sudo -n "apt-get" install -y x']
    wf = tmp_path / "unsafe.yml"
    wf.write_text("jobs:\n  x:\n    steps:\n      - run: |\n" + "".join(f"          {x}\n" for x in unsafe))
    assert _workflow_problems([wf]) == [f"unsafe.yml:{n} retries an install: {x}" for n, x in enumerate(unsafe, 5)]


# --- backoff: the transfer backoff in the same helper file ----------------------------------------

def _backoff(script: str, **env):
    """The helper with `sleep` replaced by a recorder, so the schedule is read, not waited."""
    return subprocess.run(
        ["bash", "-c", f'. "{RETRY}"\nsleep() {{ echo "slept $1"; }}\n{script}'],
        capture_output=True, text=True, env={"PATH": "/usr/bin:/bin", **env},
    )


def test_the_backoff_schedule_is_the_documented_one():
    """At once, then 1, 2, 5 and 10 min, then every 10 min until the waits would pass 30 min
    (docs/testlab.md); the command's own status comes back."""
    r = _backoff('c() { return 7; }; backoff c; echo "status=$?"')
    assert [ln.split()[1] for ln in r.stdout.splitlines() if ln.startswith("slept ")] == [  # rule-10: the prefix selects the items; the selection is compared whole
        "0", "60", "120", "300", "600", "600"]
    assert "status=7" in r.stdout
    assert r.stderr.count("failed (status 7); retrying in") == 6 and "giving up" in r.stderr


def test_a_transfer_that_recovers_is_a_success_after_the_waits():
    r = _backoff('n=0; c() { n=$((n+1)); [ "$n" -ge 3 ]; }; backoff c; echo "attempts=$n status=$?"')
    assert "attempts=3 status=0" in r.stdout
    assert [ln for ln in r.stdout.splitlines() if ln.startswith("slept ")] == ["slept 0", "slept 60"]  # rule-10: the prefix selects the items; the selection is compared whole


def test_a_test_schedule_without_a_last_wait_stops_after_the_list():
    r = _backoff('n=0; c() { n=$((n+1)); return 3; }; backoff c; echo "attempts=$n status=$?"',
                 BACKOFF_WAITS="0 0", BACKOFF_TOTAL="0")
    assert "attempts=3 status=3" in r.stdout


# --- a transfer the helper can carry goes through it -------------------------------------------------------------------

def _bare_transfers(script: str) -> list:
    """The lines of a run block with a `git clone` or `docker push` that neither `retry` nor `backoff` runs."""
    def bare(before):
        # The words between the last helper call and the transfer, without the quoted ones (the last quote may still be
        # open: `sh -c '…`). A separator among them: the helper's command ended before the transfer.
        _, *calls = re.split(r"\b(?:retry\s+\d+|backoff)\s", before)
        return not calls or bool(re.search(r"[;&|]", re.sub(r"""'[^']*('|$)|"[^"]*("|$)""", "", calls[-1])))
    return [ln.strip() for ln in script.splitlines() if not ln.strip().startswith("#")
            and any(bare(ln[:m.start()]) for m in re.finditer(r"\b(?:git clone|docker push)\b", ln))]


def test_every_workflow_clone_and_push_goes_through_the_retry_helper():
    bare = [f"{w.name}: {ln}" for w in WORKFLOWS for _, script in _run_blocks(w.read_text()) for ln in _bare_transfers(script)]
    assert not bare, "one dropped transfer fails these steps:\n" + "\n".join(bare)


@pytest.mark.parametrize("line, bare", [
    ('git clone -q "$REMOTE" /tmp/x', True),
    ('mkdir x && docker push "$IMAGE:$t"', True),
    ('retry 3 git clone -q "$REMOTE" /tmp/x', False),
    ('backoff sh -c \'rm -rf "$1" && git clone --quiet --mirror "$2" "$1"\' _ "$dir" "$remote"', False),
    ('backoff docker push "$IMAGE:$t"', False),
    ("# git clone is retried above", False),
    ('retry 3 git clone "$A" a && git clone "$B" b', True),                 # the helper ran the first one only
    ('retry 3 git clone "$A" a; docker push "$IMAGE:$t"', True),
    ('retry 3 git clone "$A" a && sh -c \'git clone "$B" b\'', True),
    ('retry 3 git clone "$A" a && retry 3 git clone "$B" b', False),
])
def test_a_bare_transfer_is_told_from_a_retried_one(line, bare):
    assert _bare_transfers(line) == ([line] if bare else [])


def test_the_scan_sees_a_one_line_run_command():
    assert _run_blocks('steps:\n  - run: git clone "$REMOTE" /tmp/x\n  - name: y\n    run: ls\n') == [
        (2, 'git clone "$REMOTE" /tmp/x'), (4, "ls")]


def _ci_step(name: str) -> str:
    """The script of ci.yml's one step called `name`."""
    ci = next(w for w in WORKFLOWS if w.name == "ci.yml")
    steps = [s["run"] for job in yaml.safe_load(ci.read_text())["jobs"].values() for s in job["steps"]
             if s.get("name") == name]
    assert len(steps) == 1, steps
    return steps[0]


@pytest.mark.parametrize("broken", ["", "install.sh", "uninstall.sh", "bootstrap-deps.sh"])
def test_the_syntax_check_reads_each_of_the_three_scripts(tmp_path, broken):
    for name in ("install.sh", "uninstall.sh", "bootstrap-deps.sh"):
        (tmp_path / name).write_text("if true; then\n" if name == broken else "echo ok\n")
    r = subprocess.run(["bash", "-e", "-c", _ci_step("Shell-syntax check installer + bootstrap scripts")], cwd=tmp_path, capture_output=True,
                       text=True, check=False)
    assert (r.returncode != 0) is bool(broken) and broken in r.stderr, (r.returncode, r.stderr)


# --- the pip-audit step: a verdict is final, only a missing one is asked for again -----------------------------------

_FAKE_PIP_AUDIT = """#!/bin/bash
# one answer per call, in order: clean, finding (both give the report: into -o's file, else printed), none (no report)
echo call >> "$FAKE/calls"
case "$*" in    # the lock a box installs, as it is: not the project, whose ranges resolve to the newest versions
  "-r requirements.txt --no-deps --disable-pip --strict --progress-spinner=off -f json -o $RUNNER_TEMP/pip-audit.json") ;;
  *) echo "arguments: $*" >&2; exit 2 ;;
esac
out=/dev/stdout
answer=$(sed -n "$(wc -l < "$FAKE/calls")p" "$FAKE/answers")
while [ $# -gt 0 ]; do [ "$1" = -o ] && out=$2; shift; done
case $answer in
  clean) echo '{"dependencies": []}' > "$out" ;;
  finding) echo '{"dependencies": ["PYSEC-0"]}' > "$out"; exit 1 ;;
  *) echo "pypi.org: Read timed out" >&2; exit 1 ;;
esac
"""


@pytest.mark.parametrize("answers, calls, green", [
    ("clean", 1, True),
    ("finding clean", 1, False),
    ("none clean", 2, True),
    ("none finding clean", 2, False),
    ("none none none clean", 3, False),
])
def test_pip_audit_is_run_again_only_when_it_gave_no_verdict(tmp_path, answers, calls, green):
    """The `clean` after a finding is there to be reached: a step that repeated a finding would end green on it."""
    ci = next(w for w in WORKFLOWS if w.name == "ci.yml")
    steps = [s["run"] for job in yaml.safe_load(ci.read_text())["jobs"].values() for s in job["steps"]
             if s.get("name", "").startswith("pip-audit")]
    assert len(steps) == 1, steps
    (tmp_path / "bin").mkdir()
    fake = tmp_path / "bin" / "pip-audit"
    fake.write_text(_FAKE_PIP_AUDIT)
    fake.chmod(0o755)
    (tmp_path / "answers").write_text("\n".join(answers.split()) + "\n")
    r = subprocess.run(["bash", "-e", "-c", steps[0]], capture_output=True, text=True, check=False, env={
        "PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin", "FAKE": str(tmp_path), "RUNNER_TEMP": str(tmp_path),
        "GITHUB_WORKSPACE": str(repo_paths.REPO), "RETRY_DELAY": "0"})
    assert len((tmp_path / "calls").read_text().splitlines()) == calls, r.stderr
    assert (r.returncode == 0) is green, r.stderr
    assert ("PYSEC-0" in r.stdout) is ("finding" in answers)


_FAKE_LIST_AUDIT = """#!/bin/bash
# the answer is the list's own text; an empty list gets none. Exit 1 every time: a hit and an outage both end so.
[ "$1 ${*:3}" = "-r --no-deps --disable-pip --strict --progress-spinner=off -f json -o $RUNNER_TEMP/pip-audit-list.json" ] || exit 1
echo "$2" >> "$RUNNER_TEMP/calls"
[ ! -s "$2" ] || cat "$2" > "${10}"
exit 1
"""


def test_a_hit_in_a_stacks_version_list_warns_and_is_never_red(tmp_path):
    data = tmp_path / "lhpc" / "data"
    data.mkdir(parents=True)
    clean, hit = '{"name": "attrs", "version": "26.1.0", "vulns": []}', '{"name": "pillow", "version": "12.3.0", "vulns": [{}, {}]}'
    for name, text in {"a-clean-constraints.txt": f'{{"dependencies": [{clean}]}}', "b-hit-constraints.txt": f'{{"dependencies": [{clean}, {hit}]}}',
                       "c-silent-constraints.txt": "", "d-broken-constraints.txt": "no json", "other.txt": "no list"}.items():
        (data / name).write_text(text)
    (tmp_path / "bin").mkdir()
    fake = tmp_path / "bin" / "pip-audit"
    fake.write_text(_FAKE_LIST_AUDIT)
    fake.chmod(0o755)
    r = subprocess.run(["bash", "-e", "-c", _ci_step("Known vulnerabilities in the stacks' version lists (warnings only)")],
                       cwd=tmp_path, capture_output=True, text=True, check=False, env={
        "PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin", "RUNNER_TEMP": str(tmp_path),
        "GITHUB_WORKSPACE": str(repo_paths.REPO), "RETRY_DELAY": "0"})
    assert r.returncode == 0, r.stderr
    lines = [line.rsplit("::", 1) for line in r.stdout.splitlines()]
    assert {command for command, _ in lines} == {"::warning"}
    said = dict(text.split(": ", 1) for _, text in lines)
    assert list(said) == [f"lhpc/data/{n}-constraints.txt" for n in ("b-hit", "c-silent", "d-broken")]
    hit, silent, broken = said.values()
    assert "pillow 12.3.0" in hit and hit.split()[-1] == "2"
    assert "not checked" in silent and "not checked" in broken
    calls = (tmp_path / "calls").read_text().split()    # only a missing answer is asked for again
    assert calls == [f"lhpc/data/{n}-constraints.txt" for n in ("a-clean", "b-hit", "c-silent", "c-silent", "c-silent", "d-broken")]


# --- pages.yml: the boot gate's Pyodide packages are fetched and retried before the gate, which runs once ------------

_FAKE_NPM = """#!/bin/bash
[ "$1" = install ] || exit 0
mkdir -p node_modules/pyodide && cp "$FAKE/lock.json" node_modules/pyodide/pyodide-lock.json
"""
_FAKE_CURL = """#!/bin/bash
# writes "good" into -o's file; for the file $BAD the first $TIMES times: $FAULT = "drop" (fails) or "other" (writes something else)
while [ $# -gt 1 ]; do [ "$1" = -o ] && out=$2; shift; done
echo "$1" >> "$FAKE/calls"
if [ "${1##*/}" = "$BAD" ] && [ "$(grep -cxF "$1" "$FAKE/calls")" -le "$TIMES" ]; then
  [ "$FAULT" = drop ] && { echo "curl: (56) Recv failure" >&2; exit 56; }
  echo other > "$out"; exit 0
fi
printf good > "$out"
"""
_PYODIDE = {"cryptography": ["openssl", "cffi"], "cffi": ["pycparser"], "jinja2": ["markupsafe"], "click": [], "openssl": [], "pycparser": [],
            "markupsafe": [], "micropip": ["packaging"], "packaging": [], "numpy": []}      # name -> depends; numpy: nothing asks for it


def _step_that(runs: str) -> str:
    """The script of pages.yml's one step that runs this command."""
    steps = [s["run"] for job in yaml.safe_load(next(w for w in WORKFLOWS if w.name == "pages.yml").read_text())["jobs"].values()
             for s in job["steps"] if runs in s.get("run", "")]
    assert len(steps) == 1, steps
    return steps[0]


def _pages_step(tmp_path, runs: str, programs: dict, **env):
    """The step's own script in a small demo folder, with these programs first on the PATH."""
    demo, fake = tmp_path / "demo", tmp_path / "bin"
    for folder in (fake, demo / "vendor", demo / "web" / "wheels"):
        folder.mkdir(parents=True, exist_ok=True)
    (tmp_path / "calls").touch()
    (demo / "tools").symlink_to(repo_paths.REPO / "demo" / "tools")
    (demo / "web" / "wheels" / "loraham_pi_control-0-py3-none-any.whl").touch()
    for program, text in {"python": f'#!/bin/bash\nexec "{sys.executable}" "$@"\n', **programs}.items():
        (fake / program).write_text(text)
        (fake / program).chmod(0o755)
    return subprocess.run(["bash", "-e", "-c", _step_that(runs)], cwd=demo, capture_output=True, text=True, check=False, env={
        "PATH": f"{fake}:/usr/bin:/bin", "FAKE": str(tmp_path), "RUNNER_TEMP": str(tmp_path), "GITHUB_WORKSPACE": str(repo_paths.REPO),
        "RETRY_DELAY": "0", **env})


@pytest.mark.parametrize("fault, times, asked, green", [
    ("drop", 0, 1, True), ("there", 0, 1, True), ("drop", 1, 2, True), ("other", 1, 2, True), ("drop", 9, 3, False), ("other", 9, 3, False)],
    ids=["all come", "a wrong one is there already", "one comes at the second try", "one comes whole at the second try", "one never comes", "one is never the right file"])
def test_the_boot_gates_packages_are_fetched_again_and_a_missing_one_is_red(tmp_path, fault, times, asked, green):
    """Each file is asked for once, with those it depends on; only the one that did not come is asked for again."""
    good = hashlib.sha256(b"good").hexdigest()
    (tmp_path / "lock.json").write_text(json.dumps({"info": {"version": "9.9"}, "packages": {
        name: {"file_name": f"{name}.whl", "sha256": good, "depends": depends} for name, depends in _PYODIDE.items()}}))
    vendor = tmp_path / "demo" / "vendor"
    vendor.mkdir(parents=True)
    if fault == "there":
        (vendor / "cffi.whl").write_text("other")
    r = _pages_step(tmp_path, "install --no-save pyodide@", {"npm": _FAKE_NPM, "curl": _FAKE_CURL, "node": "#!/bin/bash\n"},
                    BAD="cffi.whl", TIMES=str(times), FAULT=fault)
    wanted = {f"{name}.whl" for name in _PYODIDE if name != "numpy"}
    assert (r.returncode == 0) is green, r.stderr
    assert Counter((tmp_path / "calls").read_text().split()) == {
        f"https://cdn.jsdelivr.net/pyodide/v9.9/full/{name}": asked if name == "cffi.whl" else 1 for name in wanted}
    assert {f.name: f.read_text() for f in vendor.iterdir()} == dict.fromkeys(wanted if green else wanted - {"cffi.whl"}, "good")
    assert green or "cffi.whl" in r.stdout


@pytest.mark.parametrize("log, status, green", [
    ("Loaded click", 0, True), ("Didn't find package cryptography-1.whl locally, attempting to load from the CDN", 0, False),
    ("Didn't find package micropip-1.whl locally, attempting to load from the CDN", 0, False), ("FATAL", 1, False)],
    ids=["all from the folder", "a package from the CDN", "micropip from the CDN", "the gate fails"])
def test_the_boot_gate_runs_once_and_takes_no_package_from_the_cdn(tmp_path, log, status, green):
    r = _pages_step(tmp_path, "node tests/boot.mjs", {
        "npm": "#!/bin/bash\n", "node": f'#!/bin/bash\necho "$*" >> "$FAKE/calls"\necho "{log}"\nexit {status}\n'})
    assert (r.returncode == 0) is green, r.stderr
    assert log in r.stdout and (tmp_path / "calls").read_text().split() == ["tests/boot.mjs"]
