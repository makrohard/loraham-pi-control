"""testlab/hardware/fw-boxproof.sh, the firewall box proof, through its own functions in source-only mode
(FWPROOF_SOURCE_ONLY=1) with a fake ssh: what it writes as evidence, and how it judges a page and a power line."""
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys

import pytest

KIT = pathlib.Path(__file__).resolve().parents[2] / "hardware"
PROOF = KIT / "fw-boxproof.sh"
PW = "pw-h-Qz71"
CALL = "XX9TST"
ECHO = f"""#!/bin/bash
echo "argv $*"; echo "env $SSHPASS"; cat 2>/dev/null; echo "{PW} {CALL}-7 {CALL.lower()}-12"; echo "to stderr {PW}" >&2
"""


def proof(tmp_path, body, path_bin=None, env=None):
    """Run `body` in bash after sourcing fw-boxproof.sh (source-only), as a live run with evidence in tmp_path/evd."""
    evd = tmp_path / "evd"
    evd.mkdir(exist_ok=True)
    script = (f'FWPROOF_SOURCE_ONLY=1; . "{PROOF}"\n'
              f'MODE=live; EVD="{evd}"; PW="{PW}"; PW_H="{PW}"; OPERATOR_CALL="{CALL}"\n{body}\n')
    env = {**os.environ, "TMPDIR": str(tmp_path), **(env or {})}
    if path_bin:
        env["PATH"] = f"{path_bin}:{os.environ['PATH']}"
    p = subprocess.run(["bash", "-c", script], capture_output=True, text=True, stdin=subprocess.DEVNULL, cwd=tmp_path,
                       env=env, check=False, timeout=60)
    return p, evd


def fake_ssh(tmp_path):
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    for name in ("ssh", "sshpass"):
        (bin_ / name).write_text(ECHO)
        (bin_ / name).chmod(0o755)
    return bin_


def test_no_password_or_call_reaches_the_evidence(tmp_path):
    p, evd = proof(tmp_path, f'X x.txt "echo hello"\nXIN xin.txt "{PW}" "cat"', fake_ssh(tmp_path))
    files = sorted(f for f in evd.rglob("*") if f.is_file())
    assert {f.name for f in files} >= {"x.txt", "x.txt.rc", "xin.txt", "xin.txt.rc"}, p.stderr
    text = "\n".join(f.read_text(errors="replace") for f in files)
    assert "argv" in text and "to stderr" in text                  # the captures ran, stderr included
    assert [s for s in (PW,) if s in text] + re.findall(CALL, text, re.IGNORECASE) == []


def test_an_inherited_out_does_not_steer_the_captures(tmp_path):
    # rf-proof.sh's capture writes to ${OUT:-$EVD}: an OUT from the environment would put the evidence outside the run's
    # directory (and outside the end scan); the proof unsets it.
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    p, evd = proof(tmp_path, 'X x.txt "echo hello"', fake_ssh(tmp_path), env={"OUT": str(elsewhere)})
    assert (evd / "x.txt").exists() and list(elsewhere.iterdir()) == [], p.stderr


def test_a_stdin_payload_of_a_dash_is_delivered(tmp_path):
    p, evd = proof(tmp_path, 'XIN dash.txt "-" "cat"', fake_ssh(tmp_path))
    assert "-" in (evd / "dash.txt").read_text().splitlines(), p.stderr


@pytest.mark.parametrize("code,ok", [("200", True), ("302", True), ("000", False), ("403", False), ("404", False),
                                     ("500", False), ("", False), ("2000", False)])
def test_a_page_counts_as_reachable_only_when_it_answers(tmp_path, code, ok):
    # A claim of reachability (the console, an exposed page) needs a 2xx or 3xx answer; 000, 4xx and 5xx are FAIL.
    p, _ = proof(tmp_path, f'page_ok "{code}" && echo REACHABLE || echo NOT')
    assert p.stdout.split() == (["REACHABLE"] if ok else ["NOT"]), p.stderr


CANNED = """X() {{ local f=$1; shift; XRC=0; echo "$*" >> "$EVD/CMDS.txt"; case $f in
  *-maxpower.txt) printf '  max_power = {mp}\\n';; *-ftx0.txt) printf 'SIZE {size0}\\n3\\n';; *-start.txt) printf 'start\\n'; XRC={start};;
  *-txpower.txt) printf 'SIZE {size1}\\nCOUNT {count}\\n... Final Tx power: {power} dBm\\n'; XRC={read};;
  *-radios.txt) printf '{radios}';; *-caps.txt) printf '{caps}';; *-runset.txt) printf '{runset}';;
  *-status.txt) printf '{status}'; XRC={statusrc};; *-bootset.txt) printf '{bootset}';; *-dcfg.txt) printf '{dcfg}';;
  F6-r4-fw.txt) printf '{fw}'; XRC={fwrc};; F6-r4-stop.txt) printf 'stop\\n'; XRC={r4stop};;
  *) printf 'ok\\n';; esac > "$EVD/$f"; [ "$XRC" != 255 ] || stop "$f: ssh transport rc 255"; }}
sshx() {{ local n r; n=$(( $(cat "$EVD/../stops" 2>/dev/null || echo 0) + 1 )); echo "$n" > "$EVD/../stops"   # a file: capture runs it in a pipe
  r={stop1}; [ "$n" = 1 ] || r={stop2}; echo "stop rc $r"; return "$r"; }}
{body}; echo RC=$?"""


# radios.py's rows and the model caps of box H (r2 a loraham board, r4 the PineDio: 14 dBm), as RADIOS_PY and CAPS_PY print them
RADIOS = "ROW r2 loraham 868 True serial= port=1-1 hp=None\\nROW r4 pinedio-usb-1262 868 True serial= port=1-2 hp=None\\n"
CAPS = "CAP loraham 17\\nCAP pinedio-usb-1262 14\\nCAP meshstick-1262 22\\n"


APPLIED = "Firewall: Active — Secure default\\n"


def canned(tmp_path, count="4", power="10", start="0", read="0", stop1="0", stop2="0", body="r2start F6-r2", mp="10",
           size0="500", size1="600", radios=RADIOS, caps=CAPS, runset="meshtastic@r2\\n", fw=APPLIED, fwrc="0", r4stop="0",
           status="POWER=10 HIGHPOWER=0\\n", statusrc="0", bootset="", dcfg="POWER 10\\nHP False\\n"):
    return proof(tmp_path, CANNED.format(count=count, power=power, start=start, read=read, stop1=stop1, stop2=stop2,
                                         body=body, mp=mp, size0=size0, size1=size1, radios=radios, caps=caps,
                                         runset=runset, fw=fw, fwrc=fwrc, r4stop=r4stop, status=status, statusrc=statusrc, bootset=bootset,
                                         dcfg=dcfg))


@pytest.mark.parametrize("mp,why", [("17", None), ("18", "max_power 18 above 17: no start"), ("20", "above 17"),
                                    ("", "no max_power value")])
def test_the_stack_starts_only_with_a_max_power_of_at_most_17(tmp_path, mp, why):
    # The power gate before the start: the stack's max_power is read first; above 17, or no value, is a STOP, and no
    # start command is sent.
    p, evd = canned(tmp_path, mp=mp)
    if why is None:
        assert "RC=0" in p.stdout and (evd / "F6-r2-start.txt").exists(), p.stdout + p.stderr
    else:
        assert p.returncode == 2 and why in p.stdout and "RC=" not in p.stdout, p.stdout + p.stderr
        assert not (evd / "F6-r2-start.txt").exists() and not list(evd.glob("SAFESTOP-*.txt"))


@pytest.mark.parametrize("count,started", [("4", True), ("3", False), ("", False)])
def test_a_power_line_counts_only_when_this_start_wrote_it(tmp_path, count, started):
    # Before the start the log holds 3 Final Tx power lines; the start must add one, else the last line is an older
    # start's (stale) and the run stops, the stack stopped first.
    p, _ = canned(tmp_path, count=count)
    if started:
        assert "RC=0" in p.stdout and "Final Tx power 10 dBm" in p.stdout, p.stderr
    else:
        assert p.returncode == 2 and "no Final Tx power line of this start" in p.stdout
        assert "safety stop: meshtastic@r2 stopped" in p.stdout and "RC=" not in p.stdout


@pytest.mark.parametrize("size1,count,started", [("100", "1", True), ("9000000", "1", False), ("500", "1", False),
                                                 ("100", "0", False), ("", "1", False)])
def test_a_start_log_the_start_capped_counts_from_0(tmp_path, size1, count, started):
    # The start caps its log (over 8 MiB the product truncates it): a log smaller than before the start (500 bytes, 3
    # lines) holds only this start's lines, so 1 line is this start's; a log of the same size or larger counts from 3,
    # and a size that cannot be read counts from 3 (a STOP, never a false credit).
    p, _ = canned(tmp_path, size1=size1, count=count)
    if started:
        assert "RC=0" in p.stdout and "Final Tx power 10 dBm" in p.stdout, p.stdout + p.stderr
    else:
        assert p.returncode == 2 and "no Final Tx power line of this start" in p.stdout, p.stdout + p.stderr


