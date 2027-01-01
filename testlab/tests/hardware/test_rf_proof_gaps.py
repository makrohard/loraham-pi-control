"""The kit carries what the 0.14.0 RF sheet proved (testlab/hardware/rf-proof.sh, hardware-proof.md): row 5 proves the shipped
Reticulum defaults (rnode_framing is READ and must be yes; MeshChat's own start announce is heard and counted, never asked
for), rows 8 and 9 drive both ends at the minimum with an undo from the recorded value only, and the pre-step M (mcset.py)
copies each stack row's instance settings, keeps them, and names every job that is not a PASS."""
import os
import re
import shutil
import socket
import subprocess
import sys
import threading

import pytest
from test_rf_proof import run_dry, table_rows
from test_rf_proof_guards import HW, TXH, source_only, stop_lines


def dry(tmp_path, lane="full", **env):
    d = tmp_path / f"dry-{len(list(tmp_path.glob('dry-*')))}"
    d.mkdir()
    return run_dry(d, lane, HW / "rf-proof.sh", env)


def block(out, row):
    """The dry output of one row: from its '== ROW <row>' line to the next '== ROW'."""
    m = re.search(rf"^== ROW {row}\n(.*?)(?=^== ROW )", out, re.MULTILINE | re.DOTALL)
    assert m, f"no ROW {row} in the dry output"
    return m.group(1)


# ---- row 5: the shipped defaults -----------------------------------------------------------------------------------------

# a Reticulum row (ROW: 5 or 12) on a stand-in box: the framing and backend reads answer FR and BE, any other command is
# only recorded; the row's power read (spower) is where it would go on
RNSROW = ('MODE=live; SCRATCH=$EVD; needs() { return 0; }; undo_push() { :; }; undo_mark() { echo 0; }; nonce() { echo rfkit 0a1b2c3d; }; '
          'must() { case $2 in *-framing0.txt) printf "%s\\n" "$FR" > "$OUT/$2";; *-backend0.txt) printf "%s\\n" "$BE" > "$OUT/$2";; '
          '*) echo "MUST $2" >> "$EVD/ran.txt";; esac; XRC=0; }; spower() { echo REACHED; exit 0; }; keep KZ r2; "row_$ROW" Z:KZ')


@pytest.mark.parametrize("fr", ["no", "", "yes no", "maybe"])
def test_row_5_stops_unless_rnode_framing_reads_yes_and_sets_nothing(tmp_path, fr):
    # red-before (fe33ead8): a 'no' was set to yes by the kit (undo + rt_set), so the product default was never proven
    r, evd = source_only(tmp_path, RNSROW, FR=fr, BE="spi", ROW="5")
    assert r.returncode == 2, r.stdout + r.stderr
    assert stop_lines(r) == [f"STOP: row 5: rnode_framing reads '{fr}', not yes (the product default): "
                             "the kit sets nothing, no TX"]
    assert not (evd / "ran.txt").exists()                  # nothing after the read: no set, no start


@pytest.mark.parametrize("row, be", [("5", "spi"), ("12", "daemon")])
def test_a_reticulum_row_goes_on_when_framing_and_its_backend_read_the_rows(tmp_path, row, be):
    # red-before (82dc98ad), 12: "row_12: command not found", rc 127 (5 went on: it read no backend)
    r, evd = source_only(tmp_path, RNSROW, FR="yes", BE=be, ROW=row)
    assert r.returncode == 0 and "REACHED" in r.stdout, r.stdout + r.stderr
    assert not (evd / "ran.txt").exists()


@pytest.mark.parametrize("row, be, got", [("5", "spi", "daemon"), ("5", "spi", ""), ("5", "spi", "spi daemon"),
                                          ("12", "daemon", "spi"), ("12", "daemon", "")])
def test_a_reticulum_row_stops_unless_the_radio_saves_its_backend_and_sets_nothing(tmp_path, row, be, got):
    # red-before (82dc98ad): row 5 never read the backend (it reached its power read with any backend: rc 0, REACHED), and
    # row 12 did not exist ("row_12: command not found", rc 127)
    r, evd = source_only(tmp_path, RNSROW, FR="yes", BE=got, ROW=row)
    assert r.returncode == 2, r.stdout + r.stderr
    assert stop_lines(r) == [f"STOP: row {row}: backend reads '{got}', not {be} (the row's backend): the kit sets nothing, no TX"]
    assert not (evd / "ran.txt").exists()                  # nothing after the reads: no set, no start


def test_row_5_listens_before_the_meshchat_start_and_counts_its_announce(tmp_path):
    # red-before (fe33ead8): MeshChat started before the PC listened, outside tx, and the kit asked for an announce (curl)
    d = dry(tmp_path)
    assert d.rc == 0, d.err[-2000:]
    b = block(d.out, 5)
    lines = b.splitlines()
    ex = next(i for i, x in enumerate(lines) if "rns-exchange" in x and "[dry] PC > 5-peer.txt" in x)
    st = next(i for i, x in enumerate(lines) if x.startswith("  [dry] Z > 5-start.txt:"))
    assert ex < st, "the PC does not listen before the MeshChat start"
    assert lines[st - 1].startswith("TX | Z:r2 | 2 | control | must 5-start.txt"), lines[st - 1]   # 2 frames: LXMF + audio call
    assert lines[st + 1] == "FRAME | Z:r2 | control"
    assert " 420 " in lines[ex]
    assert "/api/v1/announce" not in b and "rnode_framing yes" not in b and "rnode_framing no" not in b
    assert sum(1 for x in lines if x.startswith("  [dry] Z > 5-start.txt:")) == 1


def test_row_12_calls_one_announce_once_meshchat_answers_and_releases_the_pc_only_after_it(tmp_path):
    # red-before (8e52a31e, a21's kit run): row 12 had only MeshChat's start announce, which can lose its emission second to
    # RNS's own path-response announce (nothing on air: BOX-ANNOUNCE not heard). Now one announce call once MeshChat answers
    # on its port (bounded); row 5 keeps the start announce alone. red-before (4078ef72, a21's kit run 00:01Z): the go file
    # came before the call, so the PC's second announce could meet the call's frames; now the RNode's power check and the
    # reserves stay before the call, the go file follows it
    d = dry(tmp_path)
    assert d.rc == 0, d.err[-2000:]
    lines = block(d.out, 12).splitlines()
    st = next(i for i, x in enumerate(lines) if x.startswith("  [dry] H > 12-start.txt:"))
    pw = next(i for i, x in enumerate(lines) if "12-rnode-power-2.txt" in x)
    go = next(i for i, x in enumerate(lines) if "12-tx2-go.txt" in x)
    up = [i for i, x in enumerate(lines) if x.startswith("  [dry] H > 12-meshchat.txt:")]
    an = [i for i, x in enumerate(lines) if x.startswith("  [dry] H > 12-announce.txt:")]
    assert len(up) == 1 and len(an) == 1 and st < pw < up[0] < an[0] < go, (st, pw, go, up, an)
    ex = next(x for x in lines if "rns-exchange" in x and "[dry] PC > 12-peer.txt" in x)
    assert ex.rstrip().endswith("12-tx2.go 2"), ex           # the peer awaits 2 box announces (the start's + the call's)
    assert next(x for x in block(d.out, 5).splitlines() if "[dry] PC > 5-peer.txt" in x).rstrip().endswith("5-tx2.go 1")
    assert "seq 1 60" in lines[up[0]] and "/dev/tcp/127.0.0.1/8790" in lines[up[0]]
    assert re.match(r"TX \| H:r[0-9]+ \| 2 \| control \| must 12-announce\.txt", lines[an[0] - 1]), lines[an[0] - 1]
    assert "/api/v1/announce" in lines[an[0]]
    assert ("; start's announce heard 1970-01-01T00:00:00Z (product), the kit's call heard on air 9999-12-31T23:59:59Z (button)"
            in block(d.out, 12))
    assert "/api/v1/announce" not in block(d.out, 5) and "5-meshchat.txt" not in block(d.out, 5)


def test_row_12_proves_both_announces_on_air_the_start_before_the_kits_call_and_the_call_after(tmp_path):
    # red-before (6e3b790b): the PC took the box's FIRST announce, the start's or the kit's call's, and row 12 said nothing of
    # which: the call masked the product, and a later announce was never recorded. Now the PC's second before the call is
    # recorded: the first heard must be strictly earlier (the start's), a later one at or after it (the call's); either
    # missing (DRY_ANNLATE: first heard at the call; DRY_ANN2MISS) is the peer -> box FAIL by name, and box -> peer is not run
    # after it; the call heard in its own second (DRY_ANN2AT) is the call's
    d = dry(tmp_path)
    ln = [x for x in block(d.out, 12).splitlines() if x.startswith("data: row 12: the PC heard the box at ")]
    ct = r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ"
    assert len(ln) == 1 and re.fullmatch(r"data: row 12: the PC heard the box at 1970-01-01T00:00:00Z, again at or after the "
                                         rf"kit's announce call \({ct}\) at 9999-12-31T23:59:59Z", ln[0]), ln
    assert "NOT heard" not in d.out + d.err and "the PC heard the box" not in block(d.out, 5)
    for knob, why in (("DRY_ANNLATE", rf"the start's announce NOT heard before the kit's call at ({ct}) \(heard \1\)"),
                      ("DRY_ANN2MISS", rf"the kit's announce call at {ct}: API accepted, not heard on air")):
        r = dry(tmp_path, **{knob: "12"})
        res = {x.split(" | ")[6]: x.split(" | ")[9] for x in block(r.out, 12).splitlines() if x.startswith("REPORT | 12 | ")}
        assert re.fullmatch("FAIL: row 12 peer -> box: " + why, res["peer -> box"]), (knob, res)
        assert re.fullmatch("NOT RUN: after peer -> box FAIL: row 12 peer -> box: " + why, res["box -> peer"]), (knob, res)
        assert "12-announce.txt" in block(r.out, 12)
    at = dry(tmp_path, DRY_ANN2AT="12")
    res = {x.split(" | ")[6]: x.split(" | ")[9] for x in block(at.out, 12).splitlines() if x.startswith("REPORT | 12 | ")}
    assert res == {"peer -> box": "DRY-PASS", "box -> peer": "DRY-PASS"}, res


def test_row_12_fails_without_an_announce_call_when_meshchat_does_not_answer(tmp_path):
    d = dry(tmp_path, DRY_MCDOWN="12")
    b = block(d.out, 12)
    assert "row 12: MeshChat does not answer on 127.0.0.1:8790 within 60 s (12-meshchat.txt): no announce call" in d.out + d.err
    assert "12-announce.txt" not in b


def test_row_5_journals_the_meshchat_stop_before_its_start(tmp_path):
    # a24 M2 (G3): a STOP after the start must stop MeshChat: its guarded stop is journalled before the start runs
    lines = block(dry(tmp_path).out, 5).splitlines()
    st = next(i for i, x in enumerate(lines) if x.startswith("  [dry] Z > 5-start.txt:"))
    un = [i for i, x in enumerate(lines) if x.startswith("  [dry] undo += Z: ") and "stack stop meshchat@r2 --yes" in x]
    assert un and un[-1] < st, "no MeshChat stop journalled before its start"


def test_row_5_needs_no_set_form():
    text = (HW / "rf-proof.sh").read_text()
    assert re.search(r'\[5\]="start stop rt_get rt_pget rx_mchat"', text)
    assert "[rt_set]=" not in text


