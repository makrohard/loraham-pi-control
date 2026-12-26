"""The doc-run (.github/doc-run/doc-run.sh + classify.py): an install page's bash blocks run in order on a guest, with
the one stated test deviation, each block in its own login shell, a red block judged as a failed transfer or a
failure. The guest is a fake `ssh` (DOC_RUN_SSH) that runs the command in a scratch HOME, so the real run loop is
exercised; git on the driver and in the guest is a fake, so nothing reaches the network."""
from __future__ import annotations

import importlib.util
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

import repo_paths
from lhpc.core import stable_lane

REPO = repo_paths.REPO
DOC_RUN = REPO / ".github" / "doc-run" / "doc-run.sh"
CLASSIFY = REPO / ".github" / "doc-run" / "classify.py"
MS = REPO / ".github" / "scripts" / "mirror-sources.py"
PAGE = REPO / "docs" / "install-pc.md"
FROM = "0123456789abcdef0123456789abcdef01234567"
RAW = "https://raw.githubusercontent.com/makrohard/loraham-pi-control/main/"
LHPC = "https://github.com/makrohard/loraham-pi-control.git"
TARGET = "~/loraham-pi-control/src/loraham-pi-control"
FETCH = f"curl -fsSL {RAW}bootstrap-deps.sh -o bootstrap-deps.sh"
CLONE = f"git clone {LHPC} {TARGET}"

# The guest: every call logged with the command and whether ~/.curlrc and the apt drop-in exist at that moment (its
# ssh options in opts.log); the machine-id, boot mark, reboot (the next read still finds the
# old boot; with $G/wsl the new one keeps the boot id) and systemd state answered by the fake; the stage commands
# answered by name: each call takes the next line of answer-<step> ("ok" by default, else an rc, printing out-<step>
# first), the dry-run answering "ok" with its fixture `Inst` lines; the drop-in's two calls run as sent with sudo dropped
# and the drop-in's path mapped to $G/bound (each written file's bytes appended to bound-writes); any other sudo or
# timeout call refused (rc 97); anything else run in the scratch HOME through bash, stdin passed on.
FAKE_SSH = r"""#!/usr/bin/env bash
G=$FAKE_GUEST; o=(); while [ $# -gt 0 ] && [ "$1" != guest ]; do o+=("$1"); shift; done; shift; cmd="$*"
printf '%s\n' "${o[*]}" >> "$G/opts.log"
printf '%s\tcurlrc=%s\tbound=%s\n' "$cmd" "$([ -e "$G/home/.curlrc" ] && echo yes || echo no)" \
  "$([ -e "$G/bound" ] && echo yes || echo no)" >> "$G/calls.log"
f=$(cat "$G/fail_on" 2>/dev/null) || f=
if [ -n "$f" ] && [[ $cmd == *"$f"* ]]; then exit 1; fi
stage() {
  a=ok; if [ -s "$G/answer-$1" ]; then a=$(head -n 1 "$G/answer-$1"); sed -i 1d "$G/answer-$1"; fi
  if [ "$a" = ok ]; then [ "$1" != dry ] || printf '%s\n' "$DRY_INST"; exit 0; fi
  cat "$G/out-$1" 2>/dev/null; exit "$a"
}
DRY_INST='Inst zstd (1.5.7 Debian:13 [amd64])
Inst nginx (1.26.3-3 Debian:13 [amd64])
Inst python3-venv (3.13.5-1 Debian:13 [amd64])'
BOUND=/etc/apt/apt.conf.d/99doc-run-bound
case $cmd in
  "sudo timeout -k 10 300 apt-get update -o APT::Update::Error-Mode=any") stage update;;
  "bash doc-run/stage/bootstrap-deps.sh --dry-run") stage dry;;
  "sudo timeout -k 10 300 apt-get install --download-only "*) stage download;;
  "timeout -k 10 300 bash -c 'python3 -m venv doc-run/stage/pip "*) stage pip;;
  "sudo sh -c '"*"$BOUND"*|"sudo rm -f $BOUND") c=${cmd#sudo }; c=${c//$BOUND/$G/bound}; rc=0; bash -c "$c" || rc=$?
    if [ "$rc" = 0 ] && [[ $c == "sh -c"* ]]; then cat "$G/bound" >> "$G/bound-writes"; fi; exit "$rc";;
  "cat /etc/machine-id") m=$(cat "$G/idmode")
    case $m in fail) exit 255;; host) exec cat "$FAKE_DRIVER/machine-id";; empty) exit 0;; *) echo "$m"; exit 0;; esac;;
  "cat /proc/sys/kernel/random/boot_id /proc/1/stat") cat "$G/boot"; [ ! -e "$G/next" ] || mv "$G/next" "$G/boot"; exit 0;;
  "sudo systemctl reboot") b=6fa459ea-ee8a-3ca4-894e-db77e160355e; [ ! -e "$G/wsl" ] || b=1b4e28ba-2fa1-11d2-883f-0016d3cca427
    printf '%s\n1 (systemd) S 0 1 1 0 -1 4194560 10 11 12 13 14 15 16 17 20 0 1 0 7001 23068672\n' "$b" > "$G/next"; exit 0;;
  "systemctl is-system-running") echo running; exit 0;;
  "sudo "*|"timeout "*) echo "fake ssh: no answer for: $cmd" >&2; exit 97;;     # never a real sudo or transfer
esac
cd "$G/home" && exec env -i HOME="$G/home" PATH=/usr/bin:/bin bash -c "$cmd"
"""
# git on the driver: a mirror clone makes its directory, or fails as $FAKE_DRIVER/gitmode says.
FAKE_DRIVER_GIT = r"""#!/usr/bin/env bash
echo "$*" >> "$FAKE_DRIVER/git.log"
# a local source (DOC_RUN_SOURCE) and a command in a local repo are the real git's: no network there
if [ "$1" = -C ] || [ -d "${@: -2:1}" ]; then exec "$REAL_GIT" "$@"; fi
case "$(cat "$FAKE_DRIVER/gitmode" 2>/dev/null)" in
  dns) echo "fatal: unable to access 'https://github.com/x/y.git/': Could not resolve host: github.com" >&2; exit 128;;
  notfound) echo "fatal: repository 'https://github.com/x/y.git/' not found" >&2; exit 128;;
esac
if [ "$1" = clone ]; then mkdir -p "${@: -1}" && echo mirror > "${@: -1}/HEAD"; fi
"""
# python3 on the driver: the real one, except that `mirror-sources.py config` fails when $FAKE_DRIVER/configfail exists
# and the `mirror-sources.py` subcommand named in $FAKE_DRIVER/msfail fails; with $FAKE_DRIVER/crlf `list` ends its
# lines CRLF, as a native Windows python does (only `list`: Git Bash drops the CR in `$(...)`, Linux bash would not);
# `config` records the MSYS2_ARG_CONV_EXCL it was given in $FAKE_DRIVER/msys.log.
FAKE_DRIVER_PY = r"""#!/usr/bin/env bash
if [ -e "$FAKE_DRIVER/configfail" ] && [ "${2-}" = config ]; then exit 1; fi
if [[ $1 == */mirror-sources.py ]] && [ "$(cat "$FAKE_DRIVER/msfail" 2>/dev/null)" = "${2-}" ]; then exit 1; fi
if [ -e "$FAKE_DRIVER/classifyfail" ] && [[ $1 == */classify.py ]]; then exit 1; fi
if [[ $1 == */mirror-sources.py ]] && [ "${2-}" = config ]; then
  echo "MSYS2_ARG_CONV_EXCL=${MSYS2_ARG_CONV_EXCL-unset}" >> "$FAKE_DRIVER/msys.log"; fi
if [ -e "$FAKE_DRIVER/crlf" ] && [[ $1 == */mirror-sources.py ]] && [ "${2-}" = list ]; then
  "$REAL_PYTHON" "$@" | sed 's/$/\r/'; exit "${PIPESTATUS[0]}"; fi
exec "$REAL_PYTHON" "$@"
"""
# The tools a person's login PATH has in the guest (the scratch .profile prepends their dir, so a host /etc/profile
# that resets PATH cannot let a real tool run): git and curl record their calls.
GUEST_GIT = '#!/bin/sh\necho "git $*" >> "$HOME/../tools.log"\n'
GUEST_CURL = ('#!/bin/sh\necho "curl $*" >> "$HOME/../tools.log"\ncase "$*" in *http_code*) printf 200;; esac\n'
              'while [ $# -gt 0 ]; do [ "$1" = -o ] && : > "$2"; shift; done\n')    # an empty file at -o