@pytest.mark.parametrize("size0", ["", "x"])
def test_no_start_without_the_start_logs_size_before_it(tmp_path, size0):
    p, evd = canned(tmp_path, size0=size0)
    assert p.returncode == 2 and "no count or size of the start log before the start" in p.stdout, p.stdout + p.stderr
    assert not (evd / "F6-r2-start.txt").exists()


CAUSES = {"stale": {"count": "3"}, "too high": {"power": "20"}, "no power value": {"power": "x"},
          "the start failed": {"start": "1"}, "the read failed": {"read": "1"}, "the read had no ssh": {"read": "255"}}


@pytest.mark.parametrize("cause", sorted(CAUSES))
@pytest.mark.parametrize("stop1,stop2,rc", [("0", "0", 2), ("1", "0", 2), ("1", "1", 3), ("255", "0", 2),
                                            ("255", "255", 3)])   # 255: ssh had no connection, also a failed stop
def test_every_stop_after_a_start_stops_the_stack_first(tmp_path, cause, stop1, stop2, rc):
    # Once meshtastic@r2 was started, any STOP (a power check, a failed start or read, ssh 255) exits through the trap,
    # which stops it: checked, one retry; a stop that fails twice makes the exit 3 and names the unsafe state.
    p, evd = canned(tmp_path, stop1=stop1, stop2=stop2, **CAUSES[cause])
    assert p.returncode == rc and "RC=" not in p.stdout, p.stdout + p.stderr
    stops = sorted(f.name for f in evd.glob("SAFESTOP-*.txt"))
    assert stops == ["SAFESTOP-meshtastic@r2-1.txt"] + (["SAFESTOP-meshtastic@r2-2.txt"] if stop1 != "0" else [])
    if rc == 3:
        assert "may still be running, TX power unverified" in p.stdout and "UNSAFE" in (evd / "STOP.txt").read_text()
    else:
        assert "safety stop: meshtastic@r2 stopped" in p.stdout


def test_a_signal_after_a_start_stops_the_stack(tmp_path):
    p, _ = canned(tmp_path, body="started meshtastic@r2; kill -TERM $$; echo AFTER")   # bash runs the trap before the next command
    assert p.returncode == 130 and "AFTER" not in p.stdout and "safety stop: meshtastic@r2 stopped" in p.stdout


def test_a_stack_stopped_by_its_row_is_not_stopped_again(tmp_path):
    p, evd = canned(tmp_path, body="started meshtastic@r2; stopped meshtastic@r2; stop 'a later STOP'")
    assert p.returncode == 2 and not list(evd.glob("SAFESTOP-*.txt"))


def test_the_end_scan_passes_redacted_evidence(tmp_path):
    p, _ = proof(tmp_path, 'X x.txt "echo hello"; endscan; echo CLEAN', fake_ssh(tmp_path))
    assert p.returncode == 0 and "CLEAN" in p.stdout, p.stdout + p.stderr


def test_the_end_scan_stops_on_a_password_in_the_evidence(tmp_path):
    # RE: a file that holds the password (a capture that missed the redactor) stops the run before the SHA256SUMS.
    p, _ = proof(tmp_path, f'X x.txt "echo hello"; printf "%s\\n" "{PW}" > "$EVD/planted.txt"; endscan; echo CLEAN',
                 fake_ssh(tmp_path))
    assert p.returncode == 2 and "the box password is in 1 evidence file(s)" in p.stdout and "CLEAN" not in p.stdout


LAB = {"BOX_H_HOST": "192.0.2.10", "BOX_H_USER": "lhpc", "BOX_H_RUNTIME": "~/loraham-pi-control", "EVD_ROOT": "{tmp}/evd"}
INPUTS = {"OPERATOR_CALL": CALL, "FWSHA": "a" * 40, "FWFROM": "b" * 40, "FWCI": "123", "FWREF": "cons/x",
          "LANCIDR": "192.0.2.0/24", "LABNAME": "LabH2", "LABSHORT": "LH2"}
PROBE = "; lhpc daemon r1 --set POWER=20 --yes #"


def live_copy(tmp_path, lab=None, env=None, stdin=f"{PW}\n", extra=""):
    """A live run of a kit copy (a git repo, so the proof finds its REPO) with `lab` as its lab.local.env ('...' values)
    and the lines `extra` after them, `env` added, ssh and sshpass faked: (the process, whether any ssh ran)."""
    root = tmp_path / "r"
    kit = root / "testlab" / "hardware"
    shutil.copytree(KIT, kit, ignore=shutil.ignore_patterns("*.local.env", "__pycache__"))
    subprocess.run(["git", "init", "-q", str(root)], check=True, timeout=60)
    lab = {k: v.replace("{tmp}", str(tmp_path)) for k, v in {**LAB, **(lab or {})}.items()}
    (kit / "lab.local.env").write_text("".join(f"{k}='{v}'\n" for k, v in lab.items()) + extra)
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    for name in ("ssh", "sshpass"):
        (bin_ / name).write_text(f"#!/bin/bash\ntouch {tmp_path}/called\n")
        (bin_ / name).chmod(0o755)
    e = {k: v for k, v in os.environ.items() if k not in LAB and k not in INPUTS}
    e.update({"PATH": f"{bin_}:{os.environ['PATH']}", "TMPDIR": str(tmp_path), "OPERATOR_CALL": CALL, **(env or {})})
    p = subprocess.run(["bash", str(kit / "fw-boxproof.sh"), "live"], input=stdin, capture_output=True, text=True,
                       cwd=tmp_path, env=e, check=False, timeout=60)
    return p, (tmp_path / "called").exists()


@pytest.mark.parametrize("key,where", [(k, "lab") for k in sorted(LAB)] + [("BOX_H_RUNTIME", "env")]
                         + [(k, "env") for k in sorted(INPUTS)])
def test_a_value_that_would_run_a_command_stops_before_any_box_call(tmp_path, key, where):
    # Every value the proof puts into a box command comes through a grammar first: a valid value with a command after
    # it is a STOP that names the key, before the password is read or ssh runs.
    value = {**LAB, **INPUTS}[key].replace("{tmp}", str(tmp_path)) + PROBE
    p, ssh = live_copy(tmp_path, lab={key: value} if where == "lab" else None,
                       env={key: value} if where == "env" else None)
    assert p.returncode == 2 and f"STOP: {key}: " in p.stdout + p.stderr and not ssh, p.stdout + p.stderr


RT = '"$HOME"/loraham-pi-control'           # the default runtime path as one shell word (shq)
RT_FORMS = (RT + "/venv/lhpc/bin/lhpc", "cd " + RT + " && ./venv/lhpc/bin/python")


@pytest.mark.parametrize("ref", ["--all", "--upload-pack=touch {tmp}/ran"])   # --all: only its leading - is wrong
def test_a_ref_that_is_an_option_stops_before_any_box_call(tmp_path, ref):
    # FWREF reaches git fetch: a value starting with - would be an option there (--upload-pack runs a command).
    p, ssh = live_copy(tmp_path, env={"FWREF": ref.replace("{tmp}", str(tmp_path))})
    assert p.returncode == 2 and "STOP: FWREF: " in p.stderr and not ssh and not (tmp_path / "ran").exists(), p.stderr


def test_the_runtime_path_enters_each_box_command_as_one_word(tmp_path):
    p, _ = proof(tmp_path, 'printf "%s\\n" "$LH" "$PY" "$(ftx r2)"')
    lh, py, ftx = p.stdout.splitlines()
    assert (lh, py) == RT_FORMS and f" {RT}/logs/" in ftx, p.stderr


def test_the_lab_file_is_never_run(tmp_path):
    p, ssh = live_copy(tmp_path, extra=f"touch {tmp_path}/ran\n")
    assert p.returncode == 2 and "not a KEY=VALUE line" in p.stderr and not (tmp_path / "ran").exists() and not ssh, p.stderr


def test_a_password_inside_the_login_name_is_refused_before_any_box_call(tmp_path):
    # The redactor masks the password, so a password that is part of the login name would mask the login in every
    # capture: the live run refuses it at once, with no ssh call.
    p, ssh = live_copy(tmp_path, lab={"BOX_H_USER": f"u{PW}x"})
    assert p.returncode == 2 and "STOP: the box password is part of the login name" in p.stdout, p.stdout + p.stderr
    assert not ssh


NOTE = "NOTE: box H password equals its login name (lab box); not masked"