# ---- rows 8 and 9: both ends at the minimum ------------------------------------------------------------------------------

def test_rows_8_and_9_drive_both_ends_at_the_minimum():
    rows = {r[0]: r for r in table_rows()}
    assert rows["8"][5] == "min,min" and rows["9"][5] == "min,min"
    doc = (HW / "hardware-proof.md").read_text()
    for r in ("8 | daemon text frames | box H, Meshstick 868", "9 | daemon text frames | box H, PineDio 868"):
        assert f"| {r} | the Zero, board 868 | minimum, restored / minimum, restored |" in doc


@pytest.mark.parametrize("row", ["8", "9"])
def test_rows_8_and_9_set_the_zero_to_the_minimum_with_the_recorded_undo(tmp_path, row):
    # red-before (fe33ead8): the Zero's end ran as-is (no set, no undo)
    b = block(dry(tmp_path, "fast").out, row)
    assert f"  [dry] Z > {row}-set-b.txt: " in b and "daemon r2 --set POWER=2 --yes" in b
    assert "  [dry] undo += Z: @pset Z r2 10" in b


NOREC = ('keep HMS r5; keep Z868 r2; needs() { :; }; undo_mark() { echo 0; }; started() { :; }; '
         'jpower() { echo "JPOWER $*" >> "$EVD/ran.txt"; }; pset() { XRC=0; SET=1; }; '
         'dpower() { local p=10; [ -z "${SET:-}" ] || p=2; printf "STATUS FREQ=868.1 SF=9 POWER=%s\\n" "$p" > "$OUT/PW-$3.txt"; '
         '[ -n "${REC:-}" ] && keep "P_$3" "$p"; return 0; }; '
         'tx() { exit 7; }; txron() { :; }; txframe() { exit 7; }; RADIO_HMS="H meshstick-1262 868 serial=S"; frame_row 8 H:HMS Z:Z868 min,min -')


@pytest.mark.parametrize("rec, rc", [("1", 7), ("", 2)])
def test_a_min_endpoint_without_a_recorded_power_stops_before_any_change(tmp_path, rec, rc):
    # red-before (fe33ead8): an unrecorded power fell back to 10 and that became the undo's value
    r, evd = source_only(tmp_path, NOREC, REC=rec)
    assert r.returncode == rc, r.stdout + r.stderr
    if rc == 2:
        assert stop_lines(r) == ["STOP: row 8: no recorded power of H:r5: no undo, no set, no TX"]
        assert not (evd / "ran.txt").exists()
    else:
        assert (evd / "ran.txt").read_text().splitlines() == ["JPOWER H r5 10", "JPOWER Z r2 10"]


# ---- the pre-step M ------------------------------------------------------------------------------------------------------

def test_m_runs_one_job_per_stack_row_after_r1_in_the_full_lane(tmp_path):
    # red-before (fe33ead8): there was no pre-step
    d = dry(tmp_path)
    assert d.rc == 0, d.err[-2000:]
    assert d.out.index("== ROW R1") < d.out.index("== ROW MT") < d.out.index("== ROW M\n") < d.out.index("== ROW 7")
    assert "3-mtbe-pre-Z.txt" in block(d.out, "MT") and "3-mtpow-pre-Z.txt" in block(d.out, "MT")
    b = block(d.out, "M")
    assert "M J1 meshcom@r1: NOT RUN: no per-radio callsign given (MCSET_J1)" in b
    want = [("H", "M-J2-graywolf@r1.txt", "J2 graywolf graywolf@433.toml r1 call 8443"),
            ("Z", "M-J3-meshtastic@r2.txt", "J3 meshtastic meshtastic@868.toml r2 node_name,node_short 8443"),
            ("Z", "M-J4-meshcore@r2.txt", "J4 meshcore meshcore.toml r2 file_node_name 8443")]
    got = [x for x in b.splitlines() if x.startswith("  [dry] ")]
    assert len(got) == 3, got
    for (box, f, args), line in zip(want, got, strict=True):
        assert line.startswith(f"  [dry] {box} > {f}: (stdin) cd ") and f"/venv/lhpc/bin/python - {args} " in line, line


def test_m_is_off_in_the_fast_lane_and_by_choice(tmp_path):
    assert "M: MCSET=off: the pre-step is not run" in block(dry(tmp_path, "fast").out, "M")
    assert "M: MCSET=off: the pre-step is not run" in block(dry(tmp_path, "full", MCSET="off").out, "M")
    b = block(dry(tmp_path, "fast", MCSET="on").out, "M")                                   # on, but no stack row runs
    assert "[dry]" not in b and "MCSET=off" not in b


@pytest.mark.parametrize("env, msg", [({"MCSET": "yes"}, "STOP: MCSET=on|off"),
                                      ({"MCSET_J1": "n0call"}, "STOP: MCSET_J1 is not a callsign[-SSID] or 'global'"),
                                      ({"MCSET_J1": "N0CALL-123"}, "STOP: MCSET_J1 is not a callsign[-SSID] or 'global'")])
def test_a_bad_mcset_input_stops_at_the_start(tmp_path, env, msg):
    d = dry(tmp_path, **env)
    assert d.rc == 2 and msg in d.err, d.err[-500:]
    assert "== ROW" not in d.out


def test_the_j1_value_goes_on_stdin_only(tmp_path):
    d = dry(tmp_path, MCSET_J1="N0CALL-1")
    assert d.rc == 0, d.err[-2000:]
    assert "N0CALL" not in d.out + d.err
    assert "[dry] H > M-J1-meshcom@r1.txt: (stdin) cd " in block(d.out, "M")


def test_the_redactor_and_the_end_scan_cover_the_j1_value(tmp_path):
    r, _ = source_only(tmp_path, 'MCSET_J1=N0CALL-7; OPERATOR_CALL=ZZ9ZZZ; printf "a N0CALL-7 b\\n" | redact; '
                                   'printf "N0CALL-7\\n" > "$EVD/x.txt"; secret_scan; echo AFTER')
    assert r.stdout.splitlines()[0] == "a <REDACTED> b", r.stdout
    assert "FAIL: RE: the J1 callsign in the evidence" in r.stderr and "AFTER" not in r.stdout


MJOB_LIVE = ('MCSET=on; MCSET_J1=; MCSET_PY=x; RUN="2"; WEBPORT=8443; RADIO_H433="H loraham 433"; keep H433 r1; '
             'printf "| job | box | instance | verdict |\\n" > "$EVD/MCSET.md"; '
             'XIN() { printf "%s\\n" "$V" > "$OUT/$2"; XRC=${XR:-0}; }; row_M; echo AFTER')


@pytest.mark.parametrize("v, xr, md, notrun, unres", [
    ("JOB J2 graywolf@r1 PASS: set call", "0", "| J2 | H | graywolf@r1 | PASS: set call |", False, False),
    ("JOB J2 graywolf@r1 NOOP: no source file graywolf@433.toml", "0", "| J2 | H | graywolf@r1 | NOOP: no source file graywolf@433.toml |", False, False),
    ("JOB J2 graywolf@r1 STOP: M1: x", "0", "| J2 | H | graywolf@r1 | STOP: M1: x |", True, False),
    ("JOB J2 graywolf@r1 UNRESOLVED: M3: y", "0", "| J2 | H | graywolf@r1 | UNRESOLVED: M3: y |", True, True),
    ("", "1", "| J2 | H | graywolf@r1 | UNKNOWN: helper rc 1 |", True, True),
    # a24 M3 (G13): a helper that ended rc != 0 after printing a verdict: its state is unknown, never that verdict
    ("JOB J2 graywolf@r1 PASS: set call", "1", "| J2 | H | graywolf@r1 | UNKNOWN: helper rc 1 |", True, True),
])
def test_m_records_each_jobs_verdict_and_names_what_is_not_a_pass(tmp_path, v, xr, md, notrun, unres):
    r, evd = source_only(tmp_path, MJOB_LIVE, V=v, XR=xr)
    assert r.returncode == 0 and "AFTER" in r.stdout, r.stdout + r.stderr          # a job never stops the run
    assert (evd / "MCSET.md").read_text().splitlines()[-1] == md
    assert (evd / "NOT-RUN.txt").exists() == notrun
    assert (evd / "UNRESOLVED.txt").exists() == unres


def test_m_skips_a_row_that_does_not_run(tmp_path):
    r, evd = source_only(tmp_path, MJOB_LIVE.replace("keep H433 r1; ", "keep H433 r1; keep SKIP_2 'absent: radio H433'; "), V="x")
    assert r.returncode == 0, r.stderr
    assert (evd / "MCSET.md").read_text().splitlines()[-1] == "| J2 | - | graywolf | NOT RUN: row 2: absent: radio H433 |"


def _helper(tmp_path, override, files=None):
    rt = tmp_path / "rt"
    (rt / "config" / "stacks").mkdir(parents=True)
    (rt / "venv" / "lhpc" / "bin").mkdir(parents=True)
    lh = rt / "venv" / "lhpc" / "bin" / "lhpc"
    lh.write_text("#!/bin/sh\necho refused; exit 3\n")
    lh.chmod(0o755)
    for n, t in (files or {}).items():
        (rt / "config" / "stacks" / n).write_text(t)
    text = f"OVERRIDE = '{override}'\n" + (HW / "mcset.py").read_text()
    return subprocess.run(["python3", "-I", "-", "J1", "meshcom", "meshcom.toml", "r1", "mc_callsign", "8443", str(rt)],
                          input=text, capture_output=True, text=True, timeout=60, check=False, env={"PATH": os.environ["PATH"]})


def test_the_helper_is_a_noop_without_its_source_file(tmp_path):
    p = _helper(tmp_path, "-")
    assert p.returncode == 0 and p.stdout.strip() == "JOB J1 meshcom@r1 NOOP: no source file meshcom.toml", p.stdout + p.stderr


def test_the_helper_takes_the_override_from_its_stdin_prelude(tmp_path):
    # the source has no mc_callsign: only the override gives the job a value, so it reaches M0 (the refused list: STOP)
    p = _helper(tmp_path, "N0CALL-2", {"meshcom.toml": 'other = "x"\n'})
    assert p.returncode == 0, p.stderr
    assert p.stdout.splitlines()[-1].startswith("JOB J1 meshcom@r1 STOP: M0: the instance list is refused"), p.stdout
    assert "M0 source=meshcom.toml keys=mc_callsign " in p.stdout
    q = _helper(tmp_path / "b", "-", {"meshcom.toml": 'other = "x"\n'})
    assert q.stdout.strip() == "JOB J1 meshcom@r1 NOOP: none of the job's keys in the source", q.stdout


# ---- row 4 runs only after J4 checked MeshCore's mode --------------------------------------------------------------------

ROW4_M = ('MCSET=${MC:-on}; MCSET_J1=; MCSET_PY=x; RUN="${RR:-4}"; WEBPORT=8443; RADIO_Z868="Z loraham 868"; keep Z868 r2; [ -z "${PRE:-}" ] || keep SKIP_4 "absent: radio Z868"; '
          'printf "| job | box | instance | verdict |\\n" > "$EVD/MCSET.md"; '
          'XIN() { printf "%s\\n" "$V" > "$OUT/$2"; XRC=0; }; row_M; echo "SKIP4=$(getk SKIP_4)"')
MODE_STOP = ("JOB J4 meshcore@r2 STOP: M1: the node's mode reads 'repeater', not chat: row 4's node would relay frames the kit "
             "never counts; nothing set")