PROBE = '#!/bin/sh\necho probe-ran\n'
# sudo, pip and lhpc record their calls (pip and lhpc with the pip environment they see); `python3 -m venv <dir>` makes
# <dir>/bin/pip and <dir>/bin/lhpc as such recorders: the real page's blocks run on them.
_RECORD = '#!/bin/sh\necho "{name} $* PIP_NO_INDEX=${{PIP_NO_INDEX-}} PIP_FIND_LINKS=${{PIP_FIND_LINKS-}}" >> "$HOME/../tools.log"\n'
GUEST_PYTHON3 = ('#!/bin/sh\necho "python3 $*" >> "$HOME/../tools.log"\n'
                 'if [ "$1" = -m ] && [ "$2" = venv ]; then eval d=\\${$#}; mkdir -p "$d/bin"\n'
                 '  for t in pip lhpc; do cp "$HOME/../tools/record-$t" "$d/bin/$t"; done; fi\n')


def _exe(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(0o755)


def page(*blocks: str, prose: str = "") -> str:
    return prose + "".join(f"\nStep {i}:\n\n```bash\n{b}\n```\n" for i, b in enumerate(blocks, 1))


# The mirrored remotes of a fixture run (DOC_RUN_MANIFEST): one remote beside LHPC's, plus the components
# mirror-sources.py excludes by id (it refuses a manifest without them). The shipped manifest's 17 remotes made each
# run mirror and stage them all.
FIXTURE_MANIFEST = """
[[stack]]
id = "fixture"
component = [
  { id = "radiolib" }, { id = "meshcom-firmware" }, { id = "meshcom-bridge" },
  { id = "one", source = { remote = "https://example.invalid/one.git" } },
]
"""


def _run(tmp_path, text, *, idmode="guest-id", gitmode="", fail_on="", configfail=False, extract_only=False,
         env_extra=None, from_sha=FROM, host_id="driver-id\n", msfail="", crlf=False, manifest=FIXTURE_MANIFEST,
         wsl=False):
    """doc-run.sh on a fixture page against the fake guest; returns (completed process, guest dir, evidence dir).
    `host_id`: this driver's machine-id file (DOC_RUN_HOST_ID; None: no such file). `manifest`: the mirrored
    manifest's text (DOC_RUN_MANIFEST; None: unset, the shipped manifest)."""
    g, drv, ev = tmp_path / "guest", tmp_path / "driver", tmp_path / "ev"
    tools = g / "tools"
    for d in (g / "home", tools, drv / "bin"):
        d.mkdir(parents=True, exist_ok=True)
    (g / "home" / ".profile").write_text(f'PATH="{tools}:$PATH"\n')
    (g / "idmode").write_text(idmode)
    (g / "boot").write_text("1b4e28ba-2fa1-11d2-883f-0016d3cca427\n1 (systemd) S 0 1 1 0 -1 4194560 10 11 12 13 14 15 16 17 20 0 1 0 9 23068672\n")
    if wsl:
        (g / "wsl").write_text("")
    if fail_on:
        (g / "fail_on").write_text(fail_on)
    _exe(tools / "git", GUEST_GIT)
    _exe(tools / "curl", GUEST_CURL)
    _exe(tools / "lhpc-probe", PROBE)
    _exe(tools / "python3", GUEST_PYTHON3)
    for name in ("sudo", "pip", "lhpc"):
        _exe(tools / name, _RECORD.format(name=name))
        _exe(tools / f"record-{name}", _RECORD.format(name=name))
    _exe(g / "ssh", FAKE_SSH)
    _exe(drv / "bin" / "git", FAKE_DRIVER_GIT)
    _exe(drv / "bin" / "python3", FAKE_DRIVER_PY)
    _exe(drv / "bin" / "sleep", "#!/bin/sh\n")                 # a wait's polls follow each other at once
    (drv / "gitmode").write_text(gitmode)
    if configfail:
        (drv / "configfail").write_text("")
    if msfail:
        (drv / "msfail").write_text(msfail)
    if crlf:
        (drv / "crlf").write_text("")
    if host_id is not None:
        (drv / "machine-id").write_text(host_id)
    doc = tmp_path / "page.md"
    doc.write_text(text)
    if manifest is not None:
        (drv / "manifest.toml").write_text(manifest)
        env_extra = {"DOC_RUN_MANIFEST": str(drv / "manifest.toml"), **(env_extra or {})}
    env = {"PATH": f"{drv / 'bin'}:/usr/bin:/bin", "HOME": str(tmp_path), "FAKE_GUEST": str(g),
           "FAKE_DRIVER": str(drv), "REAL_PYTHON": sys.executable, "REAL_GIT": shutil.which("git"),
           "DOC_RUN_SSH": f"{g / 'ssh'} guest", "DOC_RUN_HOST_ID": str(drv / "machine-id"),
           "BACKOFF_WAITS": "0 0", "BACKOFF_TOTAL": "0", **(env_extra or {})}
    args = ["bash", str(DOC_RUN), *(["--extract-only"] if extract_only else []), str(doc), from_sha, str(ev)]
    p = subprocess.run(args, capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL, timeout=120,
                       check=False)
    return p, g, ev


def _login_baseline(tmp_path) -> set[str]:
    """The entries a bare login shell of this host leaves in a fresh HOME holding only the scratch .profile."""
    home = tmp_path / "baseline"
    home.mkdir()
    (home / ".profile").write_text("true\n")
    subprocess.run(["env", "-i", f"HOME={home}", "PATH=/usr/bin:/bin", "bash", "-l", "-c", "true"], check=True,
                   stdin=subprocess.DEVNULL)
    return {x.name for x in home.iterdir()}


def calls(g: Path) -> list[str]:
    f = g / "calls.log"
    return f.read_text().splitlines() if f.exists() else []


def runs(g: Path) -> list[str]:
    return [c for c in calls(g) if "bash -l -eo pipefail doc-run/" in c.split("\t")[0]]


def first_name() -> str:
    return subprocess.run([sys.executable, str(MS), "name", LHPC], capture_output=True, text=True,
                          check=True).stdout.strip()


# --- (a) extraction and the one stated deviation ---------------------------------------------------------------

def test_the_bash_blocks_are_extracted_in_page_order_and_other_fences_are_skipped(tmp_path):
    text = ("```text\n```bash\nnot a block\n```\n"
            + page(FETCH, CLONE)
            + "<details><summary>x</summary>\n\n```bash\necho in-details\n```\n</details>\n"
            + "```sh\necho a-sh-fence\n```\n")
    p, _, ev = _run(tmp_path, text, extract_only=True)
    assert p.returncode == 0 and p.stdout.splitlines()[0] == "DOC-RUN-OK extract-only blocks=3", p.stdout + p.stderr
    blocks = sorted((ev / "blocks").glob("*.sh"))
    assert [b.name for b in blocks] == ["001.sh", "002.sh", "003.sh"]
    assert blocks[2].read_text() == "echo in-details\n"
    assert not any("a-sh-fence" in b.read_text() or "not a block" in b.read_text() for b in blocks)


def test_a_page_without_a_bash_block_fails(tmp_path):
    p, _, _ = _run(tmp_path, "# nothing\n```sh\nls\n```\n", extract_only=True)
    assert p.returncode == 1 and p.stdout.splitlines()[0] == "DOC-RUN-FAILED stage=extract (no bash block)"


def test_the_deviation_puts_from_in_the_raw_url_and_the_reset_right_after_the_clone_line(tmp_path):
    p, _, ev = _run(tmp_path, page(FETCH, f"mkdir -p x\n{CLONE}\necho next"), extract_only=True)
    assert p.returncode == 0, p.stdout + p.stderr
    assert (ev / "blocks" / "001.sh").read_text() == FETCH.replace("/main/", f"/{FROM}/") + "\n"
    assert (ev / "blocks" / "002.sh").read_text().splitlines() == [
        "mkdir -p x", CLONE, f"git -C {TARGET} reset --hard {FROM}", "echo next"]


@pytest.mark.parametrize("text, why", [
    (page("echo hi", CLONE, prose=f"See {RAW}bootstrap-deps.sh.\n"), f"no {RAW} in the blocks"),  # prose: not counted
    (page(FETCH, "echo no clone"), f"0 lines 'git clone {LHPC}', not one"),
    (page(FETCH, CLONE, CLONE), f"2 lines 'git clone {LHPC}', not one"),
    (page(FETCH, f"git clone {LHPC} ~/elsewhere"), f"the clone target is '~/elsewhere', not {TARGET}"),
])
def test_the_deviation_refuses_any_other_anchor_count(tmp_path, text, why):
    p, _, _ = _run(tmp_path, text, extract_only=True)
    assert p.returncode == 1 and p.stdout.splitlines()[0] == f"DOC-RUN-FAILED stage=deviation ({why})", p.stdout


# --- (e) the run loop ------------------------------------------------------------------------------------------

def test_each_block_runs_in_its_own_login_shell_from_its_file_with_stdin_closed(tmp_path):
    p, g, _ = _run(tmp_path, page(FETCH, CLONE, "cat\necho after-cat > m3", "lhpc-probe > m4"))
    assert p.returncode == 0 and p.stdout.splitlines()[0] == "DOC-RUN-OK blocks=4", p.stdout + p.stderr
    home = g / "home"
    assert (home / "m3").read_text() == "after-cat\n"            # cat got EOF, the next line ran
    assert (home / "m4").read_text() == "probe-ran\n"            # the login PATH (.profile) reached the block
    writes = [c for c in calls(g) if c.startswith("mkdir -p doc-run && cat > doc-run/")]
    assert [r.split("\t")[0] for r in runs(g)] == [f"bash -l -eo pipefail doc-run/00{i}.sh" for i in range(1, 5)]
    assert len(writes) == 4
    tools_log = (g / "tools.log").read_text().splitlines()
    assert tools_log == [FETCH.replace("/main/", f"/{FROM}/"), CLONE.replace("~", str(home)),
                         f"git -C {home}/loraham-pi-control/src/loraham-pi-control reset --hard {FROM}"]


def test_a_red_block_stops_the_run_with_its_rc(tmp_path):
    p, g, _ = _run(tmp_path, page(FETCH, CLONE, "echo error: boom; exit 3", "echo later > m4"))
    assert p.returncode == 3 and p.stdout.splitlines()[0] == "DOC-RUN-FAILED block=003 rc=3", p.stdout + p.stderr
    assert "EXTERNAL-UNAVAILABLE" not in p.stdout and not (g / "home" / "m4").exists()
    assert len(runs(g)) == 3


@pytest.mark.parametrize("wsl, after", [(False, "6fa459ea-ee8a-3ca4-894e-db77e160355e 7001"), (True, "1b4e28ba-2fa1-11d2-883f-0016d3cca427 7001")], ids=["own-kernel", "wsl2"])
def test_a_reboot_block_is_a_reboot_the_run_waits_for(tmp_path, wsl, after):
    p, g, ev = _run(tmp_path, page(FETCH, CLONE, "sudo reboot", "echo after > m4"), wsl=wsl)
    assert p.returncode == 0, p.stdout + p.stderr
    cs = [c.split("\t")[0] for c in calls(g)]
    assert "sudo systemctl reboot" in cs and "bash -l -eo pipefail doc-run/003.sh" not in cs
    assert cs.index("sudo systemctl reboot") < cs.index("bash -l -eo pipefail doc-run/004.sh")
    assert (g / "home" / "m4").exists()
    assert (ev / "block-003.log").read_text().splitlines()[0] == after


def test_every_guest_call_ends_a_dead_connection_so_a_wait_bound_can_fire(tmp_path):
    p, g, _ = _run(tmp_path, page(FETCH, CLONE, "sudo reboot", "echo after > m4"))
    assert p.returncode == 0, p.stdout + p.stderr
    opts = (g / "opts.log").read_text().splitlines()
    assert len(opts) == len(calls(g)) > 0
    assert set(opts) == {"-o ServerAliveInterval=10 -o ServerAliveCountMax=18"}


@pytest.mark.parametrize("value", ["", " ", "\t"])
def test_a_guest_command_that_is_empty_or_blank_is_a_stop_with_no_guest_call(tmp_path, value):
    p, g, _ = _run(tmp_path, page(FETCH, CLONE), env_extra={"DOC_RUN_SSH": value})
    assert p.returncode == 2 and p.stdout.splitlines()[0] == "STOP: DOC_RUN_SSH is not set", p.stdout + p.stderr
    assert calls(g) == []


@pytest.mark.parametrize("last", [["echo three"], ["sudo apt-get update", "pip install --require-hashes -r x"]])
def test_the_curl_config_exists_only_while_the_fetch_block_runs(tmp_path, last):
    p, g, _ = _run(tmp_path, page(FETCH, CLONE, *last))
    assert p.returncode == 0, p.stdout + p.stderr
    assert [r.split("\t")[1] for r in runs(g)] == ["curlrc=yes"] + ["curlrc=no"] * (1 + len(last))
    # every write the doc-run made in the guest's HOME: its own dir and the git config, nothing for apt, pip or curl
    # (beside the page's own download and what a bare login shell of this host writes into a fresh HOME)
    assert sorted(x.name for x in (g / "home").iterdir()) == sorted(
        {".gitconfig", "doc-run", "bootstrap-deps.sh", *_login_baseline(tmp_path)})


def test_the_page_clone_reads_the_mirror_through_the_lanes_insteadof_lines(tmp_path):
    p, g, ev = _run(tmp_path, page(FETCH, CLONE))
    assert p.returncode == 0, p.stdout + p.stderr
    want = subprocess.run([sys.executable, str(MS), "config", str(ev / "remotes.txt"),
                           f"{g / 'home'}/doc-run/mirrors"], capture_output=True, text=True, check=True).stdout
    assert (g / "home" / ".gitconfig").read_text() == want
    assert f"file://{g / 'home'}/doc-run/mirrors/{first_name()}" in want
    assert (g / "home" / "doc-run" / "mirrors" / first_name() / "HEAD").exists()


def test_a_local_source_serves_a_from_that_is_on_no_ref(tmp_path):
    """DOC_RUN_SOURCE (development): FROM, a commit no ref of the local repo holds (a detached worktree's), reaches a
    plain clone of the mirror, and the raw URL reads FROM's tree copied into the guest."""
    src = tmp_path / "src"
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(src)]
    subprocess.run(["git", "init", "-q", str(src)], check=True)
    (src / "bootstrap-deps.sh").write_text("echo one\n")
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-qm", "one"], check=True)
    (src / "bootstrap-deps.sh").write_text("echo two\n")
    subprocess.run([*git, "commit", "-qam", "two"], check=True)
    sha = subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    subprocess.run([*git, "reset", "-q", "--hard", "HEAD~1"], check=True)
    subprocess.run([*git, "reflog", "expire", "--expire=now", "--all"], check=True)
    p, g, ev = _run(tmp_path, page(FETCH, CLONE), env_extra={"DOC_RUN_SOURCE": str(src)}, from_sha=sha)
    assert p.returncode == 0, p.stdout + p.stderr
    clone = tmp_path / "plain-clone"
    # file:// as the guest's insteadOf line has it: a plain path would copy every object, referenced or not
    subprocess.run(["git", "clone", "-q", f"file://{ev / 'mirrors' / first_name()}", str(clone)], check=True)
    assert subprocess.run(["git", "-C", str(clone), "cat-file", "-e", sha], check=False).returncode == 0
    home = g / "home"
    assert (home / "doc-run" / "src" / "bootstrap-deps.sh").read_text() == "echo two\n"
    assert (g / "tools.log").read_text().splitlines()[0] == (
        f"curl -fsSL file://{home}/doc-run/src/bootstrap-deps.sh -o bootstrap-deps.sh")