def test_a_password_equal_to_the_login_name_runs_on_with_the_note_in_every_header(tmp_path):
    # red-before (849fb082): 'lhpc' with BOX_H_USER=lhpc stopped as "part of the login name", before any box call
    p, _ = live_copy(tmp_path, stdin="lhpc\n")      # it runs on to the PC prep (FWSHA unset there: a STOP, no box call)
    assert "part of the login name" not in p.stdout + p.stderr and "STOP: FWSHA is not a 40-hex sha" in p.stdout, p.stdout
    (evd,) = (tmp_path / "evd").glob("fw-boxproof-*")
    assert (evd / "REPORT.md").read_text().splitlines()[:2] == [NOTE, ""]
    assert (evd / "run.log").read_text().splitlines()[0].endswith(" " + NOTE)


@pytest.mark.parametrize("user", ["lhpcx", "xlhpc"])
def test_a_password_only_part_of_the_login_name_is_still_refused(tmp_path, user):
    p, ssh = live_copy(tmp_path, lab={"BOX_H_USER": user}, stdin="lhpc\n")   # lhpc is part of the login, not equal to it
    assert p.returncode == 2 and "STOP: the box password is part of the login name" in p.stdout and not ssh, p.stdout + p.stderr


def test_another_password_has_no_note(tmp_path):
    p, _ = live_copy(tmp_path)
    (evd,) = (tmp_path / "evd").glob("fw-boxproof-*")
    assert "STOP: FWSHA is not a 40-hex sha" in p.stdout and NOTE not in (evd / "run.log").read_text(), p.stdout
    assert not (evd / "REPORT.md").exists()          # no header written before the first row


def test_an_equal_password_is_not_masked_and_the_end_scan_notes_it(tmp_path):
    p, evd = proof(tmp_path, 'PW=lhpc; PW_H=lhpc; BOX_H_USER=lhpc; X x.txt "echo hello"; endscan; echo CLEAN',
                   fake_ssh(tmp_path))
    assert p.returncode == 0 and "CLEAN" in p.stdout, p.stdout + p.stderr
    assert "ok: RE: box H password equals its login name (lab box): not scanned" in p.stdout
    assert "lhpc" in (evd / "x.txt").read_text()         # the fake prints the password: it stays as the login name


# ---- G2-HWKITC B3: the power checks come BEFORE any start; r4's refusal counts only when r4 does not run ------------------

@pytest.mark.parametrize("radios,caps,mp,why", [
    (RADIOS.replace("hp=None\\nROW r4", "hp=True\\nROW r4"), CAPS, "10", "the high-power grant of r2 is 'True'"),
    (RADIOS.replace("ROW r2 loraham", "ROW r2 pinedio-usb-1262"), CAPS, "17", "max_power 17 above 14 dBm"),
    (RADIOS, CAPS.replace("CAP loraham 17\\n", ""), "10", "no single power cap of r2's model ('loraham')"),
    (RADIOS + "ROW r2 loraham 868 True serial= port=1-3 hp=None\\n", CAPS, "10", "2 hardware row(s) of r2"),
    (RADIOS.replace("ROW r2 ", "ROW r9 "), CAPS, "10", "0 hardware row(s) of r2")])
def test_no_start_before_the_radios_grant_and_model_cap_are_read(tmp_path, radios, caps, mp, why):
    # red-before (44b611ca): only max_power <= 17 was read before the start; a radio whose model tops out at 14 dBm, or one
    # with a high-power grant, still started
    p, evd = canned(tmp_path, radios=radios, caps=caps, mp=mp)
    assert p.returncode == 2 and why in p.stdout and "no start" in p.stdout and "RC=" not in p.stdout, p.stdout + p.stderr
    assert not (evd / "F6-r2-start.txt").exists() and not list(evd.glob("SAFESTOP-*.txt"))


def test_a_max_power_within_its_models_cap_starts(tmp_path):
    p, evd = canned(tmp_path, radios=RADIOS.replace("ROW r2 loraham", "ROW r2 pinedio-usb-1262"), mp="14")
    assert "RC=0" in p.stdout and (evd / "F6-r2-start.txt").exists(), p.stdout + p.stderr


BOTH = "meshtastic@r2\\nmeshtastic@r4\\n"


@pytest.mark.parametrize("kw, passed", [
    ({}, True), ({"fw": "Firewall: Transition cleanup pending\\n"}, True), ({"runset": "meshtastic@r2\\n"}, False),
    ({"fw": "Firewall: Changes pending\\n"}, False), ({"fw": "Firewall: Live rules missing or mismatched\\n"}, False),
    ({"start": "1"}, False)], ids=["runs", "transition", "not-running", "pending", "live-rules-missing", "refused"])
def test_the_changed_radios_start_passes_only_when_it_runs_and_the_firewall_is_applied(tmp_path, kw, passed):
    """A refused start is a FAIL of the row, not a STOP; r4 is stopped again in every case."""
    p, evd = canned(tmp_path, **{"body": "r4runs; echo STARTED=${STARTED[*]}", "runset": BOTH, "mp": "14", **kw})
    assert "RC=0" in p.stdout and "STARTED=\n" in p.stdout and (evd / "F6-r4-stop.txt").exists(), p.stdout + p.stderr
    assert ("1b | " in p.stdout and "| PASS" in p.stdout) is passed
    assert ("FAIL: FW6: meshtastic@r4" in p.stdout and "| FAIL" in p.stdout) is not passed


@pytest.mark.parametrize("code, fw, passed", [
    ("200", APPLIED, True), ("200", "Firewall: Transition cleanup pending\\n", True), ("000", APPLIED, False), ("200", "", False),
    ("200", "Firewall: Changes pending\\n", False), ("200", "Firewall: Still off\\n", False), ("200", "Firewall: Off\\n", False),
    ("200", "Firewall: Live rules missing or mismatched\\n", False)],
    ids=["applied", "transition", "no-page", "no-status", "pending", "still-off", "off", "live-rules-missing"])
def test_the_exposed_page_passes_only_when_it_answers_and_the_firewall_is_applied(tmp_path, code, fw, passed):
    p, _ = proof(tmp_path, f'LANCODE={code}; PORT=8450; printf "{fw}" > "$EVD/F9-fw.txt"; pagerow; echo AFTER')
    assert "AFTER" in p.stdout and ("| PASS" in p.stdout) is passed, p.stdout + p.stderr
    assert ("FAIL: FW9" in p.stdout and "| FAIL" in p.stdout) is not passed


@pytest.mark.parametrize("code, ws, fw, passed", [
    ("200", "Remote listener active", APPLIED, True),
    ("200", "Remote listener active", "Firewall: Transition cleanup pending\\n", True),
    ("000", "Remote listener active", APPLIED, False), ("200", "", APPLIED, False),
    ("200", "Remote listener active", "Firewall: Live rules missing or mismatched\\n", False),
    ("200", "Remote listener active", "Firewall: Changes pending\\n", False)],
    ids=["applied", "transition", "no-console", "not-remote", "live-rules-missing", "pending"])
def test_the_reboot_row_passes_only_with_a_remote_console_and_the_firewall_applied(tmp_path, code, ws, fw, passed):
    p, _ = proof(tmp_path, f'LANCODE={code}; echo "{ws}" > "$EVD/F7-ws.txt"; printf "{fw}" > "$EVD/F7-fw.txt"; bootrow; echo AFTER')
    assert "AFTER" in p.stdout and ("| PASS" in p.stdout) is passed, p.stdout + p.stderr
    assert ("FAIL: FW7" in p.stdout and "| FAIL" in p.stdout) is not passed


@pytest.mark.parametrize("mode, want", [(None, "local"), ("local", "local"), ("lan", "lan"), ("public", "public")])
def test_fw0_stops_when_the_page_fe_sets_to_local_is_exposed(tmp_path, mode, want):
    m = re.search(r"^PAGE_PY='(.*)'$", PROOF.read_text(), re.MULTILINE)
    assert m, "fw-boxproof.sh has no PAGE_PY"
    (tmp_path / "rt" / "config").mkdir(parents=True)
    if mode:
        (tmp_path / "rt" / "config" / "local.toml").write_text(
            f'[stackweb]\n"meshtastic@r2_mode" = "{mode}"\n"meshtastic@r2_port" = 8450\n')
    run = subprocess.run([sys.executable, "-c", m.group(1)], capture_output=True, text=True, cwd=tmp_path, check=False, timeout=120,
                         env={**os.environ, "LHPC_RUNTIME_ROOT": str(tmp_path / "rt"), "TMPDIR": str(tmp_path)}, stdin=subprocess.DEVNULL)
    assert run.stdout == f"PAGE {want}\n", run.stderr
    p, _ = proof(tmp_path, f'X() {{ XRC=0; echo "PAGE {want}" > "$EVD/$1"; }}; pagelocal F0-page.txt "FW0: exposed"; echo AFTER')
    assert ("AFTER" in p.stdout) is (want == "local"), p.stdout + p.stderr
    assert ("STOP: FW0: exposed" in p.stdout) is (want != "local")