@pytest.mark.parametrize("env, want", [
    ({"V": MODE_STOP}, "SKIP4=J4: " + MODE_STOP.split("meshcore@r2 ", 1)[1]),
    ({"MC": "off", "V": "x"}, "SKIP4=MCSET=off: J4 did not check MeshCore's mode"),
    ({"V": "JOB J4 meshcore@r2 PASS: set node_name"}, "SKIP4="),                  # mode checked: row 4 runs
    # fail closed (handler DEC): only a J4 PASS lets row 4 run
    ({"V": "JOB J4 meshcore@r2 STOP: M1: 'x' maps to 0 parameters of meshcore"}, "SKIP4=J4: STOP: M1: 'x' maps to 0 parameters of meshcore"),
    ({"V": "JOB J4 meshcore@r2 NOOP: no source file meshcore.toml"}, "SKIP4=J4: NOOP: no source file meshcore.toml"),
    ({"V": ""}, "SKIP4=J4: UNKNOWN: helper rc 0"),
    ({"MC": "off", "RR": "3", "V": "x"}, "SKIP4="),                                # row 4 not in this run: nothing kept
    ({"MC": "off", "V": "x", "PRE": "1"}, "SKIP4=absent: radio Z868"),             # an earlier reason stays
])
def test_row_4_is_not_run_unless_j4_checked_the_mode(tmp_path, env, want):
    # red-before (5ef04ac0, a24 N2): a J4 mode STOP or MCSET=off left row 4 running in a repeater mode
    r, _ = source_only(tmp_path, ROW4_M, **env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.stdout.splitlines()[-1] == want


def test_row_4_with_mcset_off_is_not_run_by_name(tmp_path):
    d = dry(tmp_path, MCSET="off")
    assert d.rc == 0, d.err[-2000:]
    got = [ln for ln in d.out.splitlines() if re.fullmatch(r"NOT RUN: row 4 meshcore (box -> peer|peer -> box): MCSET=off: "
                                                           r"J4 did not check MeshCore's mode", ln)]
    assert len(got) == 2, d.out[-3000:]
    assert not re.search(r"^  \[dry\] Z > 4-", d.out, re.MULTILINE)        # nothing of row 4 runs


# ---- Meshtastic's air count (row 3): packets to the node itself are local; the kit's own sends come from its ledger ----------

from test_rf_proof_guards import BASE, MT, PRE, RUN, _rs  # noqa: E402


def _mj(ts, frm, to, **kw):
    import json as _json
    return _json.dumps({"timestamp": ts, "from": frm, "to": to, "size": 5, "bytes": "AABB", **kw}) + "\n"


SELF = _mj(PRE, 7, 7) + _mj(RUN, 7, 7) * 7 + _mj(RUN, 0, 7, want_ack=True) * 6   # GO-F row 3: 13 local API packets
AIR = _mj(RUN, 7, 4294967295, type="position")                                    # its one broadcast


@pytest.mark.parametrize("log, extra, want", [
    (SELF + AIR, "", "r1 1|"),                              # red-before (81c0f431): 14, FAIL (the GO-F row 3 run)
    (SELF + AIR, "keep MTX_H_r1 1; ", "r1 2|"),            # + the kit's own text send (never in this log)
    (SELF + AIR, "keep MTX_H_r1 1; keep MTX_H_r1 2; ", "r1 3|"),   # the ledger's last value counts
    (_mj(PRE, 0, 1) + _mj(RUN, 0, 1) * 11, "", "FAIL r1 11|"),     # no self-addressed packet: the node's number unknown, all count
], ids=["self-local", "ledger", "ledger-last", "unknown-node"])
def test_meshtastic_counts_air_frames_and_the_kits_own_sends(tmp_path, log, extra, want):
    _rs(tmp_path, BASE, {MT: log}, "", want, extra=extra)


@pytest.mark.parametrize("extra, want", [
    ("keep MT_H_r1 daemon; keep MTX_H_r1 1; ", "r1 1|"),   # on the daemon: its log mirrors the daemon's frames, the kit's send is one of them
    ("keep MT_H_r1 spi; keep MTX_H_r1 1; ", "r1 2|"),      # on spi: its own frames + the kit's own send (unchanged)
    ("keep MTX_H_r1 1; ", "r1 2|"),                        # no backend read by the kit: the safe side, as spi
], ids=["daemon", "spi", "unread"])
def test_a_meshtastic_radio_on_the_daemon_counts_its_log_as_a_mirror(tmp_path, extra, want):
    # red-before (6f94872c): daemon "r1 2|" (the Meshtastic log and the kit's send counted on top of the daemon's frames)
    _rs(tmp_path, BASE, {MT: SELF + AIR}, "", want, extra=extra)


def test_row_3_records_its_own_send_before_it_runs():
    text = (HW / "rf-proof.sh").read_text()
    body = text[text.index("row_3() {"):text.index("row_4() {")]
    assert body.index('keep "MTX_${b}_$r"') < body.index('form mt_send rid="$r" n="$n2"')


# ---- row 2: the tracker as-is (his word 2026-11-18) ------------------------------------------------------------------------

ROW2 = ('MODE=live; needs() { return 0; }; undo_mark() { echo 0; }; nonce() { echo rfkit 0a1b2c3d; }; keep H433 r1; '
        'started() { echo REACHED; exit 0; }; row_2 H:H433')


@pytest.mark.parametrize("env, out", [
    ({"TRACKER_CALL": "N0CALL-7", "TRACKER_DBM": "", "TRACKER_ASIS": "1"}, "row 2: the tracker as-is (his word 11-18: run as-is without power check)"),
    ({"TRACKER_CALL": "N0CALL-7", "TRACKER_DBM": "", "TRACKER_ASIS": ""}, "NOT RUN: row 2 kiss + graywolf box -> peer: no tracker power given at GO"),
    ({"TRACKER_CALL": "N0CALL-7", "TRACKER_DBM": "9", "TRACKER_ASIS": ""}, "REACHED"),
])
def test_row_2_runs_the_tracker_as_is_only_with_tracker_asis(tmp_path, env, out):
    # red-before (81c0f431): without TRACKER_DBM row 2 was always NOT RUN (no as-is input)
    r, _ = source_only(tmp_path, ROW2, **env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert any(ln.startswith(out) for ln in r.stdout.splitlines()), r.stdout


def test_a_bad_tracker_asis_stops_at_the_start(tmp_path):
    d = dry(tmp_path, TRACKER_ASIS="yes")
    assert d.rc == 2 and "STOP: TRACKER_ASIS is '' or 1" in d.err, d.err[-500:]


# ---- row 5 tells the box's announce by its LXMF address (handler DEC 11-18; GO-F row 5 failed on the display name) -------

def test_row_5_reads_the_boxs_lxmf_address_before_the_exchange_and_passes_it(tmp_path):
    # red-before (81c0f431): the exchange was given the fixed name "LHPC"; the box announced "Anonymous Peer"
    d = dry(tmp_path, DRY_MCHASH="c0ffee00d15ea5e0b0a710ad5eed1e55")
    assert d.rc == 0, d.err[-2000:]
    lines = block(d.out, 5).splitlines()
    rd = next(i for i, x in enumerate(lines) if x.startswith("  [dry] Z > 5-lxmf.txt: "))
    ex = next(i for i, x in enumerate(lines) if "rns-exchange" in x and "[dry] PC > 5-peer.txt" in x)
    assert rd < ex and "state/meshchat/identity" in lines[rd]
    assert " rns-exchange rfkit\\ " in lines[ex] and " c0ffee00d15ea5e0b0a710ad5eed1e55 420 " in lines[ex], lines[ex]
    assert " LHPC " not in lines[ex]


ROW5H = ('MODE=live; SCRATCH=$EVD; needs() { return 0; }; undo_push() { :; }; undo_mark() { echo 0; }; nonce() { echo rfkit 0a1b2c3d; }; '
         'must() { case $2 in 5-framing0.txt) echo yes > "$OUT/$2";; 5-backend0.txt) echo spi > "$OUT/$2";; 5-lxmf.txt) printf "%s\\n" "$H" > "${XRAW:-$OUT/$2}"; echo masked > "$OUT/$2";; esac; XRC=0; }; '
         'spower() { :; }; hpower() { :; }; tx() { echo "TX-REACHED $*"; exit 0; }; keep KZ r2; row_5 Z:KZ')


@pytest.mark.parametrize("h, stop", [("LXMF c0ffee00d15ea5e0b0a710ad5eed1e55", False), ("", True), ("LXMF c0ffee00", True),
                                     ("LXMF C0FFEE00D15EA5E0B0A710AD5EED1E55", True), ("Traceback (most recent call last):", True)])
def test_row_5_without_a_valid_lxmf_address_stops_before_any_tx(tmp_path, h, stop):
    r, _ = source_only(tmp_path, ROW5H, H=h)
    if stop:
        assert r.returncode == 2 and "TX-REACHED" not in r.stdout, r.stdout + r.stderr
        assert stop_lines(r) == ["STOP: row 5: no LXMF address of the box's MeshChat (5-lxmf.txt): the PC cannot tell its announce"]
    else:
        assert r.returncode == 0 and "TX-REACHED R5-rnode 1 control -- peer 5-peer.txt" in r.stdout, r.stdout + r.stderr
        assert " rns-exchange rfkit 0a1b2c3d c0ffee00d15ea5e0b0a710ad5eed1e55 420 " in r.stdout


# ---- the box's LXMF address stays out of the evidence (a24 N3, handler DEC 11-19) ---------------------------------------------

ADDR = "c0ffee00d15ea5e0b0a710ad5eed1e55"


def test_row_5_keeps_the_address_in_the_private_scratch_only(tmp_path):
    # red-before (63d7ee7a): the address was in 5-lxmf.txt (the evidence) and on the console data line
    r, evd = source_only(tmp_path, ROW5H, H=f"LXMF {ADDR}")
    assert r.returncode == 0, r.stdout + r.stderr
    assert ADDR not in "".join(ln for ln in r.stdout.splitlines() if ln.startswith("data: "))
    assert (evd / "lxmf.list").read_text() == ADDR + "\n" and (evd / "5-lxmf.raw").read_text() == f"LXMF {ADDR}\n"


def test_the_redactor_masks_an_lxmf_line_and_every_address_read(tmp_path):
    r, _ = source_only(tmp_path, f'SCRATCH=$EVD; printf "LXMF {ADDR}\\nheard {"ab" * 16} from {ADDR}\\n" | redact; echo; '
                                 f'echo {"ab" * 16} > "$SCRATCH/lxmf.list"; printf "heard {"ab" * 16}\\n" | redact')
    assert r.stdout.splitlines() == ["LXMF <LXMF>", f"heard {'ab' * 16} from {ADDR}", "", "heard <REDACTED>"], r.stdout


def test_a_peer_read_dump_of_a_corrupt_frame_loses_its_raw_bytes_and_the_end_scan_passes(tmp_path):
    # The live kit at 357667f6: one corrupt FromRadio frame on row 3's G2 read; the meshtastic library printed its raw bytes,
    # the box's full node id and names among them, and the end scan failed. red-before (34c76978): the evidence kept them.
    dump = tmp_path / "dump.txt"   # outside $EVD: only the captured copy is scanned
    dump.write_text("Error while parsing FromRadio bytes:b'\"]\\x08\\xd0\\n\\t!a1b2c3d4\\x12\\x08abcdtest'\n"
                    "google.protobuf.message.DecodeError: Wire format was corrupt\n")
    r, evd = source_only(tmp_path, f'OPERATOR_CALL=ZZ9ZZZ; capture 3-peer-read.txt cat "{dump}"; secret_scan; echo AFTER')
    assert (evd / "3-peer-read.txt").read_text() == ("Error while parsing FromRadio bytes: <raw bytes dropped>\n"
                                                     "google.protobuf.message.DecodeError: Wire format was corrupt\n")
    assert "ok: RE: no full node id" in r.stdout and r.stdout.splitlines()[-1] == "AFTER", r.stdout + r.stderr


def test_capture_writes_the_raw_output_only_to_the_scratch(tmp_path):
    r, evd = source_only(tmp_path, f'SCRATCH=$EVD/s; mkdir -p "$SCRATCH"; XRAW=$SCRATCH/raw capture f.txt echo "LXMF {ADDR}"; '
                                   'echo "rc=$XRC"; XRAW=/elsewhere capture g.txt echo x')
    assert (evd / "f.txt").read_text() == "LXMF <LXMF>\n" and (evd / "s" / "raw").read_text() == f"LXMF {ADDR}\n"
    assert "rc=0" in r.stdout and stop_lines(r) == ["STOP: g.txt: XRAW '/elsewhere' is not in the private scratch"]


def test_the_end_scan_fails_on_an_address_read_in_the_run(tmp_path):
    r, _ = source_only(tmp_path, f'SCRATCH=$EVD/s; mkdir -p "$SCRATCH"; echo {ADDR} > "$SCRATCH/lxmf.list"; OPERATOR_CALL=ZZ9ZZZ; '
                                 f'echo "x {ADDR}" > "$EVD/y.txt"; secret_scan; echo AFTER')
    assert "FAIL: RE: the box's LXMF address in the evidence" in r.stderr and "AFTER" not in r.stdout


# ---- rows 14 + 15: Meshtastic on the daemon backend (lane mt) --------------------------------------------------------------

MT_LEGS_14 = ["peer -> box", "box -> peer", "unplug + replug", "peer -> box after the replug", "box -> peer after the replug"]


def mtbe_cmds(out):
    """The dry backend-read command lines, the runtime's lhpc path as {LH}."""
    return [re.sub(r"\S+/lhpc ", "{LH} ", ln) for ln in out.splitlines() if re.match(r"  \[dry\] \w+ > \S*-mtbe", ln)]


# the tail of the backend read after `meshtastic@<rid>`: the start's plan, unanswered, mapped to one word
MTBE = (""" </dev/null | awk '/Run plan for /{p=1} /\\[start\\] meshtastic-bridge /{b=1} /\\[start\\] meshtastic /{m=1} """
        """END{if (p && m) print (b ? "daemon" : "spi")}'""")


def test_the_mt_lane_runs_rows_14_and_15_with_their_backend_reads(tmp_path):
    # red-before (6f94872c): "STOP: LANE=fast|full|rns", rc 2 (no lane mt, no rows 14 + 15)
    d = dry(tmp_path, "mt")
    assert d.rc == 0, d.err[-2000:]
    assert [(r[0], r[5], r[8]) for r in d.rows("REPORT")] == [("14", leg, "DRY-PASS") for leg in MT_LEGS_14] + [
        ("15", "box -> peer", "DRY-PASS"), ("15", "peer -> box", "DRY-PASS")]
    # the whole backend-read commands (B5); only the runtime's lhpc path varies
    assert mtbe_cmds(block(d.out, 14)) == [f"  [dry] H > 14-mtbe.txt: {{LH}} stack start meshtastic@r5{MTBE}"]
    assert mtbe_cmds(block(d.out, 15)) == [f"  [dry] H > 15-mtbe-a.txt: {{LH}} stack start meshtastic@r1{MTBE}",
                                           f"  [dry] Z > 15-mtbe-b.txt: {{LH}} stack start meshtastic@r1{MTBE}"]
    full = dry(tmp_path, "full")
    assert full.rc == 0 and not {r[0] for r in full.rows("REPORT")} & {"14", "15"}   # its own lane: the full lane's budget
    # row 3 (the Zero's board 868) reads its backend the same way before its start
    assert mtbe_cmds(block(full.out, 3)) == [f"  [dry] Z > 3-mtbe.txt: {{LH}} stack start meshtastic@r2{MTBE}"]


# a Meshtastic row (ROW: 3, 14 or 15) on stand-in boxes: the backend reads answer BEA (rows 3 + 14, row 15's A) and BEB (row 15's B),
# the bridge read BRV; any other command is only recorded; mt_up (the power read, then the start) is where it would go on
MTROW = ('MODE=live; needs() { return 0; }; undo_mark() { echo 0; }; nonce() { echo rfkit 0a1b2c3d; }; '
         'must() { case $2 in 3-mtbe.txt|14-mtbe.txt|15-mtbe-a.txt) printf "%s\\n" "$BEA" > "$OUT/$2";; 15-mtbe-b.txt) printf "%s\\n" "$BEB" > "$OUT/$2";; '
         '15-brv.txt) printf "BRV %s\\n" "$BRV" > "$OUT/$2";; *) echo "MUST $2" >> "$EVD/ran.txt";; esac; XRC=0; }; '
         'mt_up() { echo REACHED; exit 0; }; keep KH r5; keep KZ r1; "row_$ROW" H:KH Z:KZ')


@pytest.mark.parametrize("row, bea, beb, stop", [
    ("14", "spi", "", "row 14: backend reads 'spi', not daemon"), ("14", "", "", "row 14: backend reads '', not daemon"),
    ("15", "spi", "spi", "row 15: backend reads 'spi', not daemon"), ("15", "daemon", "daemon", "row 15: backend reads 'daemon', not spi"),
    ("3", "", "", "row 3: backend reads '', not spi"), ("3", "daemon", "", "row 3: backend reads 'daemon', not spi")])
def test_a_meshtastic_row_stops_unless_each_radio_starts_on_its_backend_and_sets_nothing(tmp_path, row, bea, beb, stop):
    # red-before (6f94872c): "row_14: command not found", rc 127 (no rows 14 + 15)
    r, evd = source_only(tmp_path, MTROW, ROW=row, BEA=bea, BEB=beb, BRV="0.1.2 True")
    assert r.returncode == 2 and "REACHED" not in r.stdout, r.stdout + r.stderr
    assert stop_lines(r) == [f"STOP: {stop} (the row's backend): the kit sets nothing, no TX"]
    assert not (evd / "ran.txt").exists()                  # nothing after the reads: no set, no start


def test_row_3_goes_on_when_its_radio_starts_on_spi(tmp_path):
    # green at 0b7f7320 too (row 3 read nothing then): the pass case beside the row 3 STOP cases above
    r, evd = source_only(tmp_path, MTROW, ROW="3", BEA="spi", BEB="", BRV="")
    assert r.returncode == 0 and "REACHED" in r.stdout, r.stdout + r.stderr
    assert not (evd / "ran.txt").exists()


# the start's plan as `lhpc stack start meshtastic@<rid>` prints it unanswered (heading, steps, the question, "Aborted.")
# row_MT with every box read answered from ZBE/Z4BE (the Zero's backends) and POW (each node's stored power); READ: the reads made
MTPRE = ('keep H433 r2; keep Z433 r3; keep HMS r5; keep Z868 r1; for k in H_r2 Z_r3 H_r5 Z_r1; do keep "MODEL_$k" m; done; '
         'keep CAP_H_m 17; keep CAP_Z_m "${CAP:-17}"; [ -z "$SKIP" ] || keep "SKIP_$SKIP" "box Z: absent"; '
         'X() { echo "$2" >> "$EVD/read.txt"; case $2 in *mtbe-pre-H.txt) echo daemon;; 3-mtbe*) echo "$ZBE";; 15-mtbe*) echo "$Z4BE";; '
         '*mtpow*) printf "%b\\n" "$POW";; *) echo "X $*" >> "$EVD/other.txt";; esac > "$OUT/$2"; XRC=0; }; row_MT')
MTPRE_ALL = ["3-mtbe-pre-Z.txt", "3-mtpow-pre-Z.txt", "14-mtbe-pre-H.txt", "15-mtbe-pre-H.txt", "15-mtbe-pre-Z.txt", "15-mtpow-pre-Z.txt"]


@pytest.mark.parametrize("run, skip, power, read", [
    ("3 14 15", "", "lora.tx_power: 14", MTPRE_ALL), ("3 14 15", "", "NONE", MTPRE_ALL),
    ("3 14 15", "15", "lora.tx_power: 17", MTPRE_ALL[:3]), ("7 1 2 4", "", "lora.tx_power: 27", [])])
def test_the_check_before_the_rows_reads_each_meshtastic_radio_of_the_run(tmp_path, run, skip, power, read):
    # a node that never started has no file (NONE): nothing to say; only a radio on spi sends with the node's own power
    r, evd = source_only(tmp_path, MTPRE, RUN=run, SKIP=skip, POW=power, ZBE="spi", Z4BE="spi")
    assert r.returncode == 0, r.stdout + r.stderr
    made = (evd / "read.txt").read_text().split() if (evd / "read.txt").exists() else []
    assert (made, (evd / "other.txt").exists()) == (read, False)


@pytest.mark.parametrize("env, stop", [
    ({"POW": "lora.tx_power: 27"}, ("row 3", "box Z", "r1", "'27'")), ({"POW": "lora.tx_power: 0"}, ("row 3", "box Z", "r1", "'0'")),
    ({"POW": "lora.tx_power: 16", "CAP": "14"}, ("row 3", "box Z", "r1", "power 16 above 14 dBm")),
    ({"POW": ""}, ("row 3", "box Z", "r1", "''")), ({"ZBE": "daemon"}, ("row 3", "'daemon', not spi")),
    ({"Z4BE": "daemon"}, ("row 15", "'daemon', not spi"))])
def test_a_wrong_backend_or_stored_power_ends_the_run_before_its_first_row(tmp_path, env, stop):
    r, evd = source_only(tmp_path, MTPRE, **{"RUN": "3 14 15", "SKIP": "", "POW": "lora.tx_power: 14", "ZBE": "spi", "Z4BE": "spi", **env})
    assert r.returncode == 2 and len(stop_lines(r)) == 1, r.stdout + r.stderr
    assert all(part in stop_lines(r)[0] for part in stop), stop_lines(r)
    assert not (evd / "other.txt").exists()


@pytest.mark.parametrize("stored, line", [(b"27", "lora.tx_power: 27\n"), (None, "NONE\n")])
def test_the_stored_power_is_read_from_the_nodes_own_file(tmp_path, stored, line):
    # a stand-in library: a LocalConfig whose lora.tx_power is the file's text
    rt = tmp_path / "rt"
    pkg = rt / "lib/meshtastic/protobuf"
    pkg.mkdir(parents=True)
    (pkg / "localonly_pb2.py").write_text("import types\n\n\nclass LocalConfig:\n    def ParseFromString(self, b):\n"
                                          "        self.lora = types.SimpleNamespace(tx_power=int(b))\n")
    py = rt / "build/tools/meshtastic-cli/.venv/bin/python"
    py.parent.mkdir(parents=True)
    py.write_text(f'#!/bin/sh\nPYTHONPATH="{rt}/lib" exec "{sys.executable}" "$@"\n')
    py.chmod(0o755)
    prefs = rt / "state/r9/meshtasticd/prefs"
    prefs.mkdir(parents=True)
    if stored is not None:
        (prefs / "config.proto").write_bytes(stored)
    r, _ = source_only(tmp_path, "form mt_spow rid=r9")
    assert r.returncode == 0 and r.stdout, r.stderr
    out = subprocess.run(["bash", "-c", r.stdout.replace("{RT}", str(rt))], stdin=subprocess.DEVNULL, cwd=tmp_path,
                         capture_output=True, text=True, timeout=60, check=False)
    assert (out.returncode, out.stdout) == (0, line), out.stderr[-1500:]


PLAN = ("OK    Run plan for 'meshtastic@r9': {n} component(s) in order.\n{steps}\nNext:\n  lhpc stack start meshtastic@r9 --yes\n\n"
        "Apply these changes? [y/N] Aborted.\n")
BRIDGE_STEPS = "  [daemon] start/ensure --radio 868\n  [start] meshtastic-bridge (band 868)\n  [start] meshtastic (band 868)\n"


@pytest.mark.parametrize("plan, want", [
    (PLAN.format(n=3, steps=BRIDGE_STEPS), "daemon\n"), (PLAN.format(n=1, steps="  [start] meshtastic (band 868)\n"), "spi\n"),
    ("ERR   meshtastic@r9: no such radio\n", ""), ("OK    Run plan for 'meshtastic@r9': 1 component(s) in order.\n", ""),
    (PLAN.format(n=1, steps="  [start] other (band 868)\n"), ""), ("  [start] meshtastic (band 868)\n", "")])
def test_the_backend_read_is_the_path_the_radios_start_would_run(tmp_path, plan, want):
    # red-before (0b7f7320): the form read the `value` line of `lhpc config ... backend` -> "spi" for every plan
    (tmp_path / "plan.txt").write_text(plan)
    lh = tmp_path / "lhpc"
    lh.write_text('#!/bin/sh\ncase "$*" in\n  "stack start meshtastic@r9") cat "${0%/*}/plan.txt";;\n'
                  '  "config meshtastic@r9 backend") printf "value   = spi\\n";;\nesac\n')
    lh.chmod(0o755)
    r, _ = source_only(tmp_path, "form mt_be rid=r9")
    assert r.returncode == 0 and r.stdout, r.stderr
    out = subprocess.run(["bash", "-c", r.stdout.replace("{LH}", str(lh))], stdin=subprocess.DEVNULL, cwd=tmp_path,
                         capture_output=True, text=True, timeout=60, check=False)
    assert (out.returncode, out.stdout) == (0, want), out.stderr[-1500:]


@pytest.mark.parametrize("brv, stop", [("0.1.2 True", None), ("0.1.10 True", None), ("0.1.1 True", "bridge 0.1.1, EU_433 True"),
                                       ("0.1.2 False", "bridge 0.1.2, EU_433 False"), ("", "bridge unreadable, EU_433 unreadable")])
def test_row_15_needs_the_bridge_with_eu_433_before_anything_starts(tmp_path, brv, stop):
    # red-before (6f94872c): "row_15: command not found", rc 127
    r, evd = source_only(tmp_path, MTROW, ROW="15", BEA="daemon", BEB="spi", BRV=brv)
    if stop is None:
        assert r.returncode == 0 and "REACHED" in r.stdout, r.stdout + r.stderr
    else:
        assert r.returncode == 2 and "REACHED" not in r.stdout, r.stdout + r.stderr
        assert stop_lines(r) == [f"STOP: row 15 needs M0b ({stop})"]
    assert not (evd / "ran.txt").exists()


# a stand-in bridge laid out as 0.1.2 ships it (loraham_mt/radio.py): REGIONS keyed by the RegionCode numbers, Region the
# protobuf enum wrapper whose Name(number) is the region's name
BRIDGE_RADIO = 'class Region:\n    @staticmethod\n    def Name(n):\n        return {2: "EU_433", 3: "EU_868"}[n]\n\n\nREGIONS = %s\n'
BRIDGE_PY = "src/loraham-meshtastic-bridge/.venv/bin/python"   # the bridge interpreter the form runs, under {RT}


@pytest.mark.parametrize("version, regions, line", [("0.1.2", "{3: None, 2: None}", "BRV 0.1.2 True"),
                                                    ("0.1.1", "{3: None}", "BRV 0.1.1 False")])
def test_row_15s_bridge_read_names_the_regions_of_the_bridge_as_it_ships(tmp_path, version, regions, line):
    # red-before (6447967a): the form's `k.name` on the int keys -> AttributeError, no BRV line (row 15: "bridge unreadable")
    rt = tmp_path / "rt"
    pkg = rt / "src/loraham-meshtastic-bridge/lib/loraham_mt"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text(f'__version__ = "{version}"\n')
    (pkg / "radio.py").write_text(BRIDGE_RADIO % regions)
    py = rt / BRIDGE_PY
    py.parent.mkdir(parents=True)
    py.write_text(f'#!/bin/sh\nPYTHONPATH="{pkg.parent}" exec "{sys.executable}" "$@"\n')
    py.chmod(0o755)
    r, _ = source_only(tmp_path, "form mt_brv")
    assert r.returncode == 0 and r.stdout, r.stderr
    out = subprocess.run(["bash", "-c", r.stdout.replace("{RT}", str(rt))], stdin=subprocess.DEVNULL, cwd=tmp_path,
                         capture_output=True, text=True, timeout=60, check=False)
    assert (out.returncode, out.stdout) == (0, line + "\n"), out.stderr[-1500:]


MTUP = ('MODE=live; started() { echo "START $3"; }; dpower() { echo "DPOWER $*"; }; spower() { echo "SPOWER $*"; }; '
        'pmust() { echo "PMUST $*"; echo 10 > "$OUT/$2"; XRC=0; }; must() { : > "$OUT/$2"; XRC=0; }; mt_ports() { printf "4935 9975 "; }; '
        'mt_up 14 H r5 "$BE" ""')


@pytest.mark.parametrize("be, want", [
    ("daemon", ["START daemon@r5", "DPOWER H r5 R14-H-r5", "START meshtastic@r5"]),
    ("spi", ["PMUST H 14-cap.txt mt_cap r5", "START meshtastic@r5", "SPOWER H mt_pget r5 R14-H-r5"])])
def test_a_meshtastic_radio_on_the_daemon_reads_the_daemons_power_before_its_start(tmp_path, be, want):
    # red-before (6f94872c): "mt_up: command not found" (row 3 read max_power + lora.tx_power only: spi-only keys)
    r, _ = source_only(tmp_path, MTUP, BE=be)
    assert r.returncode == 0, r.stdout + r.stderr
    assert [ln for ln in r.stdout.splitlines() if ln.split(" ")[0] in ("START", "DPOWER", "SPOWER", "PMUST")] == want


QS = ('MODE=live; QM=4; printf "ROW r5 meshstick-1262 868 True serial=X port= hp=False\\n" > "$OUT/R0-H-radios.txt"; '
      'must() { printf "%b" "$QS" > "$OUT/$2"; echo "$3" > "$EVD/cmd.txt"; XRC=0; }; mtqs H r5 14-qs.txt; echo "RC=$?"')


@pytest.mark.parametrize("qs, fail", [("QueueStatus res=0 \\n", None), ("QueueStatus res=3 \\nQueueStatus res=0 \\n", None),
                                      ("QueueStatus res=3 \\n", "the daemon refused the TX (res=3)"),
                                      ("", "no QueueStatus after the send (14-qs.txt)")])
def test_a_daemon_side_send_passes_only_with_a_queuestatus_res_0_after_it(tmp_path, qs, fail):
    # red-before (6f94872c): "mtqs: command not found" (no TX_RESULT check of a Meshtastic send on the daemon)
    r, evd = source_only(tmp_path, QS, QS=qs)
    assert "tail -n +4 {RT}/logs/start-meshtastic-bridge-868-r5.log " in (evd / "cmd.txt").read_text()
    if fail is None:
        assert r.returncode == 0 and "RC=0" in r.stdout and "H:r5: the daemon took the send (QueueStatus res=0)" in r.stdout, r.stderr
    else:
        assert r.returncode == 1 and "RC=" not in r.stdout and f"FAIL: {fail}" in r.stderr, r.stdout + r.stderr


def test_row_14_reads_the_bridge_log_mark_before_its_send_and_queuestatus_after(tmp_path):
    d = dry(tmp_path, "mt")
    files = re.findall(r"^  \[dry\] H > (14-(?:qsn|box-send|qs)(?:-r)?\.txt)", block(d.out, 14), re.MULTILINE)
    assert files == ["14-qsn.txt", "14-box-send.txt", "14-qs.txt", "14-qsn-r.txt", "14-box-send-r.txt", "14-qs-r.txt"]


@pytest.mark.parametrize("mode, path, on, off", [
    ("disable", "/sys/devices/platform/dry/usb1/1-0:1.0/usb1-port3/disable", "0", "1"),
    ("authorized", "/sys/bus/usb/devices/1-3/authorized", "1", "0")])
def test_the_unplug_journals_the_port_on_before_it_turns_it_off_on_the_resolved_path(tmp_path, mode, path, on, off):
    # red-before (6f94872c): no row 14 in any lane (no unplug)
    d = dry(tmp_path, "mt", DRY_USBMODE=mode)
    assert d.rc == 0, d.err[-2000:]
    lines = block(d.out, 14).splitlines()
    port = next(i for i, x in enumerate(lines) if x.startswith("  [dry] H > 14-port.txt: "))
    read = "\n".join(lines[port:next(i for i, x in enumerate(lines) if x.startswith("data: row 14: "))])
    assert "p=$(readlink -f $D/port" in read and '= "MSTICK01" ]' in read   # resolved once, by the radio's serial
    root = lines.index(f"  [dry] H > 14-root.txt: (stdin) sudo -S -p '' sh -c 'id -u; [ -e {path} ] && echo TARGET'")
    undo = lines.index(f"  [dry] undo += H: @usbw H {path} {on}")
    w_off = lines.index(f"  [dry] H > 14-off.txt: (stdin) sudo -S -p '' sh -c 'id -u; echo {off} > {path}'")
    w_on = lines.index(f"  [dry] H > 14-on.txt: (stdin) sudo -S -p '' sh -c 'id -u; echo {on} > {path}'")
    assert port < root < undo < w_off < w_on
    assert f"| unplug + replug | {mode}: gone from the daemon's STATUS and back | — | DRY-PASS" in d.out


# row 14's unplug leg on a stand-in box H: the port read (PMODE), the root check (ROOT: sudo -S's uid), the USB list before and after (the hub's dev HUB, the
# stick's NEWDEV), the daemon's STATUS gone/back through the real box commands (STATUS: the reader's answers in turn, `<rc>|<output>`,
# the last one repeats), the kernel log since the leg's mark (KERN); R0's list = the list before (the hub at PREHUB), no USB event
# since the guard clock (PREKERN)
RTSTUB = ('mkdir -p "$EVD/rt/venv/lhpc/bin" "$EVD/rt/bin"; printf "#!/bin/sh\\nexit 0\\n" > "$EVD/rt/bin/sleep"; '
          "cat > \"$EVD/rt/venv/lhpc/bin/python\" <<'PY'\n"
          '#!/bin/sh\n'
          'n=$(($(cat "$EVD/n" 2>/dev/null || echo 0) + 1)); echo $n > "$EVD/n"\n'
          'l=$(printf "%s\\n" "$STATUS" | sed -n "${n}p"); [ -n "$l" ] || l=$(printf "%s\\n" "$STATUS" | tail -n 1)\n'
          'printf "%b\\n" "${l#*|}"; exit "${l%%|*}"\n'
          'PY\n'
          'chmod +x "$EVD/rt/venv/lhpc/bin/python" "$EVD/rt/bin/sleep"; ')
UNPLUG = (RTSTUB + 'MODE=live; sleep() { :; }; undo_push() { echo "UNDO $2" >> "$EVD/order.txt"; }; '
          'printf "%s\\n" "1-1 0424:2514 dev=2 ser=" "1-3 1a86:55d4 dev=5 ser=MSTICK01" > "$OUT/R0-H-usb.txt"; '
          'printf "ROW r5 meshstick-1262 868 True serial=MSTICK01 port= hp=False\\n" > "$OUT/R0-H-radios.txt"; '
          'XIN() { local f=$2; XRC=0; case $f in 14-root.txt) printf "%s\\n" "$ROOT"; [ -n "${NOTGT:-}" ] || echo TARGET; XRC=${ROOTRC:-0};; '
          '14-off.txt|14-on.txt) echo 0; echo "WRITE $f" >> "$EVD/order.txt"; [ $f = 14-off.txt ] && XRC=${OFFRC:-0} || XRC=${ONRC:-0};; '
          'esac > "$OUT/$f"; }; '
          'X() { local f=$2; XRC=0; case $f in 14-port.txt) printf "DEV 1-3 1a86:55d4 5\\nMODE %s\\n" "$PMODE";; '
          '14-usb0.txt|G-14-pre-H-usb.txt) printf "%s\\n" "1-1 0424:2514 dev=${PREHUB:-2} ser=" "1-3 1a86:55d4 dev=5 ser=MSTICK01";; '
          '14-usb1.txt) printf "%s\\n" "1-1 0424:2514 dev=$HUB ser=" "1-3 ${VIDPID:-1a86:55d4} dev=$NEWDEV ser=${SER:-MSTICK01}";; '
          '14-t0.txt) echo 1000;; 14-t1.txt) echo 1100;; '
          '14-gone.txt|14-back.txt) EVD=$EVD PATH="$EVD/rt/bin:$PATH" bash -c "${3//\\{RT\\}/$EVD/rt}"; XRC=$?;; '
          'esac > "$OUT/$f"; }; must() { X "$@"; }; '
          'boxkern() { case $2 in G-*) printf "0\\n%s\\n" "${PREKERN:-}" > "$OUT/$2";; '
          '*) printf "0\\n%s\\n" "$KERN" > "$OUT/$2"; echo "KERN $3" >> "$EVD/order.txt";; esac; }; '
          'mt_unplug 14 H r5; echo DONE; grep "^USB[LT]_H=" "$OUT/state.env"')
UP, UNP = "0|STATUS RADIO=READY TX=0 POWER=7", "0|STATUS RADIO=UNPLUGGED TX=0 POWER=7"
GONEK = "2026-11-28T10:00:01+0000 box kernel: usb 1-3: USB disconnect, device number 5"
NEWK = "2026-11-28T10:00:07+0000 box kernel: usb 1-3: new full-speed USB device number 6 using xhci_hcd"
DIS = {"PMODE": "disable /sys/x/1-0:1.0/usb1-port3/disable", "ROOT": "0", "HUB": "2", "NEWDEV": "6", "STATUS": f"{UP}\n{UNP}\n{UP}",
       "KERN": GONEK + "\n" + NEWK}
AUTH = DIS | {"PMODE": "authorized /sys/bus/usb/devices/1-3/authorized", "NEWDEV": "5",
              "KERN": "2026-11-28T10:00:07+0000 box kernel: usb 1-3: authorized to connect"}


@pytest.mark.parametrize("env", [DIS, AUTH], ids=["disable", "authorized"])
def test_a_clean_unplug_moves_box_hs_usb_guard_baseline_to_after_the_leg(tmp_path, env):
    # red-before (6f94872c): "mt_unplug: command not found"; with no move every later usbguard / send of the lane STOPs
    r, evd = source_only(tmp_path, UNPLUG, **env)
    assert r.returncode == 0 and "DONE" in r.stdout, r.stdout + r.stderr
    assert r.stdout.splitlines()[-2:] == ["USBL_H=14-usb1.txt", "USBT_H=1100"]
    on = "0" if env is DIS else "1"
    assert (evd / "order.txt").read_text().splitlines() == [
        f"UNDO @usbw H {env['PMODE'].split()[1]} {on}", "WRITE 14-off.txt", "WRITE 14-on.txt", "KERN 1000"]


# the same leg, then box H's next guard (post-14), on one box timeline: the journal holds the stick's two lines (second
# 1098, the new-device line at OWNS), the box clock reads 1099; LATE ("<second> <line>") is logged right after the leg's
# kernel log read, and the clock reads 1100 from then on (the second boundary passed). Between the leg and the guard:
# LOSE removes the own-lines file, OWNSWAP puts a directory or a FIFO in its place, KDIR makes the guard's kernel log
# file a directory
TL = (UNPLUG.replace('''14-t0.txt) echo 1000;; 14-t1.txt) echo 1100;; ''', '''14-t0.txt) echo 1000;; 14-t1.txt) [ -e "$EVD/late" ] && echo 1100 || echo 1099;; ''')
      .replace("14-usb1.txt) printf", "14-usb1.txt|G-post-14-H-usb.txt) printf")
      .replace("boxkern() { case $2 in G-*)", "boxkern() { case $2 in G-14-pre-*)")
      .replace('''*) printf "0\\n%s\\n" "$KERN" > "$OUT/$2"; echo "KERN $3" >> "$EVD/order.txt";; esac; }; ''',
               '''*) local t l; { echo 0; while read -r t l; do [ "$t" -lt "${3:-$(usbt "$1")}" ] || printf "%s\\n" "$l"; done < "$EVD/jrn"; } > "$OUT/$2"; '''
               '''[ "$2" != 14-kern.txt ] || [ -z "${LATE:-}" ] || { echo "$LATE" >> "$EVD/jrn"; : > "$EVD/late"; };; esac; }; '''
               '''printf "%s\\n" "1098 $GONEK" "${OWNS:-1098} $NEWK" > "$EVD/jrn"; ''')
      .replace('mt_unplug 14 H r5; echo DONE; grep "^USB[LT]_H=" "$OUT/state.env"',
               '[ -z "${OWNDIR:-}" ] || mkdir "$OUT/14-own.txt"; mt_unplug 14 H r5; echo LEG-PASS; '
               '[ -z "${LOSE:-}" ] || rm -f "$OUT/14-own.txt"; case ${OWNSWAP:-} in dir) rm -f "$OUT/14-own.txt"; '
               'mkdir "$OUT/14-own.txt";; fifo) rm -f "$OUT/14-own.txt"; mkfifo "$OUT/14-own.txt";; esac; '
               '[ -z "${KDIR:-}" ] || mkdir "$OUT/G-post-14-H-kern.txt"; usbbox post-14 H; echo GUARD-CLEAN'))
OTHERK = "2026-11-28T10:00:09+0000 box kernel: usb 1-1: reset high-speed USB device number 2 using xhci_hcd"
GONE2K = "2026-11-28T10:00:09+0000 box kernel: usb 1-3: USB disconnect, device number 6"


@pytest.mark.parametrize("env, clean", [
    ({"LATE": f"1099 {OTHERK}"}, False), ({"OWNS": "1099"}, True), ({"OWNS": "1099", "LATE": f"1099 {GONE2K}"}, False),
    ({"OWNS": "1099", "LATE": f"1099 {OTHERK}"}, False), ({"OWNS": "1099", "LATE": f"1099 {NEWK}"}, False)],
    ids=["event-after-the-kernel-read", "own-lines-in-second-t1", "stick-again-in-second-t1", "other-in-second-t1",
         "own-line-again-in-second-t1"])
def test_box_hs_guard_after_the_unplug_sees_every_usb_event_but_the_legs_own_two(tmp_path, env, clean):
    # red-before (a7609700): t1 was read after the leg's kernel log: the event after that read fell before
    # the next guard's window (clean, no STOP); the leg's own new-device line in second t1 STOPped the next guard.
    # own-line-again (red-before 127d40e2): a line equal to an own one was dropped with it (clean); each own line goes once
    r, _ = source_only(tmp_path, TL, **(DIS | {"GONEK": GONEK, "NEWK": NEWK} | env))
    assert "LEG-PASS" in r.stdout, r.stdout + r.stderr
    if clean:
        assert r.returncode == 0 and "GUARD-CLEAN" in r.stdout, r.stdout + r.stderr
    else:
        assert r.returncode == 2 and stop_lines(r) == ["STOP: USB guard post-14: 1 USB event line(s) in box H's kernel log since R0"]


def test_box_hs_guard_without_the_legs_own_lines_file_stops(tmp_path):
    # red-before (55565987): grep -f on the lost file printed nothing, the count read 0: clean despite the other line
    r, _ = source_only(tmp_path, TL, **(DIS | {"GONEK": GONEK, "NEWK": NEWK, "OWNS": "1099", "LATE": f"1099 {OTHERK}", "LOSE": "1"}))
    assert "LEG-PASS" in r.stdout and "GUARD-CLEAN" not in r.stdout, r.stdout + r.stderr
    assert r.returncode == 2 and stop_lines(r) == ["STOP: USB guard post-14: box H's own USB event lines 14-own.txt are not a file"]


@pytest.mark.parametrize("swap", ["dir", "fifo"])
def test_box_hs_guard_with_something_else_in_the_own_lines_files_place_stops(tmp_path, swap):
    # red-before (127d40e2): a directory passed the readable check, grep -f failed, the count read 0: clean despite the
    # other line; a FIFO blocked grep -f
    r, _ = source_only(tmp_path, TL, **(DIS | {"GONEK": GONEK, "NEWK": NEWK, "OWNS": "1099", "LATE": f"1099 {OTHERK}", "OWNSWAP": swap}))
    assert "LEG-PASS" in r.stdout and "GUARD-CLEAN" not in r.stdout, r.stdout + r.stderr
    assert r.returncode == 2 and stop_lines(r) == ["STOP: USB guard post-14: box H's own USB event lines 14-own.txt are not a file"]


def test_box_hs_guard_whose_kernel_log_is_not_readable_stops(tmp_path):
    # red-before (127d40e2): sed failed on the kernel log file, the count read 0: clean despite the other line
    r, _ = source_only(tmp_path, TL, **(DIS | {"GONEK": GONEK, "NEWK": NEWK, "OWNS": "1099", "LATE": f"1099 {OTHERK}", "KDIR": "1"}))
    assert "LEG-PASS" in r.stdout and "GUARD-CLEAN" not in r.stdout, r.stdout + r.stderr
    assert r.returncode == 2 and stop_lines(r) == ["STOP: USB guard post-14: box H's kernel log G-post-14-H-kern.txt is not readable"]


# formdiff on stand-in form records in $SCRATCH: NEEDED / FORMED the record lines ("-" = absent: no forms, as with ROWS_ONLY;
# "DIR" = a directory: not readable)
FD = ('for x in needed:"$NEEDED" formed:"$FORMED"; do f=$SCRATCH/${x%%:*}; v=${x#*:}; case $v in -) ;; DIR) mkdir "$f";; '
      '*) printf "%b" "$v" > "$f";; esac; done; formdiff; echo "RC=$?"')


@pytest.mark.parametrize("needed, formed, out", [
    ("1 a\n1 b\n2 rt_send\n", "1 a\n0 z\n3 c\n", ["b ", "3 c,", "RC=0"]),
    ("1 a\n", "1 a\n", ["", "", "RC=0"]),
    ("1 a\n2 b\n", "-", ["a b ", "", "RC=0"]),
    ("-", "1 a\n0 z\n", ["", "1 a,", "RC=0"]), ("", "1 a\n", ["", "1 a,", "RC=0"]), ("-", "-", ["", "", "RC=0"]),
    ("DIR", "1 a\n", ["RC=1"]), ("1 a\n", "DIR", ["RC=1"])],
    ids=["missing-and-extra", "all-printed", "nothing-printed", "needed-absent", "needed-empty", "no-records", "needed-a-dir",
         "formed-a-dir"])
def test_the_dry_form_check_compares_the_records_and_fails_on_a_bad_one(tmp_path, needed, formed, out):
    # red-before (127d40e2, the two checks inline): a record grep could not read gave an empty difference, a check OK
    sd = tmp_path / "scr"
    sd.mkdir()
    r, _ = source_only(tmp_path, FD, SCRATCH=str(sd), NEEDED=needed, FORMED=formed)
    assert r.stdout.splitlines() == out, r.stdout + r.stderr


def test_a_dry_run_whose_needed_record_is_not_readable_stops_on_the_record(tmp_path):
    # red-before (127d40e2): all-forms-printed OK on the empty difference, then every-form-needed named every printed form
    hw = tmp_path / "r" / "testlab" / "hardware"
    shutil.copytree(HW, hw, ignore=shutil.ignore_patterns("*.local.env", "__pycache__"))
    (tmp_path / "r" / "lhpc").symlink_to(HW.parents[1] / "lhpc")
    s = (hw / "rf-proof.sh").read_text()
    planted = s.replace("selfcheck() {", 'selfcheck() { rm -f "$SCRATCH/needed"; mkdir "$SCRATCH/needed";')   # recorded, then lost
    assert planted.count('mkdir "$SCRATCH/needed"') == 1
    (hw / "rf-proof.sh").write_text(planted)
    (tmp_path / "d").mkdir()
    d = run_dry(tmp_path / "d", "rns", hw / "rf-proof.sh", {})
    assert d.rc == 2, d.err[-1500:]
    stops = [x for x in d.err.splitlines() if x.startswith("STOP: ")]
    assert stops == ["STOP: dry self-check all-forms-printed: the form records (needed, formed) are not readable"]


def test_an_unplug_that_cannot_write_its_own_lines_stops_with_the_guard_on_r0(tmp_path):
    # red-before (55565987): the failed write went unchecked, the leg PASSed and kept USBO on a file that is not there
    r, evd = source_only(tmp_path, TL, **(DIS | {"GONEK": GONEK, "NEWK": NEWK, "OWNDIR": "1"}))
    assert r.returncode == 2 and "LEG-PASS" not in r.stdout, r.stdout + r.stderr
    assert stop_lines(r) == ["STOP: row 14: 14-own.txt: write failed: the USB guard stays on R0"]
    st = (evd / "state.env").read_text()
    assert "USBL_H" not in st and "USBT_H" not in st and "USBO_H" not in st


@pytest.mark.parametrize("env, why", [
    (DIS | {"PREHUB": "3", "HUB": "3"}, "box H's USB device list changed since R0"),
    (DIS | {"PREKERN": "2026-11-28T09:59:58+0000 box kernel: usb 1-1: reset high-speed USB device number 2 using xhci_hcd"},
     "1 USB event line(s) in box H's kernel log since R0")], ids=["list-changed-before", "event-before"])
def test_an_unrelated_usb_change_before_the_unplug_stops_before_any_write(tmp_path, env, why):
    # red-before (f3b08b38): PASS, the moved baseline took the earlier change along (the hub's dev=3 / its reset)
    r, evd = source_only(tmp_path, UNPLUG, **env)
    assert r.returncode == 2 and "DONE" not in r.stdout, r.stdout + r.stderr
    assert stop_lines(r) == [f"STOP: USB guard 14-pre: {why}"]
    assert not (evd / "order.txt").exists()      # no undo journalled, no port write
    assert not (evd / "state.env").read_text()                                # USBL/USBT stay on R0


@pytest.mark.parametrize("env, why", [
    (DIS | {"KERN": DIS["KERN"] + "\n2026-11-28T10:00:08+0000 box kernel: usb 1-1: reset high-speed USB device number 2 using xhci_hcd"},
     "USB list: < 1-3 1a86:55d4 ser=MSTICK01|> 1-3 1a86:55d4 ser=MSTICK01; USB events: 3"),
    (DIS | {"HUB": "3"}, "USB list: < 1-1 0424:2514 ser=|< 1-3 1a86:55d4 ser=MSTICK01|> 1-1 0424:2514 ser=|> 1-3 1a86:55d4 ser=MSTICK01; USB events: 2"),
    (DIS | {"SER": "OTHER01"}, "USB list: < 1-3 1a86:55d4 ser=MSTICK01|> 1-3 1a86:55d4 ser=OTHER01; USB events: 2"),
    (DIS | {"VIDPID": "10c4:ea60"}, "USB list: < 1-3 1a86:55d4 ser=MSTICK01|> 1-3 10c4:ea60 ser=MSTICK01; USB events: 2"),
    (AUTH | {"NEWDEV": "6"}, "USB list or events after the authorized toggle")],
    ids=["extra-event", "other-device", "other-serial", "other-vidpid", "auth-changed"])
def test_an_unplug_that_changed_more_than_its_device_stops_and_keeps_the_guard_on_r0(tmp_path, env, why):
    # other-serial / other-vidpid (K1 read F3): the stick's port came back as another device; only dev= may differ
    r, _ = source_only(tmp_path, UNPLUG, **env)
    assert r.returncode == 2 and "DONE" not in r.stdout, r.stdout + r.stderr
    assert stop_lines(r) == [f"STOP: row 14: the bench changed in a way the kit did not make ({why}): the USB guard stays on R0"]


@pytest.mark.parametrize("env, fail", [
    (DIS | {"KERN": NEWK}, "no 'usb 1-3: USB disconnect' in the kernel log after the disable"),
    (DIS | {"KERN": GONEK + "\n" + NEWK.replace("number 6", "number 5"), "NEWDEV": "5"},
     "no new device number for usb 1-3 after the replug (before 5, after '5')"),
    (DIS | {"STATUS": UP}, "the daemon's STATUS still has the radio 30 s after the disable write"),
    (DIS | {"STATUS": f"{UP}\n{UNP}"}, "the daemon's STATUS has no ready radio 60 s after the replug"),
    (AUTH | {"KERN": GONEK}, "the kernel log after the authorized toggle is not one unbind/bind of usb 1-3")],
    ids=["no-disconnect", "same-devnum", "not-gone", "not-back", "auth-event"])
def test_an_unplug_the_kernel_or_the_daemon_does_not_show_is_a_fail_with_the_port_on_again(tmp_path, env, fail):
    r, evd = source_only(tmp_path, UNPLUG, **env)
    assert r.returncode == 1 and "DONE" not in r.stdout and f"FAIL: {fail}" in r.stderr, r.stdout + r.stderr
    assert "WRITE 14-on.txt" in (evd / "order.txt").read_text()      # the port is on again before any check


TB = "1|Traceback (most recent call last):\\nAssertionError: no conf socket of r5"
TB2 = "1|Traceback (most recent call last):\\nAssertionError: more than one STATUS line"   # the reader's two-status-lines exit


@pytest.mark.parametrize("status, why", [
    (f"{UP}\n{TB}\n{UP}", "the STATUS reader failed: RC=1 Traceback (most recent call last):|AssertionError: no conf socket of r5"),
    (f"{UP}\n1|STATUS RADIO=UNPLUGGED TX=0\n{UP}", "the STATUS reader failed: RC=1 STATUS RADIO=UNPLUGGED TX=0"),
    (f"{UP}\n0|ERR busy\n{UP}", "no STATUS line: RC=0 ERR busy"),
    (f"{UP}\n0|xSTATUS RADIO=READY TX=0\n{UP}", "no STATUS line: RC=0 xSTATUS RADIO=READY TX=0"),
    (f"{UP}\n0|STATUS RADIO=UNPLUGGED RADIO=READY TX=0\n{UP}", "2 RADIO= words"),
    (f"{UP}\n0|STATUS RADIO=UNPLUGGED TX=0\\nSTATUS RADIO=READY TX=0\n{UP}",
     "no STATUS line: RC=0 STATUS RADIO=UNPLUGGED TX=0|STATUS RADIO=READY TX=0"),
    (f"{UP}\n0|STATUS RADIO=FAILED TX=0\n{UP}", "FAILED"),
    (f"{UP}\n{TB2}\n{UP}", "the STATUS reader failed: RC=1 Traceback (most recent call last):|AssertionError: more than one STATUS line")],
    ids=["exception", "reader-rc", "no-status", "garbled-ready", "two-radio", "two-lines", "failed", "two-status-reply"])
def test_a_status_after_the_off_that_is_not_unplugged_stops_with_the_port_undo_journalled(tmp_path, status, why):
    # red-before (f3b08b38): every answer without RADIO=READY counted as gone (rc and form unread), the next READY as
    # back: PASS (two-radio: read as READY, a FAIL); never a STOP
    r, evd = source_only(tmp_path, UNPLUG, **(DIS | {"STATUS": status}))
    assert r.returncode == 2 and "DONE" not in r.stdout, r.stdout + r.stderr
    assert stop_lines(r) == ["STOP: row 14: the daemon's STATUS of H:r5 after the disable write is not RADIO=UNPLUGGED "
                             f"({why}; 14-gone.txt): the undo writes the port back"]
    order = (evd / "order.txt").read_text().splitlines()
    assert order == ["UNDO @usbw H /sys/x/1-0:1.0/usb1-port3/disable 0", "WRITE 14-off.txt"]   # the undo (on) is journalled
    st = (evd / "state.env").read_text()
    assert "USBL_H" not in st and "USBT_H" not in st                            # the guard baseline stays on R0


def run_reader(tmp_path, monkeypatch, run, answers):
    # the real reader program of the call <run>, its socket dirs swapped for "." (it runs in the socket's own dir: a short AF_UNIX
    # path, no host /tmp), against a fake conf socket: connection k gets the chunks answers[k]; returns the run and the
    # requests the socket got
    r, _ = source_only(tmp_path, f'printf "%s" "${run}"')
    call = re.fullmatch(r"cd \{RT\} && \./venv/lhpc/bin/python -c '([^']+)'", r.stdout)   # its folder is under {RT}
    prog = call.group(1)
    assert prog.count('("/run/loraham","state/loraham")') == 1
    sd = tmp_path / "s"
    sd.mkdir()
    srv = socket.socket(socket.AF_UNIX)
    with monkeypatch.context() as there:
        there.chdir(sd)
        srv.bind("loraconf-r9.sock")
    srv.listen(len(answers))
    got = []

    def serve():
        for chunks in answers:
            c, _ = srv.accept()
            with c:
                got.append(c.recv(64))
                for ch in chunks:
                    c.sendall(ch)

    th = threading.Thread(target=serve, daemon=True)
    th.start()
    p = subprocess.run([sys.executable, "-I", "-c", prog.replace('("/run/loraham","state/loraham")', '(".",)'), "r9"], cwd=sd,
                       capture_output=True, text=True, timeout=60, check=False)
    th.join(30)
    srv.close()
    return p, got


def outcome(p, rc):
    return p.stdout.strip() if rc == 0 else p.stderr.strip().splitlines()[-1]


@pytest.mark.parametrize("chunks, out, rc", [
    ([b"RADIO=UNPLUGGED\n", b"STATUS RADIO=UNPLUGGED TX=0\n"], "STATUS RADIO=UNPLUGGED TX=0", 0),
    ([b"TX=1\nRADIO=READY\nSTATUS RADIO=READY TX=0\n"], "STATUS RADIO=READY TX=0", 0),
    ([b"STATUS RADIO=READY TX=0\n"], "STATUS RADIO=READY TX=0", 0),
    ([b"TX=1\nRADIO=READY\n"], "AssertionError: EOF before the STATUS line", 1),
    ([b"RSSI=-90\n" * 500], "AssertionError: no STATUS line", 1),
    ([b"STATUS RADIO=UNPLUGGED TX=0\nSTATUS RADIO=READY TX=0\n"], "AssertionError: more than one STATUS line", 1),
    ([b"STATUS RADIO=UNPLUGGED TX=0\nTX=1\nRADIO=READY\nSTATUS RADIO=READY TX=0\n"], "AssertionError: more than one STATUS line", 1)],
    ids=["push-then-status", "pushes-and-status-in-one", "status-only", "eof-without-status", "4096-without-status",
         "two-status-lines", "two-status-lines-around-pushes"])
def test_the_status_reader_prints_only_the_daemons_status_line(tmp_path, monkeypatch, chunks, out, rc):
    # the daemon pushes RADIO=/TX= lines to every CONF client (a health change during the unplug): the reader skips them.
    # red-before (f975dbd6): the first line was printed (the push), rc 0 without a STATUS line; (a7609700)
    # two STATUS lines in one answer: the first printed, rc 0
    p, got = run_reader(tmp_path, monkeypatch, "RUNSTATUS", [chunks])
    assert got == [b"GET STATUS\n"]
    assert p.returncode == rc, p.stdout + p.stderr
    assert outcome(p, rc) == out


ST, SS = b"STATUS RADIO=READY TX=0\n", b"STATS tx=3 rx=5\n"


@pytest.mark.parametrize("answers, out, rc", [
    ([[b"TX=1\n", ST], [b"RADIO=READY\n" + SS]], "STATUS RADIO=READY TX=0\nSTATS tx=3 rx=5", 0),
    ([[ST + b"STATUS RADIO=UNPLUGGED TX=0\n"]], "AssertionError: more than one STATUS line", 1),
    ([[ST], [SS + b"TX=1\nSTATS tx=4 rx=5\n"]], "AssertionError: more than one STATS line", 1)],
    ids=["pushes-skipped", "two-status-lines", "two-stats-lines"])
def test_the_tx_status_reader_prints_one_status_and_one_stats_line(tmp_path, monkeypatch, answers, out, rc):
    # TXSTAT_PY (the frame rows' STATUS + STATS read, one connection each), the same one-reply rule as STATUS_PY.
    # red-before (a7609700): two lines of a kind in one answer: the first printed, rc 0. answers = the connections the
    # reader makes (a failed STATUS read opens no STATS connection)
    p, got = run_reader(tmp_path, monkeypatch, "RUNTXSTAT", answers)
    assert got == [b"GET STATUS\n", b"GET STATS\n"][:len(answers)]
    assert p.returncode == rc, p.stdout + p.stderr
    assert outcome(p, rc) == out


@pytest.mark.parametrize("status, why", [
    (f"{UP}\n{UNP}\n{TB}", "the STATUS reader failed: RC=1 Traceback (most recent call last):|AssertionError: no conf socket of r5"),
    (f"{UP}\n{UNP}\n0|STATUS RADIO=FAILED TX=0", "FAILED")], ids=["exception", "failed"])
def test_a_status_after_the_replug_that_is_not_ready_stops(tmp_path, status, why):
    # red-before (f3b08b38): the BACK loop polled past both until NOT-BACK (a FAIL), the reader's failure unnamed
    r, evd = source_only(tmp_path, UNPLUG, **(DIS | {"STATUS": status}))
    assert r.returncode == 2 and "DONE" not in r.stdout, r.stdout + r.stderr
    assert stop_lines(r) == [f"STOP: row 14: the daemon's STATUS of H:r5 after the replug is not RADIO=READY ({why}; 14-back.txt)"]
    assert "WRITE 14-on.txt" in (evd / "order.txt").read_text() and "USBL_H" not in (evd / "state.env").read_text()


def test_an_unplug_without_root_for_the_port_write_stops_before_any_write(tmp_path):
    # the box gives root through sudo -S with its password only (no sudoers line is added): a real grant is checked first
    r, evd = source_only(tmp_path, UNPLUG, **(DIS | {"ROOT": "1000"}))
    assert r.returncode == 2 and stop_lines(r) == [
        "STOP: row 14: no root on H for the port write (sudo -S) or no /sys/x/1-0:1.0/usb1-port3/disable: no unplug"]
    assert not (evd / "order.txt").exists()


@pytest.mark.parametrize("env", [{"NOTGT": "1", "ROOTRC": "1"}, {"NOTGT": "1"}], ids=["no-target", "rc0-no-target-line"])
def test_an_unplug_whose_port_target_is_missing_stops_before_any_write(tmp_path, env):
    # no-target: the root check's real answer when the sysfs path is gone (uid 0, rc 1, no TARGET line); rc0-no-target-line:
    # the TARGET line is checked on its own, not only through the transport's rc (K1 read N6, mutant d3)
    r, evd = source_only(tmp_path, UNPLUG, **(DIS | env))
    assert r.returncode == 2 and stop_lines(r) == [
        "STOP: row 14: no root on H for the port write (sudo -S) or no /sys/x/1-0:1.0/usb1-port3/disable: no unplug"]
    assert not (evd / "order.txt").exists()


@pytest.mark.parametrize("env, stop, done, never", [
    ({"OFFRC": "1"}, "STOP: row 14: the disable write (1) failed on H (rc 1)", "WRITE 14-off.txt", "14-gone.txt"),
    ({"ONRC": "1"}, "STOP: row 14: the disable write (0) failed on H (rc 1): the undo writes it again", "WRITE 14-on.txt",
     "14-back.txt")], ids=["off-fails", "on-fails"])
def test_a_failed_port_write_stops_the_unplug_with_the_port_undo_journalled(tmp_path, env, stop, done, never):
    # K1 read N7 (mutants d5, d6): without these STOPs the leg went on to judge a port write that failed (a FAIL, not this STOP)
    r, evd = source_only(tmp_path, UNPLUG, **(DIS | env))
    assert r.returncode == 2 and stop_lines(r) == [stop], r.stdout + r.stderr
    order = (evd / "order.txt").read_text().splitlines()
    assert order[0] == "UNDO @usbw H /sys/x/1-0:1.0/usb1-port3/disable 0" and order[-1] == done, order
    assert not (evd / never).exists()


# undo_to on a journal with one @usbw entry; XIN answers UID as the first line of sudo -S's output
USBW_UNDO = ('MODE=live; PW_H=pw-h; printf "u1\\tH\\t@usbw H /sys/x/usb1-port3/disable 0\\n" > "$EVD/undo.list"; : > "$EVD/undo.done"; '
             'XIN() { printf "%s|%s\\n" "$3" "$4" > "$EVD/xin.txt"; printf "%s\\n" "$UID_" > "$OUT/$2"; XRC=0; }; undo_to 0; echo "RC=$?"')


@pytest.mark.parametrize("uid, rc", [("0", "0"), ("1000", "1")])
def test_the_port_undo_runs_as_root_with_the_password_on_stdin(tmp_path, uid, rc):
    # the undo of the port write needs root as the write did (the journal kind @usbw, as @pset): a plain undo command has no stdin
    r, evd = source_only(tmp_path, USBW_UNDO, UID_=uid)
    assert f"RC={rc}" in r.stdout, r.stdout + r.stderr
    assert (evd / "xin.txt").read_text() == "pw-h|sudo -S -p '' sh -c 'id -u; echo 0 > /sys/x/usb1-port3/disable'\n"
    assert (evd / "undo.list").read_text() == ("" if uid == "0" else "u1\tH\t@usbw H /sys/x/usb1-port3/disable 0\n")


# usbguard on a stand-in box H whose sysfs list now reads as after row 14's unplug (the stick's new device number)
GUARD = ('MODE=live; BOXES=H; PW_H=x; usbsnap() { : > "$OUT/$1-byid.txt"; : > "$OUT/$1-kern.txt"; }; : > "$OUT/R0-usb-byid.txt"; '
         'printf "1-3 1a86:55d4 dev=5 ser=MSTICK01\\n" > "$OUT/R0-H-usb.txt"; printf "1-3 1a86:55d4 dev=6 ser=MSTICK01\\n" > "$OUT/14-usb1.txt"; '
         'must() { cp "$OUT/14-usb1.txt" "$OUT/$2"; XRC=0; }; XIN() { echo "$4" > "$EVD/kern-cmd.txt"; printf "0\\n" > "$OUT/$2"; XRC=0; }; '
         'keep T0_H 1000; $MOVE usbguard post-14; echo GUARD-PASSED')


@pytest.mark.parametrize("move", ["keep USBL_H 14-usb1.txt; keep USBT_H 1100;", ""], ids=["moved", "r0"])
def test_the_usb_guard_after_row_14_reads_the_moved_baseline(tmp_path, move):
    # red-before (6f94872c): the guard compared R0-H-usb.txt and read the kernel log since T0 only: a STOP after row 14
    r, evd = source_only(tmp_path, GUARD.replace("$MOVE", move))
    if move:
        assert r.returncode == 0 and "GUARD-PASSED" in r.stdout, r.stdout + r.stderr
        assert (evd / "kern-cmd.txt").read_text() == "sudo -S -p '' sh -c 'id -u; journalctl -k --since @1100 --no-pager -o short-iso'\n"
    else:
        assert r.returncode == 2 and stop_lines(r) == ["STOP: USB guard post-14: box H's USB device list changed since R0"]


# tx() on box H after row 14's unplug moved its USB baseline (the list now reads as 14-usb1.txt, the stick's new device number)
TXMOVED = TXH.replace('printf "usb-a\\n" > "$EVD/R0-H-usb.txt"; ',
                      'printf "usb-a\\n" > "$EVD/R0-H-usb.txt"; printf "usb-b\\n" > "$EVD/14-usb1.txt"; $MOVE ')


@pytest.mark.parametrize("move", ["keep USBL_H 14-usb1.txt;", ""], ids=["moved", "r0"])
def test_a_send_after_row_14_compares_box_hs_usb_list_with_the_moved_baseline(tmp_path, move):
    # K1 read F2: tx()'s box list check back to R0-H-usb.txt STOPs row 14's send after the replug
    assert TXMOVED != TXH
    r, evd = source_only(tmp_path, TXMOVED.replace("$MOVE", move), USB="usb-b")
    if move:
        assert r.returncode == 0 and (evd / "ran").exists(), r.stdout + r.stderr
    else:
        assert r.returncode == 2 and stop_lines(r) == ["STOP: tx K: box H's USB device list changed since R0"]
        assert not (evd / "ran").exists()
