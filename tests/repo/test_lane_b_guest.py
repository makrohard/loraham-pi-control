"""The lane-B guest helpers (.github/lane-b/*.sh) as the jobs run them, against a stubbed guest: each must fail
closed without a VM (the reboot counts only with a new boot mark)."""
import os
import re
import subprocess

import pytest

import repo_paths

LANE = repo_paths.REPO / ".github" / "lane-b"
_B0, _B1 = "0f6a1c2e-1111-4a5b-8c9d-000000000000", "7d2e9b40-2222-4c6d-9e0f-111111111111"
_READ = "cat /proc/sys/kernel/random/boot_id /proc/1/stat"             # guest.sh's boot_mark


def _boot(boot_id, start, cpu=14):
    """What the guest answers to _READ: PID 1 started at `start` and has used `cpu` ticks so far."""
    return f"{boot_id}\n1 (init (x) y) S 0 1 1 0 -1 4194560 10 11 12 13 {cpu} 15 16 17 20 0 1 0 {start} 23068672 2920"


def _wait_reboot(tmp_path, answers, bound):
    """guest.sh's wait_reboot against a stubbed guest: each ssh call takes the next (rc, value) answer (the last one
    repeats); sleep is a no-op, so the bound is reached by the clock only when it is 0."""
    (tmp_path / "answers").write_text("".join(f"{rc} {v}".replace("\n", "\\n") + "\n" for rc, v in answers))
    script = f"""set -euo pipefail
WORK={tmp_path}; EV={tmp_path}; . {LANE / "guest.sh"}
sleep() {{ :; }}
g() {{ local n a; n=$(( $(cat {tmp_path}/n 2>/dev/null || echo 0) + 1 )); echo "$n" > {tmp_path}/n   # g runs in $( )
      a=$(sed -n "${{n}}p" {tmp_path}/answers); [ -n "$a" ] || a=$(tail -n 1 {tmp_path}/answers)
      [ "${{a%% *}}" = 0 ] || return "${{a%% *}}"; printf '%b\\n' "${{a#* }}"; }}
b=$(wait_reboot {bound} "{_B0} 9"); echo "after=$b"
"""
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)


@pytest.mark.parametrize("answers, bound, after", [
    ([(0, _boot(_B0, 9, cpu=99))], 0, None),                    # the same boot answers: no reboot happened
    ([(255, ""), (255, "")], 0, None),                          # no answer at all: not a reboot either
    ([(255, ""), (0, _boot(_B0, 9)), (255, ""), (0, _boot(_B1, 9))], 600, f"{_B1} 9"),    # down, the old boot still, a new one
    ([(0, _boot(_B0, 9)), (0, _boot(_B0, 7001))], 600, f"{_B0} 7001"),    # WSL2: the shared kernel stays, PID 1 is new
    ([(0, "")], 0, None), ([(0, _B1)], 0, None),                # an empty or half read is no boot mark
    ([(0, _boot(_B1, 7001).partition("01 23068672")[0])], 0, None),    # cut inside the start time: 70
    ([(0, _boot(_B0, 9).partition("\n")[2])], 0, None),         # no boot id
    ([(0, _boot("", 9))], 0, None), ([(0, _boot(_B1[:2], 9))], 0, None), ([(0, _boot(_B1 + "0", 9))], 0, None),    # no whole boot id
    ([(0, _boot(_B1, 9).replace("\n1 (", "\n12 ("))], 0, None), ([(0, _boot(_B1, "9x"))], 0, None),    # not PID 1; no number
])
def test_the_reboot_counts_only_with_a_new_boot_mark(tmp_path, answers, bound, after):
    p = _wait_reboot(tmp_path, answers, bound)
    if after is None:
        assert p.returncode != 0 and "after=" not in p.stdout, p.stdout + p.stderr
    else:
        assert p.returncode == 0 and f"after={after}\n" in p.stdout, p.stdout + p.stderr


def test_the_boot_mark_reads_what_a_real_kernel_answers(tmp_path):
    """boot_mark with this host as the guest."""
    script = f"set -euo pipefail; WORK={tmp_path}; . {LANE / 'guest.sh'}; g() {{ bash -c \"$*\"; }}; boot_mark"
    p = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)
    boot_id = open("/proc/sys/kernel/random/boot_id").read().strip()
    start = open("/proc/1/stat").read().rpartition(")")[2].split()[22 - 3]
    assert (p.returncode, p.stdout) == (0, f"{boot_id} {start}\n"), p.stderr