def test_the_changed_radio_started_above_17_dbm_stops_the_proof(tmp_path):
    p, evd = canned(tmp_path, body="r4runs", runset=BOTH, power="18")
    assert p.returncode == 2 and "STOP: F6-r4: Final Tx power 18 above 17" in p.stdout, p.stdout + p.stderr
    assert (evd / "SAFESTOP-meshtastic@r4-1.txt").exists()


def test_a_failed_firewall_read_is_no_pass(tmp_path):
    p, evd = canned(tmp_path, body="r4runs", runset=BOTH, mp="14", fwrc="1")
    assert p.returncode == 2 and "STOP: F6-r4-fw.txt: rc 1" in p.stdout and "PASS" not in p.stdout, p.stdout + p.stderr
    assert (evd / "SAFESTOP-meshtastic@r4-1.txt").exists()


def test_a_failed_stop_of_the_changed_radio_leaves_it_to_the_safety_stop(tmp_path):
    p, evd = canned(tmp_path, body="r4runs", runset=BOTH, mp="14", r4stop="1")
    assert p.returncode == 2 and "STOP: F6-r4-stop.txt: rc 1" in p.stdout, p.stdout + p.stderr
    assert (evd / "SAFESTOP-meshtastic@r4-1.txt").exists()


def test_a_start_reads_only_its_own_radios_log(tmp_path):
    p, evd = canned(tmp_path, body="r4runs", runset=BOTH, mp="14")
    logs = re.findall(r"start-meshtastic-868-(r\d)\.log", (evd / "CMDS.txt").read_text())
    assert logs and set(logs) == {"r4"}, p.stdout + p.stderr


def test_the_lab_identitys_undo_touches_only_the_two_names(tmp_path):
    """A reset of all settings would also drop a stored max_power, and the next start would take the default."""
    p, _ = proof(tmp_path, 'X() { XRC=0; printf "  node_name * = $LABNAME\\n  node_short * = $LABSHORT\\n" > "$EVD/$1"; }; '
                           'labid F5 r4; printf "IS %s\\n" "$LH" "${UNDOS[@]}"')
    lhpc, undo = (line[3:] for line in p.stdout.splitlines() if line.startswith("IS "))
    assert undo == " && ".join(f"{lhpc} config meshtastic@r4 {name} '' < /dev/null" for name in ("node_name", "node_short")), p.stderr


@pytest.mark.parametrize("name, short", [("$LABNAME", "(empty)"), ("(empty)", "$LABSHORT")])
def test_a_lab_identity_that_does_not_read_back_stops(tmp_path, name, short):
    p, _ = proof(tmp_path, f'X() {{ XRC=0; printf "  node_name * = {name}\\n  node_short * = {short}\\n" > "$EVD/$1"; }}; labid F5 r4; echo AFTER')
    assert "STOP: F5: the identity of meshtastic@r4 does not read back" in p.stdout and "AFTER" not in p.stdout, p.stdout + p.stderr


def test_each_radios_start_log_is_its_own(tmp_path):
    p, _ = proof(tmp_path, 'for r in r2 r4; do ftx $r; fsz $r; done')
    lines = p.stdout.splitlines()
    assert [("868-r2.log" in ln, "868-r4.log" in ln) for ln in lines] == [(True, False)] * 2 + [(False, True)] * 2, p.stderr


@pytest.mark.parametrize("backend, status, want", [
    ("daemon", "POWER=10 HIGHPOWER=0\\n", "OK MP=10"),
    ("daemon", "POWER=18 HIGHPOWER=0\\n", "WHY=POWER '18' outside 0..17 dBm (no restore could set it back)"),
    ("daemon", "POWER=10 HIGHPOWER=1\\n", "WHY=HIGHPOWER is '1', not 0"), ("spi", "POWER=18 HIGHPOWER=0\\n", "OK MP=10")])
def test_a_meshtastic_on_the_daemon_backend_is_power_checked_as_a_daemon_client(tmp_path, backend, status, want):
    # red-before (6f94872c): on daemon the list has no max_power (spi-only): "WHY=no max_power value", it never started
    mp = "10" if backend == "spi" else "(none)"
    p, evd = canned(tmp_path, body='pwrok T meshtastic@r2 && echo "OK MP=$MP" || echo "WHY=$WHY"',
                    mp=mp + f"\\n    backend = {backend}", status=status)
    assert [ln for ln in p.stdout.splitlines() if ln.split(" ")[0] == "OK" or ln.split("=")[0] == "WHY"] == [want], p.stdout + p.stderr
    assert (evd / "T-status.txt").exists() == (backend == "daemon")


@pytest.mark.parametrize("dcfg, want", [
    ("POWER 10\\nHP False\\n", "OK MP=10"),
    ("POWER 12\\nHP False\\n", "WHY=start POWER 12 differs from its FW0 STATUS POWER '10'"),
    ("POWER 10\\nHP True\\n", "WHY=no start POWER, or a high-power grant (T-dcfg.txt)")])
def test_a_meshtastic_on_the_daemon_backend_restarts_with_its_daemons_start_power(tmp_path, dcfg, want):
    # red-before (3a332726): the cold check (FE, the replay) fetched the STATUS but parsed the unfetched T-dcfg.txt:
    # "WHY=no start POWER, or a high-power grant", a false STOP after the flash
    p, evd = canned(tmp_path, body='P0[daemon@r2]=10; pwrok T meshtastic@r2 cold && echo "OK MP=$MP" || echo "WHY=$WHY"',
                    mp="(none)\\n    backend = daemon", dcfg=dcfg)
    assert [ln for ln in p.stdout.splitlines() if ln.split(" ")[0] == "OK" or ln.split("=")[0] == "WHY"] == [want], p.stdout + p.stderr
    assert (evd / "T-dcfg.txt").exists() and not (evd / "T-status.txt").exists()


def test_r4_is_never_started_above_its_models_cap(tmp_path):
    # red-before (44b611ca): meshtastic@r4 went to gstart with no power read at all; the PineDio tops out at 14 dBm
    p, evd = canned(tmp_path, body="r4runs", mp="15")
    assert p.returncode == 2 and "F6-r4: max_power 15 above 14 dBm" in p.stdout, p.stdout + p.stderr
    assert not (evd / "F6-r4-start.txt").exists() and not list(evd.glob("SAFESTOP-*.txt"))



# ---- FW0: the units on the row radios (r2, r4) are power-checked before any change; units on other radios stay untouched -----
# (G2C-SR B1; G2-HWKITC-D B3 as the coordinator decided: FW3 stops, FE and a STOP's replay restart only the row radios' units)

@pytest.mark.parametrize("runset,mp,stop", [("meshtastic@r2\\nmeshcom@r1\\n", "20", "F0-meshtastic@r2: max_power 20 above 17"),
                                            ("meshtastic@r4\\n", "15", "F0-meshtastic@r4: max_power 15 above 14"),
                                            ("meshtastic@r2\\nmeshtastic@r4\\n", "15", "F0-meshtastic@r4: max_power 15 above 14")])
def test_a_running_meshtastic_above_its_cap_stops_at_fw0_before_any_change(tmp_path, runset, mp, stop):
    # red-before (3a4a0af3's FW0 read, shimmed as runset0): KEYS were read and nothing checked; FW3 then journalled their
    # starts, and a later STOP's replay (or FE) started meshtastic@r2 at max_power 20
    p, evd = canned(tmp_path, body="runset0; echo AFTER", runset=runset, mp=mp)
    assert p.returncode == 2 and f"STOP: {stop}" in p.stdout and "AFTER" not in p.stdout, p.stdout + p.stderr
    assert not (evd / "UNDO.txt").exists() and not list(evd.glob("UNDO-*.txt"))


def test_running_units_within_their_caps_pass_fw0_each_checked(tmp_path):
    p, evd = canned(tmp_path, body='runset0; echo "TOUCH=$TOUCH"', runset="meshtastic@r2\\nmeshtastic@r4\\ndaemon@r4\\n", mp="14")
    assert "TOUCH=meshtastic@r2 meshtastic@r4 daemon@r4 " in p.stdout and "RC=0" in p.stdout, p.stdout + p.stderr
    assert sorted(f.name for f in evd.glob("F0-*-maxpower.txt")) == ["F0-meshtastic@r2-maxpower.txt", "F0-meshtastic@r4-maxpower.txt"]
    assert (evd / "F0-daemon@r4-status.txt").exists()


def test_units_on_other_radios_are_untouched_and_never_stop_fw0(tmp_path):
    # red-before (a6528391): any non-Meshtastic running stack was a STOP at FW0; box H rests on its own units (an r1/r3
    # stack here): this proof never stops or starts them, so they need no check and stop nothing
    p, evd = canned(tmp_path, body='runset0; echo "TOUCH=$TOUCH KEYS=$KEYS"',
                    runset="meshtastic@r2\\nmeshcom@r1\\nreticulum@r3\\n")
    assert "TOUCH=meshtastic@r2  KEYS=meshtastic@r2 meshcom@r1 reticulum@r3 " in p.stdout and "RC=0" in p.stdout, p.stdout + p.stderr
    assert not list(evd.glob("F0-meshcom*")) and not list(evd.glob("F0-reticulum*"))