# --- transfers: the verdict of a red block ----------------------------------------------------------------------

def test_a_block_that_failed_on_a_transfer_is_external_and_sent_once(tmp_path):
    block = "echo 'curl: (6) Could not resolve host: example.invalid' >&2; exit 6"
    p, g, _ = _run(tmp_path, page(FETCH, CLONE, block))
    assert p.returncode == 75, p.stdout + p.stderr
    assert p.stdout.splitlines()[:2] == ["EXTERNAL-UNAVAILABLE what=doc-run-block-003",
                                         "curl: (6) Could not resolve host: example.invalid"]
    assert len(runs(g)) == 3


def test_a_typed_build_failure_is_judged_by_the_step_log_it_names(tmp_path):
    step = tmp_path / "guest" / "home" / "build-x.log"
    block = (f"echo \"fatal: unable to access 'https://h.invalid/x.git/': Could not resolve host: h.invalid\" > {step}"
             f"\necho '  [failed] build x (rc 1, log {step})'\necho 'ERR   Build failed'\nexit 1")
    p, _, ev = _run(tmp_path, page(FETCH, CLONE, block))
    assert p.returncode == 75 and p.stdout.splitlines()[:2] == [
        "EXTERNAL-UNAVAILABLE what=doc-run-block-003",
        "fatal: unable to access 'https://h.invalid/x.git/': Could not resolve host: h.invalid"], p.stdout
    assert (ev / "step-003.log").exists()