def test_every_guest_call_and_copy_ends_on_a_silent_guest(tmp_path):
    """g and gcp as the jobs call them, with ssh and scp stubbed to record their argv one argument per line: the
    keepalive options sit right after the program, before every other option and the destination, so a guest silent
    ~180 s ends the call."""
    script = f"""set -euo pipefail
WORK={tmp_path}; EV={tmp_path}; . {LANE / "guest.sh"}
ssh() {{ printf '%s\\n' "== ssh" "$@" >> {tmp_path}/argv; }}; scp() {{ printf '%s\\n' "== scp" "$@" >> {tmp_path}/argv; }}
g true; gcp a.sh b.sh
"""
    p = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)
    assert p.returncode == 0, p.stdout + p.stderr
    alive = ["-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=18"]
    common = ["-q", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null"]
    assert (tmp_path / "argv").read_text().splitlines() == [
        "== ssh", *alive, *common, "-o", "ConnectTimeout=5", "-i", f"{tmp_path}/key", "-p", "2222", "lhpc@127.0.0.1",
        "true",
        "== scp", *alive, *common, "-i", f"{tmp_path}/key", "-P", "2222", "a.sh", "lhpc@127.0.0.1:b.sh"]


def _wait_up(tmp_path, state, rc, shifting_clock=False):
    """guest.sh's wait_up against a stubbed guest whose remote shell runs the job's own command with a systemctl that
    prints `state` and exits `rc`; bound 0, so a state it does not accept fails at once. `shifting_clock`: `date`
    answers 1000, then 1001 (a second boundary between wait_up's two reads; a file counter, as date runs in $( ))."""
    clock = (f"""date() {{ local n; n=$(cat {tmp_path}/clock 2>/dev/null || echo 0); echo $((n + 1)) > {tmp_path}/clock
          [ "$n" = 0 ] && echo 1000 || echo 1001; }}""" if shifting_clock else "")
    script = f"""set -euo pipefail
WORK={tmp_path}; EV={tmp_path}; . {LANE / "guest.sh"}
sleep() {{ :; }}
{clock}
g() {{ bash -c 'systemctl() {{ echo {state}; return {rc}; }}; '"$*"; }}
u=$(wait_up 0); echo "up=$u"
"""
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)


@pytest.mark.parametrize("state, rc, up, shifting_clock", [
    ("running", 0, True, False), ("degraded", 1, True, False),   # what systemctl is-system-running answers when up
    ("running", 0, True, True),                     # the elapsed seconds are not what this proves (G1-LBS-3 B5)
    ("running", 7, False, False),                   # it printed "running" but failed: not up (G1-LBS-2 B1)
    ("degraded", 0, False, False), ("starting", 1, False, False), ("", 255, False, False),
])
def test_the_guest_is_up_only_on_the_status_systemctl_gives_with_that_state(tmp_path, state, rc, up, shifting_clock):
    p = _wait_up(tmp_path, state, rc, shifting_clock)
    if up:
        assert p.returncode == 0 and re.search(rf"^up=\d+ {state}$", p.stdout, re.M), p.stdout + p.stderr
    else:
        assert p.returncode != 0 and "up=" not in p.stdout, p.stdout + p.stderr


def test_the_reboot_step_reads_the_boot_mark_before_and_waits_for_a_new_one():
    lines = (LANE / "topic.sh").read_text().splitlines()
    at = [next(i for i, ln in enumerate(lines) if ln.startswith(s)) for s in (
        'b0=$(boot_mark) || fail', "t0=$(now); g 'sudo systemctl reboot'",
        'b1=$(wait_reboot "$BOUND" "$b0") || fail')]
    assert at == sorted(at) and at[2] == at[1] + 1


def _guest_install(tmp_path, frm, block, doc="README.md"):
    """guest-install.sh as the guest runs it, against stubs: curl writes a no-op bootstrap, sudo runs its command, the
    clone already exists, and the manual block of the install doc `doc` is `block` (after its clone line)."""
    home, bin_ = tmp_path / "home", tmp_path / "bin"
    src = home / "loraham-pi-control" / "src" / "loraham-pi-control"
    (src / ".git").mkdir(parents=True)
    (src / doc).parent.mkdir(parents=True, exist_ok=True)
    (src / doc).write_text("### Manual — clone / venv / bootstrap\n\n```bash\n"
                                   "git clone https://github.com/makrohard/loraham-pi-control.git x\n" + block + "\n```\n")
    bin_.mkdir()
    stubs = {"curl": 'while [ $# -gt 1 ]; do [ "$1" = -o ] && echo true > "$2"; shift; done',
             "sudo": 'exec "$@"', "git": 'echo stub'}
    for name, body in stubs.items():
        (bin_ / name).write_text(f"#!/bin/bash\n{body}\n")
        (bin_ / name).chmod(0o755)
    p = subprocess.run(["bash", str(LANE / "guest-install.sh"), frm], capture_output=True, text=True, check=False,
                       cwd=home, env={"HOME": str(home), "PATH": f"{bin_}:/usr/bin:/bin"})
    return p, (home / ".local" / "bin" / "lhpc").is_symlink()


def test_the_lane_adds_no_cli_link_to_the_commits_block(tmp_path):
    # A commit whose block does not make the link keeps that defect visible: the job's PATH check then fails.
    p, is_link = _guest_install(tmp_path, "7da3c7dff23f9bc5ad7dbf61b53dfa857ebd56be", "true")
    assert p.returncode == 0 and not is_link, p.stdout + p.stderr