@pytest.mark.parametrize("status,statusrc,why", [("POWER=15 HIGHPOWER=0\\n", "0", "POWER 15 above 14 dBm"),
                                                 ("\\n", "0", "0 POWER field(s)"), ("POWER=10 HIGHPOWER=0\\n", "1", "the power was not read (rc 1)"),
                                                 ("POWER=10 HIGHPOWER=1\\n", "0", "HIGHPOWER is '1'")])
def test_a_daemon_on_a_row_radio_whose_power_fails_or_cannot_be_read_stops_fw0(tmp_path, status, statusrc, why):
    # the daemon box H rests on (daemon@r4) is stopped at FW3 (r4 is disabled there) and restarted at FE: its STATUS first,
    # against the same cap table (r4's model: 14), fail closed
    p, evd = canned(tmp_path, body="runset0; echo AFTER", runset="daemon@r4\\n", status=status, statusrc=statusrc)
    assert p.returncode == 2 and f"STOP: F0-daemon@r4: {why}" in p.stdout and "AFTER" not in p.stdout, p.stdout + p.stderr
    assert not (evd / "UNDO.txt").exists()


def test_another_stack_on_a_row_radio_stops_fw0(tmp_path):
    p, _ = canned(tmp_path, body="runset0; echo AFTER", runset="meshcore@r2\\n")
    assert p.returncode == 2 and "STOP: F0-meshcore@r2: no power check for a meshcore stack" in p.stdout, p.stdout + p.stderr



FAKE_GIT = """#!/bin/bash
# PREP's repository checks answered (fetch, ancestry, the dependency diff, the literals); everything else is the real git
case " $* " in *" fetch "*|*" merge-base "*|*" diff --name-only "*) exit 0;; *" grep -c "*) echo "lhpc/x.py:1"; exit 0;; esac
exec {git} "$@"
"""


def test_a_dry_run_reads_the_running_set_at_fw0_and_rechecks_the_row_radios_after_the_reboot(tmp_path):
    # the call sites, pinned through the whole flow (a dry run prints every box command, no box touched): FW0's runset0
    # before FW3's first change, and FW7's rowcheck after the reboot and before FW8 (G2-HWKITC-D N1, G2C-SR M1)
    root = tmp_path / "r"
    kit = root / "testlab" / "hardware"
    shutil.copytree(KIT, kit, ignore=shutil.ignore_patterns("*.local.env", "__pycache__"))
    subprocess.run(["git", "init", "-q", str(root)], check=True, timeout=60)
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "git").write_text(FAKE_GIT.format(git=shutil.which("git")))
    (bin_ / "git").chmod(0o755)
    e = {k: v for k, v in os.environ.items() if k not in LAB and k not in INPUTS}
    e.update({"PATH": f"{bin_}:{os.environ['PATH']}", "TMPDIR": str(tmp_path), **INPUTS})
    p = subprocess.run(["bash", str(kit / "fw-boxproof.sh"), "dry"], capture_output=True, text=True, cwd=tmp_path, env=e,
                       stdin=subprocess.DEVNULL, check=False, timeout=120)
    lines = p.stdout.splitlines()
    at = {key: next((i for i, x in enumerate(lines) if key in x), None)
          for key in ("> F0-runset.txt", "> F0-r4-mtid.txt", "> F0-page.txt", "> F3-", "> F5-name.txt", "> F6-r4-start.txt",
                      "> F7-pre-bootset.txt", "> F7-reboot.txt", "> F7-runset.txt", "> F7-fw.txt", "REPORT | 1c |", "== FW8",
                      "== FE undo")}
    assert None not in at.values() and "STOP:" not in p.stdout and "DONE (dry)" in p.stdout, (at, p.stdout + p.stderr)
    assert at["> F0-runset.txt"] < at["> F3-"] and at["> F7-reboot.txt"] < at["> F7-runset.txt"] < at["== FW8"] < at["== FE undo"]
    # r4's identity: read before the first change (its undo empties it), set before r4's start
    assert at["> F0-r4-mtid.txt"] < at["> F3-"] and at["> F5-name.txt"] < at["> F6-r4-start.txt"]
    assert at["> F0-page.txt"] < at["> F3-"]
    assert at["> F7-fw.txt"] < at["REPORT | 1c |"] < at["== FW8"]   # judged before the apply by hand
    assert at["> F7-pre-bootset.txt"] < at["> F7-reboot.txt"]   # G2-HWKITC-E B1: bootcheck before the reboot
    boot = re.search(r"^BOOTSET_PY='(.*)'$", PROOF.read_text(), re.MULTILINE)   # SR M1: bootcheck reads the boot set, not another set
    assert boot and f"-c '{boot.group(1)}'" in lines[at["> F7-pre-bootset.txt"]], lines[at["> F7-pre-bootset.txt"]]

# ---- G2-HWKITC-D B1: max_power 0 is Meshtastic's "the maximum", never a cap: no start at FW0, FW6, FW9 or r4's try ----------

@pytest.mark.parametrize("body,tag", [("runset0", "F0-meshtastic@r2"), ("r2start F6-r2", "F6-r2"), ("r2start F9-r2", "F9-r2"),
                                      ("r4runs", "F6-r4")])
def test_a_max_power_of_0_stops_before_any_start(tmp_path, body, tag):
    # red-before (3ea308da): 0 passed both upper bounds (<= 17, <= the model cap) and the stack started
    p, evd = canned(tmp_path, body=f"{body}; echo AFTER", mp="0")
    assert p.returncode == 2 and f"STOP: {tag}: max_power 0 is outside 1..17" in p.stdout, p.stdout + p.stderr
    assert "AFTER" not in p.stdout and not list(evd.glob("*-start.txt"))


# ---- after FW7's reboot (FW5 changed r4's config) every unit running on a row radio is power-checked -------------------------

def test_after_the_reboot_a_row_radios_unit_above_its_cap_stops_and_is_safety_stopped(tmp_path):
    p, evd = canned(tmp_path, body="rowcheck F7; echo AFTER", runset="daemon@r4\\nmeshcom@r1\\n", status="POWER=16 HIGHPOWER=0\\n")
    assert p.returncode == 2 and "STOP: F7-daemon@r4: POWER 16 above 14 dBm" in p.stdout and "AFTER" not in p.stdout, p.stdout + p.stderr
    assert (evd / "SAFESTOP-daemon@r4-1.txt").exists() and not list(evd.glob("SAFESTOP-meshcom*"))


def test_after_the_reboot_row_radios_units_within_their_caps_run_on(tmp_path):
    p, evd = canned(tmp_path, body='rowcheck F7; echo "STARTED=${STARTED[*]}"', runset="daemon@r4\\nmeshcom@r1\\n")
    assert "STARTED=daemon@r4" in p.stdout and "RC=0" in p.stdout and (evd / "F7-daemon@r4-status.txt").exists(), p.stdout


# ---- G2-HWKITC-E B1: before FW7's reboot, every unit boot restore may start on a row radio is power-checked -----------------
# (running or not: an enabled unit that is inactive at FW0 was never checked, and the reboot started it before rowcheck F7)

@pytest.mark.parametrize("bootset,kw,why", [
    ("BOOT daemon@r4\\n", {"statusrc": "1"}, "F7-pre-daemon@r4: the power was not read (rc 1)"),   # inactive: no STATUS
    ("BOOT daemon@r4\\n", {"status": "POWER=16 HIGHPOWER=0\\n"}, "F7-pre-daemon@r4: POWER 16 above 14 dBm"),
    ("BOOT meshtastic@r4\\n", {"mp": "15"}, "F7-pre-meshtastic@r4: max_power 15 above 14"),
    ("BOOT meshcom@r1\\nBOOT meshtastic@r2\\n", {"mp": "0"}, "F7-pre-meshtastic@r2: max_power 0 is outside 1..17"),
    ("BOOT meshcore@r2\\n", {}, "F7-pre-meshcore@r2: no power check for a meshcore stack")])
def test_a_unit_boot_restore_may_start_unchecked_stops_before_the_reboot(tmp_path, bootset, kw, why):
    # red-before (e4e65db3, its FW7 schedule shimmed as fw7reboot): only FW0's running units were checked, so a daemon@r4
    # that was inactive then (its record left, no stop intent) was rebooted into at POWER 16 before rowcheck F7 saw it
    p, evd = canned(tmp_path, body="fw7reboot; echo AFTER", bootset=bootset, **kw)
    stop = next((x for x in p.stdout.splitlines() if " STOP: " in x), "")
    assert p.returncode == 2 and f"STOP: {why}" in stop and stop.endswith(": boot restore may start it at the reboot: no reboot"), p.stdout
    assert "AFTER" not in p.stdout and not (evd / "F7-reboot.txt").exists()