SHORT = "WARNING: Retrying (Retry(total=0, connect=None, read=None, redirect=None, status=None)) after connection broken by "
PIP26 = (SHORT + "'NameResolutionError(\"HTTPSConnection(host='pypi.org', port=443): Failed to resolve 'pypi.org' "
         "([Errno -2] Name or service not known)\")': /simple/x/\n")
PIP25 = (SHORT + "'NewConnectionError('<pip._vendor.urllib3.connection.HTTPSConnection object at 0x7f>: Failed to "
         "establish a new connection: [Errno -2] Name or service not known')': /simple/x/\n")
NOVER = "ERROR: Could not find a version that satisfies the requirement x (from versions: none)\n"
NODIST = "ERROR: No matching distribution found for x\n"


@pytest.mark.parametrize("log, external", [
    ("curl: (6) Could not resolve host: example.invalid\n", True),
    ("curl: (7) Failed to connect to 2606:4700::1111 port 443 after 3 ms: Connection refused\n", True),
    ("curl: (7) Failed to connect to ::1 port 8443 after 0 ms: Connection refused\n", False),
    ("curl: (7) Failed to connect to [::1]:8443 after 0 ms: Connection refused\n", False),
    ("curl: (7) Failed to connect to 127.0.0.1 port 8443 after 0 ms: Connection refused\n", False),
    ("curl: (7) Failed to connect to localhost port 8443 after 0 ms: Connection refused\n", False),
    ("error: boom\n", False),
    ("curl: (22) The requested URL returned error: 404\n", False),
    ("curl: (6) Could not resolve host: a.invalid\nretried fine\nerror: boom\n", False),    # the decisive line only
    ("ERR   stack meshcom: readiness timed out\n", False),                                  # LHPC's own summary
    ("download failed: <urlopen error [Errno -3] Temporary failure in name resolution> — retrying in 300 s\n"
     "ERR   Binary install of 'meshcom' refused: download failed: <urlopen error [Errno -3] Temporary failure in "
     "name resolution>\n", True),
    # apt, as measured on Debian 13 and Ubuntu 26.04
    ("E: Failed to fetch http://deb.debian.org/debian/pool/main/n/nginx/nginx_1.26.3-3_amd64.deb  Could not resolve "
     "'deb.debian.org'\nE: Some files failed to download\n", True),
    ("E: Unable to locate package nosuchpkg\n", False),
    ("E: Failed to fetch http://deb.debian.org/debian/pool/main/x/x.deb  404  Not Found [IP: 151.101.2.132 80]\n"
     "E: Unable to fetch some archives, maybe run apt-get update or try with --fix-missing?\n", False),
    ("W: Failed to fetch mirror+file:/etc/apt/mirrors/debian.list/dists/trixie/InRelease  Could not resolve "
     "'nonexistent.invalid'\nE: Unable to locate package nginx\n", True),
    ("W: Failed to fetch http://deb.debian.org/debian/dists/trixie/InRelease  404  Not Found\n"
     "E: Unable to locate package nginx\n", False),
    ("W: Failed to fetch http://archive.ubuntu.com/ubuntu/dists/resolute/InRelease  Could not resolve 'x.invalid'\n"
     "E: Package 'nginx' has no installation candidate\n", True),
    ("E: Package 'nginx' has no installation candidate\n", False),
    # an index on a local address (a mirror or proxy on this machine) failed: never a transfer
    ("W: Failed to fetch http://127.0.0.1:3142/deb.debian.org/debian/dists/trixie/InRelease  Could not connect to "
     "127.0.0.1:3142 (127.0.0.1), connection timed out\nE: Unable to locate package nginx\n", False),
    ("W: Failed to fetch http://localhost:3142/deb.debian.org/debian/dists/trixie/InRelease  Could not connect to "
     "localhost:3142 (127.0.0.1), connection timed out\nE: Unable to locate package nginx\n", False),
    ("W: Failed to fetch http://[::1]:3142/deb.debian.org/debian/dists/trixie/InRelease  Connection failed "
     "[IP: ::1 3142]\nE: Unable to locate package nginx\n", False),
    # the known limit: one extra index failed on the network, and the package is in none of the others
    ("W: Failed to fetch https://repo.example.org/apt/dists/trixie/InRelease  Could not resolve 'repo.example.org'\n"
     "E: Unable to locate package nosuchpkg\n", True),
    # the page's update + dry-run block, the lists not fetched: bootstrap-deps.sh's own verdict follows apt's lines
    ("W: Failed to fetch http://deb.debian.org/debian/dists/trixie/InRelease  Could not resolve 'deb.debian.org'\n"
     "E: Unable to locate package zstd\nERROR: dry-run: apt could not resolve the declared package set (see above).\n"
     "       Run: sudo apt-get update  — a stale or incomplete package list is the usual cause.\n", True),
    ("E: Unable to locate package zstd\nERROR: dry-run: apt could not resolve the declared package set (see above).\n",
     False),
    # the apt stage's update (Error-Mode any) as measured on Debian 13: each index an E:, then apt's index summary
    ("".join(f"E: Failed to fetch mirror+file:/etc/apt/mirrors/{s}/InRelease  Could not resolve 'nonexistent.invalid'\n"
             for s in ("debian.list/dists/trixie", "debian.list/dists/trixie-updates",
                       "debian.list/dists/trixie-backports", "debian-security.list/dists/trixie-security"))
     + "E: Some index files failed to download. They have been ignored, or old ones used instead.\n", True),
    ("E: Failed to fetch http://archive.ubuntu.com/ubuntu/dists/resolute/InRelease  404  Not Found\n"
     "E: Some index files failed to download. They have been ignored, or old ones used instead.\n", False),
    # a connect that timed out (a blackhole), as measured on both VMs; the same through a local proxy is not
    ("E: Failed to fetch http://archive.ubuntu.com/ubuntu/dists/resolute/InRelease  Unable to connect to "
     "192.0.2.1:3128:\nE: Some index files failed to download. They have been ignored, or old ones used instead.\n",
     True),
    ("E: Failed to fetch http://archive.ubuntu.com/ubuntu/dists/resolute/InRelease  Unable to connect to "
     "127.0.0.1:3128:\nE: Some index files failed to download. They have been ignored, or old ones used instead.\n",
     False),
    # pip 26.2.1 and 25.1.1 as measured; a version that does not exist; a hash mismatch
    (PIP26 + NOVER + NODIST, True),
    (PIP25 + NOVER + NODIST, True),
    (NOVER.replace("none", "1.0") + NODIST, False),
    (PIP26 + "ERROR: THESE PACKAGES DO NOT MATCH THE HASHES FROM THE REQUIREMENTS FILE.\n", False),
])
def test_a_red_block_is_external_only_when_its_decisive_line_is_a_failed_transfer(tmp_path, log, external):
    f = tmp_path / "block.log"
    f.write_text(log)
    p = subprocess.run([sys.executable, str(CLASSIFY), "doc-run-block-001", str(f)], capture_output=True, text=True,
                       check=False)
    if external:
        assert p.returncode == 0 and p.stdout.splitlines()[0] == "EXTERNAL-UNAVAILABLE what=doc-run-block-001", p
    else:
        assert p.returncode == 1 and p.stdout == "", p