@pytest.mark.parametrize("doc", ["README.md", "docs/install-pi.md"])
def test_the_install_runs_the_block_of_the_commits_install_doc(tmp_path, doc):
    # The manual install moved from README.md to docs/install-pi.md in 0.15.1; a FROM of either shape installs, and the
    # guest links the file it read as ~/install-doc.md for topic.sh's units line.
    p, _ = _guest_install(tmp_path, "7da3c7dff23f9bc5ad7dbf61b53dfa857ebd56be", "touch block-ran", doc)
    home = tmp_path / "home"
    assert p.returncode == 0 and (home / "block-ran").is_file(), p.stdout + p.stderr
    link = home / "install-doc.md"
    assert link.is_symlink() and os.readlink(link) == str(home / "loraham-pi-control/src/loraham-pi-control" / doc)


@pytest.mark.parametrize("frm", ["v0.13.2", "7da3c7df", "main"])
def test_the_install_takes_a_full_commit_sha_only(tmp_path, frm):
    p, _ = _guest_install(tmp_path, frm, "true")
    assert p.returncode == 2 and "usage" in p.stderr


def test_the_lane_needs_no_state_of_main():
    # G2-LBS F3: a guard on main's commit stopped every job once main moved. The job's only input is FROM, a commit.
    text = {p.name: p.read_text() for p in LANE.glob("*.sh")}
    assert not {n for n, t in text.items() if re.search(r"\b[0-9a-f]{40}\b|origin/main|ls-remote", t)}


def _topic(tmp_path, fault):
    """topic.sh as the job runs it, with the VM steps stubbed and every ssh answer from a stub guest; `fault` names the
    one observation whose ssh call fails (rc 255). The units line comes only from ~/install-doc.md, the install doc
    guest-install.sh linked there."""
    ws = tmp_path / "ws"
    (ws / ".github" / "lane-b").mkdir(parents=True)
    (ws / ".github" / "scripts").mkdir()
    for name in ("topic.sh", "guest-install.sh", "sampler.sh"):
        (ws / ".github" / "lane-b" / name).write_text((LANE / name).read_text())
    (ws / ".github" / "scripts" / "lane_b.py").write_text((LANE.parent / "scripts" / "lane_b.py").read_text())
    (ws / ".github" / "lane-b" / "guest.sh").write_text((LANE / "guest.sh").read_text() + f"""
prepare() {{ :; }}; boot() {{ :; }}; gcp() {{ :; }}; start_samplers() {{ :; }}; collect_samples() {{ :; }}
wait_ssh() {{ echo 1; }}; wait_up() {{ echo "1 running"; }}; wait_reboot() {{ echo "{_B1} 9"; }}
g() {{ local c="$*" f={fault!r}
  case "$c" in
    "uname -m") echo aarch64;; "uname -r") echo 6.12.0-guest;; "cat /etc/os-release") echo VERSION_CODENAME=trixie;;
    "test -f /etc/rpi-issue"*) echo yes;; *"bash guest-install.sh "*) echo t_deps=1; echo t_install=1;;
    "{_READ}") [ "$f" = bootid ] && return 255; echo "{_boot(_B0, 9)}";;
    *"# installs the units' ~/install-doc.md") [ "$f" = unitsline ] && return 255; echo "lhpc self-update --repair-integration   # installs the units";;
    *"command -v lhpc"*) [ "$f" = commandv ] && return 255; echo /home/lhpc/.local/bin/lhpc;;
    *"is-active lhpc-web.service lhpc-nginx.service"*)
      if [ "$f" = isactive-rc ]; then   # the remote shell runs the job's own command; its systemctl prints both lines, rc 7
        bash -c 'systemctl() {{ echo active; echo active; return 7; }}; '"$c"; return; fi
      echo active; echo active; if [ "$f" = isactive ]; then return 255; fi;;
    *) [ "$f" = "${{c%% *}}" ] && return 255; :;;
  esac; }}
""")
    ev, work = tmp_path / "ev", tmp_path / "work"
    ev.mkdir(); work.mkdir()
    return subprocess.run(["bash", str(ws / ".github" / "lane-b" / "topic.sh"), "a" * 40], capture_output=True,
                          text=True, check=False, env={"PATH": "/usr/bin:/bin", "GITHUB_WORKSPACE": str(ws),
                                                       "WORK": str(work), "EV": str(ev)})


@pytest.mark.parametrize("fault", ["", "bootid", "unitsline", "commandv", "isactive", "isactive-rc"])
def test_a_failed_observation_is_never_a_pass(tmp_path, fault):
    # G2-LBS F5's class in the lane's own job: an ssh call that fails is a failure, whatever it printed first; and
    # (isactive-rc) a remote systemctl that prints both lines but fails is a failure too (G1-LBS-2 B1).
    p = _topic(tmp_path, fault)
    if fault:
        assert p.returncode != 0 and "ROW TOPIC: PASS" not in p.stdout, p.stdout + p.stderr
    else:
        assert p.returncode == 0 and "ROW TOPIC: PASS" in p.stdout, p.stdout + p.stderr
        measured = (tmp_path / "ev" / "measurements.txt").read_text().splitlines()
        assert {f"boot_id_before={_B0}", f"boot_id_after={_B1}"} <= set(measured)