def test_units_boot_restore_may_start_within_their_caps_or_off_the_row_radios_let_the_reboot_run(tmp_path):
    p, evd = canned(tmp_path, body="fw7reboot", bootset="BOOT daemon@r4\\nBOOT kiss\\nBOOT meshtastic@r2\\nBOOT reticulum@r3\\n")
    assert "RC=0" in p.stdout and "reboot scheduled" in p.stdout and (evd / "F7-reboot.txt").exists(), p.stdout + p.stderr
    assert (evd / "F7-pre-daemon@r4-status.txt").exists() and (evd / "F7-pre-meshtastic@r2-maxpower.txt").exists()
    assert sorted(f.name for f in evd.glob("F7-pre-*")) == ["F7-pre-bootset.txt", "F7-pre-daemon@r4-caps.txt",
                                                          "F7-pre-daemon@r4-radios.txt", "F7-pre-daemon@r4-status.txt",
                                                          "F7-pre-meshtastic@r2-caps.txt", "F7-pre-meshtastic@r2-maxpower.txt",
                                                          "F7-pre-meshtastic@r2-radios.txt"]


def _owned_record(root, i, stack, rid, role=""):
    pid = 999900 + i
    rec = {"launch_id": f"c{i}__868__{pid}__{pid:032x}", "stack": stack, "component": f"c{i}", "band": "868", "pid": pid,
           "role": role, "launched_at": 1000, "version": 1, "requested_target": stack, "start_scope": "stack",
           "boot_id": "OLDBOOT", "starttime": "123", "pgid": pid, "sid": pid, "rid": rid}
    (root / "state" / "owned" / f"{rec['launch_id']}.json").write_text(json.dumps(rec))


CLASSIFY_PY = ("from lhpc.core import boot_restore as b; from lhpc.core.services import ControllerService; "
               "ev = ControllerService()._classify_boot_evidence('CURBOOT')[0]; "
               "[print('BOOT', k) for k in sorted({b.instance_key(e.stack, e.rid) for e in ev})]")


@pytest.mark.parametrize("intents", ["readable", "unreadable"])
def test_the_boot_set_read_is_boot_restores_own_classification(tmp_path, intents):
    # BOOTSET_PY against the product (a previous boot's records): a stack's record with no stop intent is listed, running or
    # not; one under its intent (FW3's operator stop of daemon@r4 writes one) and a part's record (a role) are not; with the
    # intents unreadable, none is subtracted (boot restore then restores nothing: the read stays the stricter set)
    m = re.search(r"^BOOTSET_PY='(.*)'$", PROOF.read_text(), re.MULTILINE)
    assert m, "fw-boxproof.sh has no BOOTSET_PY"
    root = tmp_path / "rt"
    (root / "state" / "owned").mkdir(parents=True)
    (root / "state" / "stop-intent").mkdir()
    for i, (stack, rid, role) in enumerate([("daemon", "r4", ""), ("meshtastic", "r2", ""), ("kiss", "r3", ""),
                                            ("daemon", "r2", "client")]):
        _owned_record(root, i, stack, rid, role)
    (root / "state" / "stop-intent" / "meshtastic@r2.json").write_text("{}\n")
    env = {**os.environ, "LHPC_RUNTIME_ROOT": str(root), "TMPDIR": str(tmp_path)}
    if intents == "unreadable":
        (root / "state" / "stop-intent").chmod(0)
    try:
        run = [subprocess.run([sys.executable, "-c", c], capture_output=True, text=True, env=env, cwd=tmp_path,
                              stdin=subprocess.DEVNULL, check=False, timeout=120) for c in (m.group(1), CLASSIFY_PY)]
    finally:
        (root / "state" / "stop-intent").chmod(0o755)
    assert [r.returncode for r in run] == [0, 0], [r.stderr for r in run]
    if intents == "readable":
        assert run[0].stdout == run[1].stdout == "BOOT daemon@r4\nBOOT kiss@r3\n", (run[0].stdout, run[1].stdout)
    else:
        assert run[0].stdout == "BOOT daemon@r4\nBOOT kiss@r3\nBOOT meshtastic@r2\n" and run[1].stdout == "", run


# ---- G2-HWKITC-D B2: FE's restore is checked; one that did not hold is a STOP and the journal replays ----------------------

FE_EMPTY = r"$'  node_name * = (empty)\n  node_short * = (empty)\n'"
DCFG = "POWER 10\\nHP False\\n"   # DCFG_PY: the POWER a stopped daemon starts with, its high-power grant
FE = """X() {{ local f=$1; shift; XRC=0; case $f in FE-{bad}-mtid.txt) printf '%s' "$MTID";; FE-*-mtid.txt) printf '%s' {empty};; FE-runset.txt) printf {feset};;
  FE-page.txt) echo 'PAGE {page}';; FE-fw.txt) printf '{fw}';;
  *-radios.txt) printf '{radios}';; *-caps.txt) printf '{caps}';; *-maxpower.txt) printf '  max_power = 10\\n';;
  *-status.txt) printf '{status}';; *-dcfg.txt) printf '{dcfg}';; *) printf 'ok\\n';; esac > "$EVD/$f"; }}; lan() {{ LANCODE={code}; }}
MTID={mtid}; printf {f0set} > "$EVD/F0-runset.txt"; KEYS={touch}; TOUCH={touch}; P0[daemon@r4]={p0}; fe; {after}"""


def fe_run(tmp_path, mtid=FE_EMPTY, bad="r2", f0set="'meshtastic@r2\\n'", feset="'meshtastic@r2\\n'", code="200", touch="'meshtastic@r2 '",
           status="POWER=10 HIGHPOWER=0\\n", after="echo FE-DONE", dcfg=DCFG, p0="10", page="local", fw=APPLIED):
    return replay(tmp_path, body=FE.format(mtid=mtid, bad=bad, empty=FE_EMPTY,
                                           f0set=f0set, feset=feset, code=code, touch=touch, status=status,
                                           radios=RADIOS, caps=CAPS, after=after, dcfg=dcfg, p0=p0, page=page, fw=fw))


@pytest.mark.parametrize("kw,why", [({"mtid": r"$'  node_name * = LabH2\n  node_short * = (empty)\n'"}, "identity is not empty"),
                                    ({"mtid": r"$'  node_name * = (empty)\n  node_short * = LH2\n'"}, "identity is not empty"),
                                    ({"bad": "r4", "mtid": r"$'  node_name * = LabH2\n  node_short * = LH2\n'"}, "meshtastic@r4's identity is not empty"),
                                    ({"touch": "'meshtastic@r2 daemon@r4 '", "f0set": "'meshtastic@r2\\ndaemon@r4\\n'"},
                                     "the running set on the row radios differs from FW0"),
                                    ({"feset": "'meshtastic@r2\\ndaemon@r2\\n'"}, "the running set on the row radios differs from FW0"),
                                    ({"code": "000"}, "the console is not reachable from the LAN"),
                                    ({"page": "lan"}, "meshtastic@r2's page is not local after the undo"),
                                    ({"fw": "Firewall: Still off\\n"}, "the firewall is not applied after the undo"),
                                    ({"fw": "Firewall: Changes pending\\n"}, "the firewall is not applied after the undo")])
def test_a_failed_fe_restore_check_stops_and_replays_the_journal(tmp_path, kw, why):
    # red-before (3ea308da): a failed FE check was a FAIL, then `undone` cleared the journal: the exit replayed nothing and
    # the box stayed changed (here: the undo answered 0 but the lab identity is still there)
    p, _, ran = fe_run(tmp_path, **kw)
    assert p.returncode == 2 and "STOP: FE" in p.stdout and why in p.stdout, p.stdout + p.stderr
    assert "FE-DONE" not in p.stdout and ran == ["echo U2", "echo U1"]


def test_an_fe_whose_every_restore_held_clears_the_journal(tmp_path):
    p, _, ran = fe_run(tmp_path, after="echo FE-DONE; stop 'a STOP after FE'")
    assert "FE-DONE" in p.stdout and p.returncode == 2 and ran == [], p.stdout + p.stderr


def test_fe_restarts_the_daemon_only_after_its_power_check(tmp_path):
    kw = {"touch": "'meshtastic@r2 daemon@r4 '", "f0set": "'meshtastic@r2\\ndaemon@r4\\n'", "feset": "'meshtastic@r2\\ndaemon@r4\\n'"}
    p, evd, _ = fe_run(tmp_path, **kw)
    assert "FE-DONE" in p.stdout and (evd / "FE-daemon@r4-dcfg.txt").exists() and (evd / "FE-daemon@r4-start.txt").exists(), p.stdout
    assert (evd / "FE-daemon@r4-after-status.txt").exists() and not (evd / "FE-daemon@r4-stop.txt").exists()
    (tmp_path / "hot").mkdir()
    p, evd, ran = fe_run(tmp_path / "hot", dcfg="POWER 16\\nHP False\\n", p0="16", **kw)
    assert p.returncode == 2 and "STOP: FE-daemon@r4: start POWER 16 above 14 dBm" in p.stdout and ran == ["echo U2", "echo U1"], p.stdout
    assert not (evd / "FE-daemon@r4-start.txt").exists()