def _refusal(*whys: str, head: str = "incompatible source resolutions for a shared checkout.") -> str:
    """`lhpc auto-install`'s refusal as the CLI prints it, one source per why."""
    return ("OK    auto-install install/update plan: 9 stack(s) in dependency order.\n"
            f"ERR   Refusing the auto-install run: {head}\n"
            + "".join(f"  source 'src/s{i}': exact binary resolution failed — {why}\n" for i, why in enumerate(whys)))


_LATER = stable_lane.TRY_LATER                          # LHPC's own words: a new wording there fails here
_QUIET = f"{_LATER} (GitHub API: no answer)"


@pytest.mark.parametrize("log, external", [
    (_refusal(_QUIET), True),
    (_refusal(_QUIET, f"{_LATER} (GitHub API: HTTP 403)", f"{_LATER} (GitHub API: HTTP 429)",
              f"{_LATER} (GitHub API: HTTP 503)"), True),
    (_refusal(_QUIET, "no binary for this target"), False),                       # one source has a real reason
    (_refusal("no binary for this target", _QUIET), False),
    (_refusal(f"{_LATER} (GitHub API: HTTP 401)"), False),
    (_refusal(_LATER), False),                                                    # the API answered, not usefully
    (_refusal(), False),                                                          # no reason at all
    (_refusal(_QUIET, head="another run holds the lock."), False),
    (_refusal(_QUIET) + "ERR   it did not start\n", False),                       # the last ERR line decides
    ("ERR   an earlier failure\n" + _refusal(_QUIET), True),
    (f"  [warn] kiss: {_QUIET}\nERR   auto-install finished with failures\n", False),
])
def test_a_refused_auto_install_is_external_only_when_githubs_missing_answer_is_every_reason(tmp_path, log, external):
    f = tmp_path / "block.log"
    f.write_text(log)
    p = subprocess.run([sys.executable, str(CLASSIFY), "doc-run-block-006", str(f)], capture_output=True, text=True,
                       check=False)
    want = f"EXTERNAL-UNAVAILABLE what=doc-run-block-006\nsource 'src/s0': exact binary resolution failed — {_QUIET}\n"
    assert (p.returncode, p.stdout) == ((0, want) if external else (1, "")), p


# apt's own line forms of each network or server why (an E: of the package fetch; a W: of the index fetch before a
# resolution E:, rule (b)); each is a transfer, a 404 of the same form is not.
APT_WHYS = ["Temporary failure resolving 'deb.debian.org'",
            "Could not connect to deb.debian.org:80 (151.101.2.132), connection timed out",
            "Connection timed out [IP: 151.101.2.132 80]",
            "Connection failed [IP: 151.101.2.132 80]",
            "503  Service Unavailable [IP: 151.101.2.132 80]"]


@pytest.mark.parametrize("why", APT_WHYS)
@pytest.mark.parametrize("form", ["E: Failed to fetch http://deb.debian.org/debian/pool/main/z/zstd/zstd_1.5.7_amd64.deb"
                                  "  {why}\nE: Unable to fetch some archives, maybe run apt-get update or try with "
                                  "--fix-missing?\n",
                                  "W: Failed to fetch http://deb.debian.org/debian/dists/trixie/InRelease  {why}\n"
                                  "E: Unable to locate package zstd\n"])
def test_every_apt_network_why_is_a_transfer(tmp_path, form, why):
    f = tmp_path / "block.log"
    f.write_text(form.format(why=why))
    p = subprocess.run([sys.executable, str(CLASSIFY), "doc-run-block-003", str(f)], capture_output=True, text=True,
                       check=False)
    assert p.returncode == 0 and p.stdout.splitlines()[0] == "EXTERNAL-UNAVAILABLE what=doc-run-block-003", p


def test_a_classifier_that_cannot_run_still_ends_the_run_with_a_verdict(tmp_path):
    """A crash of classify.py (here: python3 fails for it) leaves the block's own DOC-RUN-FAILED line first."""
    drv = tmp_path / "driver"
    drv.mkdir()
    (drv / "classifyfail").write_text("")
    p, _, _ = _run(tmp_path, page(FETCH, CLONE, "echo error: boom; exit 4"))
    assert p.returncode == 4 and p.stdout.splitlines()[0] == "DOC-RUN-FAILED block=003 rc=4", p.stdout + p.stderr


def test_a_step_log_path_with_a_quote_is_read_whole(tmp_path):
    step = tmp_path / "guest" / "home" / "it's" / "build-x.log"
    block = (f"mkdir -p \"{step.parent}\"\n"
             f"echo \"fatal: unable to access 'https://h.invalid/': Could not resolve host: h.invalid\" > \"{step}\"\n"
             f"echo \"  [failed] build x (rc 1, log {step})\"\nexit 1")
    p, _, ev = _run(tmp_path, page(FETCH, CLONE, block))
    assert p.returncode == 75, p.stdout + p.stderr
    assert (ev / "step-003.log").read_text() == (
        "fatal: unable to access 'https://h.invalid/': Could not resolve host: h.invalid\n")


def test_the_typed_line_is_dropped_by_lhpcs_own_pattern_object(tmp_path):
    """classify.py uses build_regression.TYPED_BUILD_FAILURE itself: a line that pattern does not match is kept (so a
    drifted copy would show), and the step log a typed line names is the one it reads."""
    spec = importlib.util.spec_from_file_location("doc_run_classify", CLASSIFY)
    classify = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(classify)
    from lhpc.core import build_regression as br
    assert classify.br.TYPED_BUILD_FAILURE.pattern == br.TYPED_BUILD_FAILURE.pattern
    typed = "  [failed] build x (rc 1, log /l/build-x.log)\n"
    assert classify.step_log("noise\n" + typed) == "/l/build-x.log"
    assert classify.external("w", "error: boom\n" + typed) == ""                       # dropped: error: decides
    kept = "  [failed] build x (rc 1, logfile /l/build-x.log) fatal: Could not resolve host: h\n"
    assert classify.step_log(kept) == "" and classify.external("w", kept) != ""      # kept: not the typed form


# --- (b) mirror prefetch, (c) the driver host, (d) staging ------------------------------------------------------

def test_a_mirror_fetch_that_ran_out_on_a_transfer_is_external_with_no_guest_contact(tmp_path):
    p, g, _ = _run(tmp_path, page(FETCH, CLONE), gitmode="dns")
    assert p.returncode == 75, p.stdout + p.stderr
    assert p.stdout.splitlines()[0] == f"EXTERNAL-UNAVAILABLE what=doc-run-mirror-{first_name()}"
    assert "Could not resolve host: github.com" in p.stdout.splitlines()[1] and calls(g) == []


def test_a_mirror_fetch_that_failed_otherwise_is_a_failure_with_no_guest_contact(tmp_path):
    p, g, _ = _run(tmp_path, page(FETCH, CLONE), gitmode="notfound")
    assert p.returncode == 1 and p.stdout.splitlines()[0] == f"DOC-RUN-FAILED stage=mirror-{first_name()} rc=128"
    assert calls(g) == []


@pytest.mark.parametrize("idmode, host_id, stop, guest_calls", [
    ("host", "driver-id\n", "STOP: DOC_RUN_SSH reaches this host", ["cat /etc/machine-id"]),     # the same id
    ("empty", "driver-id\n", "STOP: cannot read the target's machine-id", ["cat /etc/machine-id"]),
    ("fail", "driver-id\n", "STOP: cannot read the target's machine-id", ["cat /etc/machine-id"]),
    ("guest-id", "", "STOP: cannot read this host's machine-id", []),                # nothing to compare with
    ("guest-id", None, "STOP: cannot read this host's machine-id", []),
])
def test_a_guest_that_is_not_provably_another_host_gets_no_write(tmp_path, idmode, host_id, stop, guest_calls):
    p, g, ev = _run(tmp_path, page(FETCH, CLONE), idmode=idmode, host_id=host_id)
    assert p.returncode == 2 and p.stdout.splitlines()[0] == stop, p.stdout + p.stderr
    assert [c.split("\t")[0] for c in calls(g)] == guest_calls
    assert (ev / "mirrors" / first_name()).is_dir()                      # the prefetch ran before the guard
    assert sorted(x.name for x in (g / "home").iterdir()) == [".profile"]   # no block ran, nothing was written


