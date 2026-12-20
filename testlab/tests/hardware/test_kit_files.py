"""The hardware test line's tracked files carry no lab value: no box login (user, at sign, host) and no private LAN address.
The lab's own values live in testlab/hardware/lab.local.env, which git ignores."""
import pathlib
import re
import subprocess

import pytest

REPO = pathlib.Path(__file__).resolve().parents[3]

KIT = ("testlab/hardware", "testlab/tests/hardware")
# The login is assembled so that this file does not hold it.
LAB_VALUE = re.compile("lhpc" + r"@|(?<![\d.])(?:10\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])|192\.168)\.\d{1,3}\.\d{1,3}(?![\d.])")


def tracked():
    out = subprocess.run(["git", "ls-files", "--", *KIT], cwd=REPO, capture_output=True, text=True, check=True)
    return out.stdout.split()


def test_the_kit_files_are_tracked():
    files = tracked()
    assert "testlab/hardware/peer.py" in files and "testlab/hardware/hardware-proof.md" in files


def test_no_tracked_kit_file_holds_a_box_login_or_a_lan_address():
    hits = [f"{path}:{n}: {m.group(0)}" for path in tracked()
            for n, line in enumerate((REPO / path).read_text(errors="replace").splitlines(), 1)
            for m in LAB_VALUE.finditer(line)]
    assert hits == []


@pytest.mark.parametrize("text,hit", [
    ("ssh " + "lhpc" + "@box-h.example", True), ("10.0" + ".0.7", True), ("172.16" + ".4.1", True), ("172.31" + ".255.1", True),
    ("192.168" + ".1.5", True), ("192.0.2.10", False), ("172.32.0.1", False), ("meshtastic@r2", False),
    ("FREQ=433.174988", False), ("1.10.0.7.1", False),
])
def test_the_pattern_finds_a_login_and_private_addresses_only(text, hit):
    assert bool(LAB_VALUE.search(text)) is hit


def test_no_runner_reaches_the_manual_part():
    # Bench setup and reflash stay manual: no lane runs anything under testlab/hardware/manual/.
    runners = [REPO / "testlab/hardware" / name for name in ("rf-proof.sh", "fw-boxproof.sh")]
    assert [p.name for p in runners if "manual/" in p.read_text() or "manual\"" in p.read_text()] == []


# A call's failed end read as the probed negative (`rc != 0 or <the value test>`): a failed read must be named as that.
CONFLATED = re.compile(r"\b(returncode|rc)\s*!=\s*0\s+or\b")


def kit_code():
    return [p for p in tracked() if p.startswith("testlab/hardware/") and p.endswith((".py", ".sh"))]


def conflated(text):
    return [n for n, line in enumerate(text.splitlines(), 1) if CONFLATED.search(line)]


def test_the_conflation_pattern_finds_both_forms_only():
    assert conflated("if rc != 0 or cur not in ok:") == [1] and conflated("if t.returncode != 0 or d not in t.stdout:") == [1]
    assert conflated("if rc != 0:") == [] and conflated("if rc != 0 and x:") == []


def test_no_kit_read_takes_a_failed_call_for_its_value():
    # red-before (0abf45ea): rf-proof.sh's path read and mcset.py's three reads
    files = kit_code()
    assert {"testlab/hardware/rf-proof.sh", "testlab/hardware/mcset.py"} <= set(files), files   # the scan has its files
    assert [f"{p}:{n}" for p in files for n in conflated((REPO / p).read_text())] == []


# The kit scripts run under pipefail. `grep -q` ends at its first match, and a producer that still writes then dies of
# SIGPIPE: the match reads as a failure. On the PC a text goes to `grep -q` as a here-string or a file. A command sent to a
# box runs in the box's own shell, without pipefail: those producers are named here.
QUIET_PIPE = re.compile(r"(?<!\|)\|\s*grep(?: -\S+)* -[a-zA-Z]*q")
BOX_PRODUCER = ('"%%s\\\\n" "$o" ', '\\"\\$o\\" ', "tmux capture-pane ", "$LH webserver status ")


def quiet_pipes(text):
    return [n for n, line in enumerate(text.splitlines(), 1) for m in QUIET_PIPE.finditer(line)
            if not any(b in re.split(r"[;{]|&&|\|\|", line[:m.start()])[-1] for b in BOX_PRODUCER)]


def test_the_quiet_pipe_pattern_finds_a_pipe_on_the_pc_only():
    assert quiet_pipes("printf '%s\\n' \"$t\" | grep -qx 'STATE valid'") == [1] and quiet_pipes("body f | grep -F -vq x") == [1]
    assert quiet_pipes("[ -n \"$x\" ] || grep -qx y f") == [] and quiet_pipes("grep -qx y <<< \"$t\"") == []
    assert quiet_pipes("printf '%s\\n' \"$o\" | grep -q y") == [1]
    for join in ("&&", "||"):
        assert quiet_pipes(f"do tmux capture-pane -p | grep -qF x {join} body f | grep -q y") == [1]


def test_no_kit_script_pipes_into_a_quiet_grep_on_the_pc():
    # red-before (3c23723b): the hardware list's check and ten more places in rf-proof.sh, one in fw-boxproof.sh
    files = [p for p in kit_code() if p.endswith(".sh")]
    assert {"testlab/hardware/rf-proof.sh", "testlab/hardware/fw-boxproof.sh"} <= set(files), files
    assert [f"{p}:{n}" for p in files for n in quiet_pipes((REPO / p).read_text())] == []


# RF: a kit read never starts an RNS program or instance with a config that holds a radio (RNS 1.6.1's clients fall back
# to an instance of their own, the config's interfaces up, when the shared one does not answer): its reads are RNSRPC_PY.
# The one exception, named: peer.py's own Reticulum instance on the PC's shared rnsd is the exchange's RF actor (it
# transmits on purpose, under the run's TX GO, after the kit's checks), not a read.
RNS_START = re.compile(r"\b(rnpath|rnstatus|rnprobe)\b|RNS\.Reticulum\(")


def test_no_kit_file_starts_an_rns_client_or_instance_outside_the_peer():
    # red-before (0abf45ea): rf-proof.sh's rnpath path read, its rnstatus RNSIF and hpower reads (and their comments)
    files = kit_code()
    assert {"testlab/hardware/rf-proof.sh", "testlab/hardware/mcset.py", "testlab/hardware/peer.py"} <= set(files), files
    hits = [f"{p}:{n}" for p in files if p != "testlab/hardware/peer.py"
            for n, line in enumerate((REPO / p).read_text().splitlines(), 1) if RNS_START.search(line)]
    assert hits == [] and RNS_START.search((REPO / "testlab/hardware/peer.py").read_text())