@pytest.mark.parametrize("dcfg, why", [("POWER 12\\nHP False\\n", "start POWER 12 differs from its FW0 STATUS POWER '10'"),
                                       ("POWER 10\\nHP True\\n", "no start POWER, or a high-power grant"),
                                       ("POWER -\\nHP False\\n", "no start POWER, or a high-power grant")])
def test_a_stopped_daemon_restarts_only_with_its_fw0_power_and_no_grant(tmp_path, dcfg, why):
    # red-before (13c5b1be, G2-RELP4b B2): the restart needed the stopped daemon's live STATUS (never there: no restart);
    # now its start POWER (the product's post_power) must equal its FW0 STATUS POWER, within the cap, with no grant
    kw = {"touch": "'meshtastic@r2 daemon@r4 '", "f0set": "'meshtastic@r2\\ndaemon@r4\\n'", "feset": "'meshtastic@r2\\ndaemon@r4\\n'"}
    p, evd, ran = fe_run(tmp_path, dcfg=dcfg, **kw)
    assert p.returncode == 2 and f"STOP: FE-daemon@r4: {why}" in p.stdout and ran == ["echo U2", "echo U1"], p.stdout
    assert not (evd / "FE-daemon@r4-start.txt").exists()


def test_a_restarted_daemon_whose_status_is_above_its_cap_is_stopped_again(tmp_path):
    # the over-cap window ends at the first STATUS: a restarted daemon reading above its cap is stopped again, then STOP
    kw = {"touch": "'meshtastic@r2 daemon@r4 '", "f0set": "'meshtastic@r2\\ndaemon@r4\\n'", "feset": "'meshtastic@r2\\ndaemon@r4\\n'"}
    p, evd, _ = fe_run(tmp_path, status="POWER=16 HIGHPOWER=0\\n", **kw)
    assert p.returncode == 2 and "STOP: FE-daemon@r4: POWER 16 above 14 dBm" in p.stdout and "after its start (stopped again" in p.stdout
    assert (evd / "FE-daemon@r4-start.txt").exists() and (evd / "FE-daemon@r4-stop.txt").exists()


def test_fe_releases_the_units_it_restored_so_a_clean_end_stops_none(tmp_path):
    # rowcheck registered daemon@r4 after the reboot (a STOP safety-stops it); FE restores it, so the exit leaves it running
    kw = {"touch": "'meshtastic@r2 daemon@r4 '", "f0set": "'meshtastic@r2\\ndaemon@r4\\n'", "feset": "'meshtastic@r2\\ndaemon@r4\\n'"}
    body = FE.format(mtid=FE_EMPTY, bad="r2", empty=FE_EMPTY,
                     code="200", status="POWER=10 HIGHPOWER=0\\n", radios=RADIOS, caps=CAPS, after="echo FE-DONE", dcfg=DCFG, p0="10",
                     page="local", fw=APPLIED, **kw)
    p, evd, ran = replay(tmp_path, body="started daemon@r4; " + body)
    assert "FE-DONE" in p.stdout and ran == [] and not list(evd.glob("SAFESTOP-*")), p.stdout + p.stderr


def test_a_unit_off_the_row_radios_that_differs_at_fe_is_a_note_not_a_stop(tmp_path):
    p, _, ran = fe_run(tmp_path, f0set="'meshtastic@r2\\nmeshcom@r1\\n'")
    assert "FE-DONE" in p.stdout and "note: FE's running set differs from FW0 off the row radios" in p.stdout and ran == [], p.stdout


# ---- G2-HWKITC B4: a STOP or a signal replays the journalled undos, last first; one that fails is UNRESOLVED ------------

REPLAY = """sshx() {{ shift; echo "$*" >> "$EVD/../replayed"; case "$*" in {fails}) return {failrc};; esac
  case "$*" in *U2*) {during};; esac; return 0; }}
undo "echo U1"; undo "echo U2"; {body}; echo RC=$?"""


def replay(tmp_path, body="stop 'a later STOP'", fails="NONE", during=":", failrc="1"):
    p, evd = proof(tmp_path, REPLAY.format(body=body, fails=fails, during=during, failrc=failrc))
    f = tmp_path / "replayed"
    return p, evd, f.read_text().splitlines() if f.exists() else []


PSTART_X = """X() {{ local f=$1; shift; XRC=0; case $f in *-start.txt|*-stop.txt) capture "$f" sshx n "$*"; return;; esac
  case $f in *-radios.txt) printf '{radios}';; *-caps.txt) printf '{caps}';; *-dcfg.txt) printf '{dcfg}';;
  *-status.txt) printf '{status}';; *) printf 'ok\\n';; esac > "$EVD/$f"; }}; P0[daemon@r4]=10; undo "PSTART daemon@r4"; stop 'a later STOP'"""


@pytest.mark.parametrize("dcfg,status,started,stopped", [(DCFG, "POWER=10 HIGHPOWER=0\\n", True, False),
                                                        ("POWER 20\\nHP False\\n", "POWER=10 HIGHPOWER=0\\n", False, False),
                                                        ("\\n", "POWER=10 HIGHPOWER=0\\n", False, False),
                                                        (DCFG, "POWER=20 HIGHPOWER=0\\n", True, True)])
def test_a_replayed_restart_runs_only_after_its_power_check(tmp_path, dcfg, status, started, stopped):
    # PSTART: the replay restarts a unit FW3 stopped only when its start power is its FW0 power within its cap, and stops it
    # again when its STATUS then reads above the cap; else it stays stopped, named UNRESOLVED (exit 4)
    p, evd, ran = replay(tmp_path, body=PSTART_X.format(radios=RADIOS, caps=CAPS, status=status, dcfg=dcfg))
    starts, stops = [r for r in ran if "stack start daemon@r4" in r], [r for r in ran if "stack stop daemon@r4" in r]
    assert (len(starts) == 1) is started and (len(stops) == 1) is stopped and ran[-2:] == ["echo U2", "echo U1"], p.stdout + p.stderr
    assert p.returncode == (2 if started and not stopped else 4)
    assert (started and not stopped) or "UNRESOLVED: undo 2 (rc power check: " in (evd / "STOP.txt").read_text()


def test_an_ssh_error_in_a_replayed_power_check_leaves_that_unit_stopped_and_the_rest_replays(tmp_path):
    # the recovery's own reads never STOP (an ssh transport error, rc 255, would otherwise end the replay early)
    p, evd, ran = replay(tmp_path, body='undo "PSTART daemon@r4"; stop x', fails="*radios.load*", failrc="255")
    assert p.returncode == 4 and ran[-2:] == ["echo U2", "echo U1"] and not [r for r in ran if "stack start" in r], p.stdout
    assert "UNRESOLVED: undo 2 (rc power check: the radio rows were not read (rc 255))" in (evd / "STOP.txt").read_text()


def test_a_stop_replays_every_undo_last_first(tmp_path):
    # red-before (44b611ca): the EXIT trap stopped started stacks only; r4 disabled, the node identity and the stopped
    # stacks stayed changed after a STOP
    p, evd, ran = replay(tmp_path)
    assert p.returncode == 2 and ran == ["echo U2", "echo U1"], p.stdout + p.stderr
    assert (evd / "UNDO-1.txt").exists() and (evd / "UNDO-0.txt").exists() and "UNRESOLVED" not in p.stdout
    assert [line.split(" ", 1)[1] for line in (evd / "UNDO.txt").read_text().splitlines()] == ["echo U1", "echo U2"]


def test_an_undo_that_fails_is_named_and_the_rest_still_replays(tmp_path):
    p, evd, ran = replay(tmp_path, fails="*U2*")
    assert p.returncode == 4 and ran == ["echo U2", "echo U1"], p.stdout + p.stderr
    assert "UNRESOLVED: undo 1 (rc 1): echo U2" in (evd / "STOP.txt").read_text()


def test_a_failed_safety_stop_keeps_exit_3_over_an_unresolved_undo(tmp_path):
    p, _, ran = replay(tmp_path, body="started meshtastic@r2; stop 'x'", fails="*")
    assert p.returncode == 3 and "UNSAFE: meshtastic@r2" in p.stdout and "UNRESOLVED" in p.stdout, p.stdout + p.stderr
    assert ran[-2:] == ["echo U2", "echo U1"]          # after the two safety stop attempts, both undos were still tried