@pytest.mark.parametrize("msfail, stage", [("list", "mirror-list"), ("name", f"mirror-name ({LHPC})")])
def test_a_mirror_list_or_name_that_fails_is_a_failure_with_its_stage_first(tmp_path, msfail, stage):
    p, g, _ = _run(tmp_path, page(FETCH, CLONE), msfail=msfail)
    assert p.returncode == 1 and p.stdout.splitlines()[0] == f"DOC-RUN-FAILED stage={stage}", p.stdout + p.stderr
    assert calls(g) == []


def test_a_driver_python_that_writes_crlf_still_clones_the_plain_remotes(tmp_path):
    p, _, ev = _run(tmp_path, page(FETCH, CLONE), crlf=True, manifest=None)       # unset: the shipped manifest
    assert p.returncode == 0, p.stdout + p.stderr
    listed = subprocess.run([sys.executable, str(MS), "list", str(REPO / "lhpc" / "data" / "manifest.example.toml")],
                            capture_output=True, text=True, check=True).stdout.split()
    want = [LHPC, *listed]
    # bytes: a text read would turn a CR into a line end
    assert (ev / "remotes.txt").read_bytes() == "".join(f"{r}\n" for r in want).encode()
    log = (tmp_path / "driver" / "git.log").read_bytes().decode().split("\n")
    cloned = [ln.split(" ")[-2] for ln in log if ln.startswith("clone ")]
    assert cloned == want


def test_the_gitconfig_call_keeps_the_guest_path_from_git_bash_rewriting(tmp_path):
    p, g, _ = _run(tmp_path, page(FETCH, CLONE))
    assert p.returncode == 0, p.stdout + p.stderr
    assert (tmp_path / "driver" / "msys.log").read_text() == f"MSYS2_ARG_CONV_EXCL={g / 'home'}\n"


def test_an_evidence_dir_of_an_earlier_run_is_a_stop_first(tmp_path):
    (tmp_path / "ev" / "blocks").mkdir(parents=True)
    p, g, _ = _run(tmp_path, page(FETCH, CLONE))
    assert p.returncode == 2 and p.stdout.splitlines()[0] == (
        f"STOP: {tmp_path / 'ev'}/blocks exists (an evidence dir of an earlier run)"), p.stdout + p.stderr
    assert calls(g) == []


def test_with_a_good_id_the_staging_follows_the_guard_and_precedes_the_blocks(tmp_path):
    p, g, _ = _run(tmp_path, page(FETCH, CLONE))
    assert p.returncode == 0, p.stdout + p.stderr
    cs = [c.split("\t")[0] for c in calls(g)]
    order = [cs.index("cat /etc/machine-id"),
             next(i for i, c in enumerate(cs) if "tar -xf - -C doc-run/mirrors" in c),
             cs.index("cat >> .gitconfig"), cs.index("bash -l -eo pipefail doc-run/001.sh")]
    assert order == sorted(order)


@pytest.mark.parametrize("kw, stage", [
    ({"fail_on": "tar -xf - -C doc-run/mirrors"}, "staging-{name} rc=1"),
    ({"configfail": True}, "staging-config rc=1"),
    ({"fail_on": "cat >> .gitconfig"}, "staging-gitconfig rc=1"),
])
def test_a_staging_failure_is_a_failure_and_no_block_runs(tmp_path, kw, stage):
    p, g, _ = _run(tmp_path, page(FETCH, CLONE), **kw)
    assert p.returncode == 1, p.stdout + p.stderr
    assert p.stdout.splitlines()[0] == f"DOC-RUN-FAILED stage={stage.format(name=first_name())}"
    block_files = [c for c in calls(g) if c.startswith("mkdir -p doc-run && cat > doc-run/")]
    assert "EXTERNAL" not in p.stdout and runs(g) == [] and block_files == []


# --- (e) the apt and pip stages and the page apt bound ------------------------------------------------------------

UPDATE = "sudo timeout -k 10 300 apt-get update -o APT::Update::Error-Mode=any"
DRY = "bash doc-run/stage/bootstrap-deps.sh --dry-run"
DOWNLOAD = "sudo timeout -k 10 300 apt-get install --download-only -y --no-install-recommends zstd nginx python3-venv"
PIP_DL = ("timeout -k 10 300 bash -c 'python3 -m venv doc-run/stage/pip && doc-run/stage/pip/bin/pip download "
          "--require-hashes --no-deps -r doc-run/stage/requirements.txt -d doc-run/stage/wheels'")
BOUND = "/etc/apt/apt.conf.d/99doc-run-bound"
BOUND_WRITE = f"sudo sh -c 'test ! -e {BOUND} && cat > {BOUND}.new && mv {BOUND}.new {BOUND}'"
BOUND_RM = f"sudo rm -f {BOUND}"
BOUND_CONF = 'Acquire::http::Timeout "30";\nAcquire::https::Timeout "30";\nAcquire::Retries "0";\n'
STAGE_CALLS = {UPDATE, DRY, DOWNLOAD, PIP_DL, BOUND_WRITE, BOUND_RM}
PIP_BLOCK = "pip install --require-hashes -r x"
INDEX_DNS = ("E: Failed to fetch http://deb.debian.org/debian/dists/trixie/InRelease  Could not resolve "
             "'deb.debian.org'\n")
ARCHIVE_DNS = ("E: Failed to fetch http://deb.debian.org/debian/pool/main/n/nginx/nginx_1.26.3-3_amd64.deb  Could not "
               "resolve 'deb.debian.org'\nE: Unable to fetch some archives, maybe run apt-get update or try with "
               "--fix-missing?\n")


def _answer(tmp_path, step: str, rcs: str, out: str = "") -> None:
    """The fake guest's answers to a stage command, one per call in order ("ok" or an rc; later calls "ok")."""
    g = tmp_path / "guest"
    g.mkdir(exist_ok=True)
    (g / f"answer-{step}").write_text("\n".join(rcs.split()) + "\n")
    (g / f"out-{step}").write_text(out)


def _cmds(g: Path) -> list[str]:
    return [c.split("\t")[0] for c in calls(g)]


def _at(cs: list[str], cmd: str) -> int:
    """The position of the first call `cmd`; its absence is an assertion failure."""
    assert cmd in cs, f"no guest call {cmd!r}"
    return cs.index(cmd)


def _run_of(n: str) -> str:
    return f"bash -l -eo pipefail doc-run/{n}.sh"


def test_the_apt_stage_fetches_the_lists_and_the_dry_runs_set_before_the_first_apt_block(tmp_path):
    p, g, _ = _run(tmp_path, page(FETCH, CLONE, "echo three", "sudo apt-get update", "sudo apt-get install -y x"))
    assert p.returncode == 0, p.stdout + p.stderr
    cs = _cmds(g)
    write = "mkdir -p doc-run/stage && cat > doc-run/stage/bootstrap-deps.sh"
    at = _at(cs, write)
    # after the staging and the blocks before it, right before the first apt block's own calls, each call once
    assert _at(cs, "cat >> .gitconfig") < _at(cs, _run_of("003")) < at
    assert cs[at:at + 5] == [write, UPDATE, DRY, DOWNLOAD, "mkdir -p doc-run && cat > doc-run/004.sh"]
    assert [c for c in cs if c in (write, UPDATE, DRY, DOWNLOAD)] == [write, UPDATE, DRY, DOWNLOAD]
    assert (g / "home" / "doc-run" / "stage" / "bootstrap-deps.sh").read_bytes() == (REPO / "bootstrap-deps.sh").read_bytes()


@pytest.mark.parametrize("blocks, before", [
    ((FETCH, CLONE, "echo three"), None),                                       # no apt line: no stage
    ((FETCH, CLONE, "sudo bash bootstrap-deps.sh --spi-mode skip"), "003"),    # bootstrap-deps.sh alone is apt
    ((FETCH, "echo x apt-get-like", CLONE), None),                              # a word that only contains apt-get
])
def test_the_apt_stage_runs_only_before_a_block_that_runs_apt(tmp_path, blocks, before):
    p, g, _ = _run(tmp_path, page(*blocks))
    assert p.returncode == 0, p.stdout + p.stderr
    cs = _cmds(g)
    assert [r.split("\t")[0] for r in runs(g)] == [_run_of("001"), _run_of("002"), _run_of("003")]  # the blocks ran
    if before is None:
        assert not STAGE_CALLS & set(cs) and not (g / "home" / "doc-run" / "stage").exists()
    else:
        assert _at(cs, UPDATE) < _at(cs, DOWNLOAD) < _at(cs, _run_of(before))


@pytest.mark.parametrize("step, out", [("update", INDEX_DNS), ("download", ARCHIVE_DNS)])
def test_the_apt_stage_out_of_time_on_a_transfer_is_external_and_the_block_does_not_run(tmp_path, step, out):
    _answer(tmp_path, step, "100 100 100", out)
    p, g, ev = _run(tmp_path, page(FETCH, CLONE, "sudo apt-get update"))
    assert p.returncode == 75, p.stdout + p.stderr
    decisive = " ".join(out.splitlines()[0].split())
    assert p.stdout.splitlines() == ["EXTERNAL-UNAVAILABLE what=doc-run-stage-apt", decisive]
    cs = _cmds(g)
    stage_cmd = UPDATE if step == "update" else DOWNLOAD
    assert cs.count(stage_cmd) == 3                      # BACKOFF_WAITS "0 0", TOTAL 0: three attempts, then out
    assert _run_of("003") not in cs and "backoff:" in (ev / "stage-apt.log").read_text()


@pytest.mark.parametrize("step, rc, out", [
    # the dry-run fetches nothing: its failure is the stage's, even with an index line that reads like a transfer
    ("dry", 5, "W: Failed to fetch http://deb.debian.org/debian/dists/trixie/InRelease  Could not resolve "
               "'deb.debian.org'\nE: Unable to locate package zstd\nERROR: dry-run: apt could not resolve the "
               "declared package set (see above).\n"),
    ("download", 100, "E: Unable to locate package x\n"),                # a decisive line that is no transfer
])
def test_an_apt_stage_failure_that_is_no_transfer_is_a_failure(tmp_path, step, rc, out):
    _answer(tmp_path, step, f"{rc} {rc} {rc}", out)
    p, g, _ = _run(tmp_path, page(FETCH, CLONE, "sudo apt-get update", "echo four"))
    assert p.returncode == 1, p.stdout + p.stderr
    assert p.stdout.splitlines()[0] == f"DOC-RUN-FAILED stage=stage-apt rc={rc}"
    assert "EXTERNAL" not in p.stdout and len(runs(g)) == 2


@pytest.mark.parametrize("kw, blocks, verdict, transfer", [
    ({"answer": ("dry", "0", "")}, ("sudo apt-get update",), "stage=stage-apt (the dry-run names no package)",
     DOWNLOAD.split(" -y ")[0]),                                            # any download call, whatever its set
    ({"fail_on": "cat > doc-run/stage/bootstrap-deps.sh"}, ("sudo apt-get update",),
     "stage=stage-apt (the script was not written)", UPDATE),
    ({"fail_on": "cat > doc-run/stage/requirements.txt"}, (PIP_BLOCK,), "stage=stage-pip (the lock was not written)",
     PIP_DL),
])
def test_a_stage_that_cannot_prepare_its_transfer_is_a_failure_and_the_block_does_not_run(tmp_path, kw, blocks,
                                                                                            verdict, transfer):
    if "answer" in kw:
        _answer(tmp_path, *kw.pop("answer"))                # rc 0 with no `Inst` line
    p, g, _ = _run(tmp_path, page(FETCH, CLONE, *blocks), **kw)
    assert p.returncode == 1, p.stdout + p.stderr
    assert p.stdout.splitlines()[0] == f"DOC-RUN-FAILED {verdict}"
    cs = _cmds(g)
    assert not any(_run_of("003") in c for c in cs)
    assert not any(c.startswith(transfer) for c in cs)      # rule-10: an absence, any call that starts like the transfer


def test_the_pip_stage_runs_right_before_the_pip_block_which_alone_reads_only_the_wheels(tmp_path):
    p, g, _ = _run(tmp_path, page(FETCH, CLONE, "echo three", PIP_BLOCK, "echo five"))
    assert p.returncode == 0, p.stdout + p.stderr
    home = g / "home"
    prefix = f"PIP_NO_INDEX=1 PIP_FIND_LINKS={home}/doc-run/stage/wheels "
    cs = _cmds(g)
    at = _at(cs, PIP_DL)
    assert cs[at - 1:at + 3] == ["mkdir -p doc-run/stage && cat > doc-run/stage/requirements.txt", PIP_DL,
                                 "mkdir -p doc-run && cat > doc-run/004.sh", prefix + _run_of("004")]
    assert [r.split("\t")[0] for r in runs(g)] == [
        _run_of("001"), _run_of("002"), _run_of("003"), prefix + _run_of("004"), _run_of("005")]
    assert (home / "doc-run" / "stage" / "requirements.txt").read_bytes() == (REPO / "requirements.txt").read_bytes()
    # pip's own environment settings reach the block's processes
    assert f"pip {PIP_BLOCK[4:]} PIP_NO_INDEX=1 PIP_FIND_LINKS={home}/doc-run/stage/wheels" in (
        g / "tools.log").read_text().splitlines()


def test_the_pip_stage_out_of_time_on_a_transfer_is_external_and_the_block_does_not_run(tmp_path):
    out = (SHORT + "'NewConnectionError('<pip._vendor.urllib3.connection.HTTPSConnection object at 0x7f>: Failed to "
           "establish a new connection: [Errno -2] Name or service not known')': /simple/blinker/\n"
           "ERROR: Could not find a version that satisfies the requirement blinker==1.9.0 (from versions: none)\n"
           "ERROR: No matching distribution found for blinker==1.9.0\n")
    _answer(tmp_path, "pip", "1 1 1", out)
    p, g, _ = _run(tmp_path, page(FETCH, CLONE, PIP_BLOCK))
    assert p.returncode == 75, p.stdout + p.stderr
    assert p.stdout.splitlines()[0] == "EXTERNAL-UNAVAILABLE what=doc-run-stage-pip"
    cs = _cmds(g)
    assert cs.count(PIP_DL) == 3 and not any(_run_of("003") in c for c in cs)


def test_two_pip_blocks_are_a_deviation_with_no_guest_call(tmp_path):
    p, g, _ = _run(tmp_path, page(FETCH, CLONE, PIP_BLOCK, "pip install --require-hashes -r y"))
    assert p.returncode == 1, p.stdout + p.stderr
    assert p.stdout.splitlines()[0] == (
        "DOC-RUN-FAILED stage=deviation (2 blocks with 'pip install --require-hashes', not at most one)")
    assert calls(g) == []


@pytest.mark.parametrize("step, what, rcs", [
    ("update", "apt", "124 124 124"),
    ("download", "apt", "124 124 124"),
    ("pip", "pip", "124 124 124"),
    ("update", "apt", "137 137 137"),                    # timeout's KILL after the grace: the same verdict
])
def test_a_stage_attempt_that_ran_past_its_bound_is_external_with_the_timeout_line(tmp_path, step, what, rcs):
    _answer(tmp_path, step, rcs)
    p, g, _ = _run(tmp_path, page(FETCH, CLONE, "sudo apt-get update", PIP_BLOCK))
    assert p.returncode == 75, p.stdout + p.stderr
    assert p.stdout.splitlines() == [f"EXTERNAL-UNAVAILABLE what=doc-run-stage-{what}", "timeout: no end within 300 s"]
    blocked = "003" if what == "apt" else "004"
    assert not any(_run_of(blocked) in c for c in _cmds(g))


def test_a_stage_attempt_that_ran_past_its_bound_once_is_ridden_out(tmp_path):
    _answer(tmp_path, "update", "124 ok")
    p, g, _ = _run(tmp_path, page(FETCH, CLONE, "sudo apt-get update"))
    assert p.returncode == 0 and p.stdout.splitlines()[0] == "DOC-RUN-OK blocks=3", p.stdout + p.stderr
    assert _cmds(g).count(UPDATE) == 2