def test_a_signal_replays_the_undos_too(tmp_path):
    p, _, ran = replay(tmp_path, body="kill -TERM $$; echo AFTER")
    assert p.returncode == 130 and "AFTER" not in p.stdout and ran == ["echo U2", "echo U1"], p.stdout + p.stderr


def test_a_signal_during_the_replay_does_not_cut_it_short(tmp_path):
    p, _, ran = replay(tmp_path, during="kill -INT $$")
    assert p.returncode == 2 and ran == ["echo U2", "echo U1"], p.stdout + p.stderr


def test_after_fe_ran_the_undos_an_exit_replays_none(tmp_path):
    p, evd, ran = replay(tmp_path, body="undone; stop 'a STOP after FE'")
    assert p.returncode == 2 and ran == [] and not list(evd.glob("UNDO-*.txt")), p.stdout + p.stderr


# ---- G2-HWKITC B5: the lab identity is never the operator's call ---------------------------------------------------------

@pytest.mark.parametrize("call,key,value", [(CALL, "LABNAME", CALL), (CALL, "LABNAME", CALL.lower() + "-7"),
                                            ("K1AB", "LABSHORT", "k1ab")])
def test_a_lab_identity_equal_to_the_operators_call_stops_before_any_box_call(tmp_path, call, key, value):
    # red-before (44b611ca): LABNAME=<the call> passed its grammar and reached `lhpc config ... node_name <call>` over ssh
    p, ssh = live_copy(tmp_path, env={"OPERATOR_CALL": call, key: value})
    assert p.returncode == 2 and f"STOP: {key} is the operator's call" in p.stdout and not ssh, p.stdout + p.stderr
    assert call.split("-")[0].lower() not in (p.stdout + p.stderr).lower()


@pytest.mark.parametrize("call", ["", CALL + "-9", CALL.lower()])
def test_a_live_run_without_a_plain_operators_call_stops_before_any_box_call(tmp_path, call):
    # G2C-SR M1: rf-proof.sh's own call check does not run when it is sourced; with no call the identity check and the
    # redactor's mask had nothing to compare (red-before 3a4a0af3: an empty call ran on to the FWSHA check)
    p, ssh = live_copy(tmp_path, env={"OPERATOR_CALL": call})
    assert p.returncode == 2 and "STOP: OPERATOR_CALL is not a callsign" in p.stdout and not ssh, p.stdout + p.stderr
    assert not call or call.split("-")[0].lower() not in (p.stdout + p.stderr).lower()


def test_a_lab_identity_that_only_contains_the_call_runs_on(tmp_path):
    p, _ = live_copy(tmp_path, env={"OPERATOR_CALL": "K1AB", "LABNAME": "K1ABlab", "LABSHORT": "K1A"})
    assert "operator's call" not in p.stdout and "STOP: FWSHA is not a 40-hex sha" in p.stdout, p.stdout + p.stderr


# ---- G2-RELP4b B6: the manifest is the last write of a live run ------------------------------------------------------------

@pytest.mark.parametrize("failed", ["", "FW9: the page gives LAN code 000\n"])
def test_the_evidence_manifest_holds_after_the_runs_last_line(tmp_path, failed):
    # red-before (13c5b1be): SHA256SUMS listed run.log, then say appended the "evidence" (and "FAILED rows") line to it:
    # sha256sum -c failed on run.log after every live run
    body = (f'LOG="$EVD/run.log"; printf %s {failed!r} > "$EVD/FAILED.txt"; say "a line before RE"; rend; echo "RC=$?"')
    p, evd = proof(tmp_path, body)
    assert f"RC={1 if failed else 0}" in p.stdout and "evidence " in p.stdout, p.stdout + p.stderr
    assert ("FAILED rows: " in p.stdout) is bool(failed)
    c = subprocess.run(["sha256sum", "-c", "--quiet", "SHA256SUMS"], cwd=evd, capture_output=True, text=True, check=False)
    assert c.returncode == 0 and "run.log" in (evd / "SHA256SUMS").read_text(), c.stdout + c.stderr


# ---- G2-RELP4b B5: a first start has no start log yet: its count and size are 0; an unreadable log is no number ------------

@pytest.mark.parametrize("log, count, size", [(None, "0", "0"), ("other line\n", "0", "11"),
                                              ("Final Tx power: 10 dBm\nFinal Tx power: 10 dBm\n", "2", "46")])
def test_the_start_log_count_and_size_before_a_first_start(tmp_path, log, count, size):
    # red-before (13c5b1be): with no start log the count printed nothing (grep ... || true), so mtstart STOPped a first start
    rtb = tmp_path / "rt"
    (rtb / "logs").mkdir(parents=True)
    if log is not None:
        (rtb / "logs" / "start-meshtastic-868-r2.log").write_text(log)
    p, _ = proof(tmp_path, f'RTB="{rtb}"; . <(grep -E "^(ftx|fsz)[(]" "{PROOF}"); bash -c "echo SIZE \\$($(fsz r2)); $(ftx r2)"; echo "RC=$?"')
    assert p.stdout.splitlines() == [f"SIZE {size}", count, "RC=0"], p.stdout + p.stderr


def test_an_unreadable_start_log_gives_no_count(tmp_path):
    rtb = tmp_path / "rt"
    (rtb / "logs").mkdir(parents=True)
    f = rtb / "logs" / "start-meshtastic-868-r2.log"
    f.write_text("Final Tx power: 10 dBm\n")
    f.chmod(0)
    try:
        p, _ = proof(tmp_path, f'RTB="{rtb}"; . <(grep -E "^ftx[(]" "{PROOF}"); bash -c "$(ftx r2)" 2>/dev/null; echo "RC=$?"')
    finally:
        f.chmod(0o644)
    assert p.stdout.splitlines() == ["RC=1"], p.stdout + p.stderr       # no number: mtstart's check STOPs


# ---- LAN_CERT: the console's remote-auth needs a client cert from the LAN (GO-D FW0 got 403 without one) -------------------

def test_lan_sends_the_client_cert_only_when_lan_cert_is_set(tmp_path):
    # red-before (9aa5ad11): lan() sent no client cert at all: FW0 got 403 from the console's remote-auth
    bin_ = tmp_path / "cb"
    bin_.mkdir()
    (bin_ / "curl").write_text('#!/bin/bash\nprintf "%s\\n" "$*" >> "$ARGV"; echo 200\n')
    (bin_ / "curl").chmod(0o755)
    argv = tmp_path / "argv"
    p, _ = proof(tmp_path, 'HOSTIP=192.0.2.10; lan a.txt 8443; LANCERT=/x/lan-cert.pem; lan b.txt 8443; echo "codes $LANCODE"',
                   bin_, env={"ARGV": str(argv)})
    calls = argv.read_text().splitlines()
    assert calls[0] == "-sk --max-time 10 -o /dev/null -w %{http_code} https://192.0.2.10:8443/", calls
    assert calls[1] == "-sk --cert /x/lan-cert.pem --max-time 10 -o /dev/null -w %{http_code} https://192.0.2.10:8443/", calls
    assert "codes 200" in p.stdout, p.stderr


def _cert(tmp_path, mode=0o600, name="lan-cert.pem"):
    c = tmp_path / name
    c.write_text("-----BEGIN CERTIFICATE-----\n")
    c.chmod(mode)
    return c


@pytest.mark.parametrize("kind", ["mode644", "missing", "relative", "dir", "symlink"])
def test_a_lan_cert_that_is_not_a_600_file_stops_before_any_box_call(tmp_path, kind):
    if kind == "mode644":
        v = str(_cert(tmp_path, 0o644))
    elif kind == "missing":
        v = str(tmp_path / "none.pem")
    elif kind == "relative":
        _cert(tmp_path)
        v = "lan-cert.pem"
    elif kind == "dir":
        (tmp_path / "d").mkdir()
        v = str(tmp_path / "d")
    else:
        (tmp_path / "l.pem").symlink_to(_cert(tmp_path))
        v = str(tmp_path / "l.pem")
    p, ssh = live_copy(tmp_path, lab={"LAN_CERT": v}, env=INPUTS)
    assert p.returncode == 2 and "STOP: LAN_CERT: " in p.stdout + p.stderr and not ssh, p.stdout + p.stderr


def test_a_600_lan_cert_passes_its_check(tmp_path):
    # control: a good file passes the LAN_CERT check (the run stops later, at the git prep of the fake repo, before any box call)
    p, ssh = live_copy(tmp_path, lab={"LAN_CERT": str(_cert(tmp_path))}, env=INPUTS)
    assert "LAN_CERT" not in p.stdout + p.stderr and not ssh, p.stdout + p.stderr


def test_lan_cert_is_a_lab_key_of_path_form(tmp_path):
    p, ssh = live_copy(tmp_path, lab={"LAN_CERT": str(tmp_path / "a.pem") + PROBE}, env=INPUTS)
    assert p.returncode == 2 and "STOP: LAN_CERT: " in p.stdout + p.stderr and not ssh, p.stdout + p.stderr