def test_the_page_apt_blocks_run_with_the_apt_bound_written_right_before_and_removed_right_after(tmp_path):
    p, g, _ = _run(tmp_path, PAGE.read_text())
    assert p.returncode == 0, p.stdout + p.stderr
    cs = _cmds(g)
    for n in ("001", "002", "003"):                      # the page's apt-get / bootstrap-deps.sh blocks
        at = _at(cs, _run_of(n))
        tail = ["rm -f .curlrc"] if n == "001" else []   # 001 also fetches: its .curlrc goes first
        assert cs[at - 1:at + 2 + len(tail)] == [BOUND_WRITE, _run_of(n), *tail, BOUND_RM]
    assert cs.count(BOUND_WRITE) == cs.count(BOUND_RM) == 3           # none around blocks 004-007
    assert _at(cs, DOWNLOAD) < _at(cs, BOUND_WRITE)                  # after the apt stage
    assert [r.split("\t")[2] for r in runs(g)] == ["bound=yes", "bound=yes", "bound=yes", "bound=no", "bound=no",
                                                    "bound=no"]
    assert (g / "bound-writes").read_text() == BOUND_CONF * 3 and not (g / "bound").exists()


def test_a_page_without_apt_gets_no_apt_bound(tmp_path):
    p, g, _ = _run(tmp_path, page(FETCH, CLONE, PIP_BLOCK))
    assert p.returncode == 0, p.stdout + p.stderr
    assert [r.split("\t")[0] for r in runs(g)] == [                     # the blocks ran, none with the drop-in
        _run_of("001"), _run_of("002"), f"PIP_NO_INDEX=1 PIP_FIND_LINKS={g / 'home'}/doc-run/stage/wheels {_run_of('003')}"]
    assert BOUND_WRITE not in _cmds(g) and BOUND_RM not in _cmds(g)


def test_an_apt_bound_that_cannot_be_written_is_a_failure_and_the_block_does_not_run(tmp_path):
    p, g, _ = _run(tmp_path, PAGE.read_text(), fail_on="sudo sh -c 'test ! -e")
    assert p.returncode == 1, p.stdout + p.stderr
    assert p.stdout.splitlines()[0] == "DOC-RUN-FAILED stage=apt-bound block=001"
    cs = _cmds(g)
    assert _run_of("001") not in cs and BOUND_RM not in cs
    assert cs[-1] == "rm -f .curlrc"                     # block 001 also fetches: its .curlrc does not stay


def test_an_existing_apt_bound_is_refused_never_overwritten(tmp_path):
    (tmp_path / "guest").mkdir()
    (tmp_path / "guest" / "bound").write_text("a guest's own\n")
    p, g, _ = _run(tmp_path, PAGE.read_text())
    assert p.returncode == 1, p.stdout + p.stderr
    assert p.stdout.splitlines()[0] == "DOC-RUN-FAILED stage=apt-bound block=001"
    cs = _cmds(g)
    assert _run_of("001") not in cs and BOUND_RM not in cs
    assert (g / "bound").read_text() == "a guest's own\n" and not (g / "bound-writes").exists()


def test_a_failing_apt_block_still_removes_the_apt_bound_then_ends_with_its_own_verdict(tmp_path):
    p, g, _ = _run(tmp_path, PAGE.read_text(), fail_on=_run_of("002"))
    assert p.returncode == 1, p.stdout + p.stderr
    assert p.stdout.splitlines()[0] == "DOC-RUN-FAILED block=002 rc=1"
    cs = _cmds(g)
    at = _at(cs, _run_of("002"))
    assert cs[at + 1:at + 2] == [BOUND_RM] and not (g / "bound").exists()


def test_an_apt_bound_that_cannot_be_removed_ends_the_run(tmp_path):
    p, g, _ = _run(tmp_path, PAGE.read_text(), fail_on=BOUND_RM)
    assert p.returncode == 1, p.stdout + p.stderr
    assert p.stdout.splitlines()[0] == "DOC-RUN-FAILED stage=apt-bound block=001 (not removed)"
    assert _run_of("002") not in _cmds(g)


# --- the real page ----------------------------------------------------------------------------------------------

def _page_blocks() -> list[str]:
    return re.findall(r"^```bash\n(.*?)^```$", PAGE.read_text(), re.M | re.S)


def test_the_page_runs_as_written_and_extracts_with_its_anchors(tmp_path):
    for b in _page_blocks():
        assert not re.search(r"<[A-Za-z_-]+>", b) and "ssh " not in b and "tmux" not in b, b
    p = subprocess.run(["bash", str(DOC_RUN), "--extract-only", str(PAGE), FROM, str(tmp_path / "ev")],
                       capture_output=True, text=True, check=False)
    assert p.returncode == 0, p.stdout + p.stderr
    assert p.stdout.splitlines()[0] == f"DOC-RUN-OK extract-only blocks={len(_page_blocks())}"
    # on the fake guest: the apt stage before block 001 (its first apt-get line), the pip stage before block 004 (its
    # hashed pip line), which alone runs with pip's no-index settings
    p, g, _ = _run(tmp_path / "run", PAGE.read_text())
    assert p.returncode == 0 and p.stdout.splitlines()[0] == f"DOC-RUN-OK blocks={len(_page_blocks())}", p.stdout + p.stderr
    cs = _cmds(g)
    assert _at(cs, UPDATE) < _at(cs, DOWNLOAD) < _at(cs, _run_of("001"))
    assert _at(cs, _run_of("003")) < _at(cs, PIP_DL) < _at(cs, "mkdir -p doc-run && cat > doc-run/004.sh")
    assert [r.split("\t")[0] for r in runs(g) if "PIP_NO_INDEX" in r] == [
        f"PIP_NO_INDEX=1 PIP_FIND_LINKS={g / 'home'}/doc-run/stage/wheels {_run_of('004')}"]


def test_the_page_installs_curl_before_its_first_curl_line():
    lines = [ln.strip() for b in _page_blocks() for ln in b.splitlines()]
    curl_at = next(i for i, ln in enumerate(lines) if ln.startswith("curl "))
    install_at = next((i for i, ln in enumerate(lines) if "apt-get install" in ln and "curl" in ln.split()), len(lines))
    assert install_at < curl_at, lines[:curl_at + 1]


def test_the_pages_lhpc_block_is_the_pi_install_manual_block():
    readme = (REPO / "docs" / "install-pi.md").read_text()
    manual = re.search(r"<summary><em>Manual — clone / .*?^```bash\n(.*?)^```$", readme, re.M | re.S).group(1)
    assert manual in _page_blocks()


def test_install_pc_by_hand_installs_the_units():
    # The by-hand install ends like install.sh without --no-service: the Pi install page's own after-`--no-service`
    # line installs the console's units in step 4, before step 5's reboot starts them.
    readme = (REPO / "docs" / "install-pi.md").read_text()
    units = re.search(r"After `--no-service`:\n\n```bash\n(lhpc self-update --repair-integration[^\n#]*?)\s*(?:#.*)?\n```",
                      readme).group(1)
    blocks = _page_blocks()
    at = next(i for i, b in enumerate(blocks) if "lhpc bootstrap --yes" in b)
    assert units in blocks[at].splitlines()
    assert blocks.index("sudo reboot\n") == at + 1


@pytest.mark.parametrize("answer, ok", [("200", True), ("302", False), ("204", False), ("404", False)])
def test_the_webgui_block_passes_only_on_200(tmp_path, answer, ok):
    block = next(b for b in _page_blocks() if "http_code" in b)
    (tmp_path / "curl").write_text(f"#!/bin/sh\nprintf {answer}\n")
    (tmp_path / "curl").chmod(0o755)
    p = subprocess.run(["bash", "-eo", "pipefail", "-c", block], capture_output=True, text=True, check=False,
                       env={"PATH": f"{tmp_path}:/usr/bin:/bin"})
    assert (p.returncode == 0) is ok, p.stdout + p.stderr
    assert ("WebGUI answers 200" in p.stdout) is ok


def test_install_pc_counts_debian_and_only_flags_ubuntu():
    """The run's conclusion is the Debian 13 job's (the PC image's system); an Ubuntu 26.04 red only flags: its job
    continues on error, and no matrix row cancels another."""
    job = yaml.safe_load((repo_paths.REPO / ".github" / "workflows" / "install-pc.yml").read_text())["jobs"]["doc-run"]
    assert job.get("continue-on-error") == "${{ matrix.os == 'ubuntu2604' }}"
    assert {row["os"] for row in job["strategy"]["matrix"]["include"]} == {"debian13", "ubuntu2604"}
    assert job["strategy"]["fail-fast"] is False
