"""Row 13 and the Reticulum box sends of the kit (testlab/hardware/rf-proof.sh, plan KIT-RT-FORMS v8): the row's four
endpoints, the member's and the Zero's channel journalled and restored through the product, and the ONE bounded send
(`rt_send`, RTSEND_PY): MeshChat's own send, opportunistic, cancelled at t0 + 8 s (t0 = before the POST), LATE past
t0 + 9.5 s, an interval timer ending the python at t0 + 9.5 s; any end but SENT and NO-PATH stops that box's node first.
The send runs against a stub MeshChat (HTTP) and a stub rnpath; the channel forms against this head's product on a
temporary runtime. No box, no radio."""
import http.server
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import tomllib
from pathlib import Path

import pytest

HW = Path(__file__).resolve().parents[2] / "hardware"
REPO = HW.parents[1]
sys.path.insert(0, str(REPO / "tests"))
import radios_fixture  # noqa: E402
import rnsfake  # noqa: E402

DEST = "00112233445566778899aabbccddeeff"
NONCE = "rfp 0a1b2c3d"


def _env(tmp_path, **extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("RADIO_", "PEER_", "BOX_", "DRY_", "LANE", "ROWS_ONLY"))}
    env.update(TMPDIR=str(tmp_path), **extra)
    return env


def _sourced(tmp_path, script, **extra):
    evd = tmp_path / "evd"
    evd.mkdir(exist_ok=True)
    prelude = f'RFPROOF_SOURCE_ONLY=1 . "{HW}/rf-proof.sh"; EVD="{evd}"; OUT=$EVD; MODE=live; : > "$EVD/state.env"\n'
    return subprocess.run(["bash", "-c", prelude + script], env=_env(tmp_path, **extra), stdin=subprocess.DEVNULL, cwd=evd,
                          capture_output=True, text=True, timeout=120, check=False)


def _runtime(tmp_path, spi=()):
    root = tmp_path / "rt"
    radios_fixture.write(root, radios_fixture.BOX_H)
    radios_fixture.reticulum_backend(root, list(spi))
    (root / "config" / "stacks").mkdir(parents=True, exist_ok=True)
    return root


def _box_run(tmp_path, root, cmd):
    """A rendered box form run on the runtime `root` ({LH} this lhpc, {RT} the runtime)."""
    if not (root / "venv" / "lhpc" / "bin").exists():
        from test_rf_proof_rtpower import box_venv
        box_venv(root)
    cmd = cmd.replace("{LH}", f"{root}/venv/lhpc/bin/lhpc").replace("{RT}", str(root))
    return subprocess.run(["bash", "-c", cmd], env=_env(tmp_path, LHPC_RUNTIME_ROOT=str(root),
                                                        PYTHONPATH=f"{REPO}:{REPO}/testlab"),
                          stdin=subprocess.DEVNULL, cwd=tmp_path, capture_output=True, text=True, timeout=120, check=False)


def _form(tmp_path, name, **kv):
    r = _sourced(tmp_path, f"form {name} " + " ".join(f"{k}='{v}'" for k, v in kv.items()))
    assert r.returncode == 0 and r.stdout, r.stderr
    return r.stdout


# ---- row 13's four endpoints (G1 row 238 B2) ---------------------------------------------------------------------------

def test_row_13_has_four_endpoints_the_member_and_the_zero_each_their_own(tmp_path):
    # red-before (80068d70): rmember gave "H:HMS,zero=Z:Z868" once the flags held two values, no rzero
    r = _sourced(tmp_path, 'reps 13 | paste -sd " "; rmember 13; rzero 13')
    assert r.returncode == 0 and r.stdout.splitlines() == ["H:H868 peer:rnode H:HMS Z:Z868", "H:HMS", "Z:Z868"], r.stderr


def test_the_dry_r0_resolves_row_13s_four_endpoints_before_its_budget(tmp_path):
    from test_rf_proof_guards import dry
    r = dry(tmp_path, LANE="rns")
    assert r.returncode == 0, r.stderr[-1500:]
    r0 = r.stdout.split("== ROW R0", 1)[1].split("== ROW R1", 1)[0].splitlines()
    res = [ln for ln in r0 if ln.startswith("data: R0: row 13: ")]
    bud = [i for i, ln in enumerate(r0) if ln.startswith("BUDGET | ")]
    assert [ln.split(" (")[0] for ln in res] == ["data: R0: row 13: H868 = H:r2", "data: R0: row 13: HMS = H:r5",
                                                 "data: R0: row 13: Z868 = Z:r2"]
    assert bud and max(r0.index(ln) for ln in res) < min(bud) and len(bud) == 4


def test_row_13s_member_leg_runs_in_its_order_with_its_undos(tmp_path):
    # dry LANE=rns: the member's channel journalled before its save and the join; the Zero's journalled, set, its node's undo
    # newest (so stopped first), its MeshChat started; H's announce call; one send each way, each with its FRAME
    # red-before (80068d70): no channel save, no Zero step: the member leg an RNode exchange
    from test_rf_proof_guards import dry
    r = dry(tmp_path, LANE="rns")
    assert r.returncode == 0, r.stderr[-1500:]
    lines = r.stdout.splitlines()
    want = ["[dry] H > 13-member-freq0.txt: ", "[dry] undo += H: ", "[dry] H > 13-member-freq.txt: ", "[dry] H > 13-join.txt: ",
            "[dry] Z > 13-zero-freq0.txt: ", "[dry] undo += Z: ", "[dry] Z > 13-zero-freq.txt: ", "[dry] undo += Z: ",
            "[dry] undo += Z: ", "[dry] Z > 13-zero-start.txt: ", "[dry] H > 13-member-announce.txt: ",
            "[dry] H > 13-member-send.txt: ", "[dry] Z > 13-zero-send.txt: "]
    at, i = [], 0
    for n, ln in enumerate(lines):
        if i < len(want) and ln.strip().startswith(want[i]) and (i not in (1, 5) or "FREQ=" in ln or "frequency" in ln):
            at.append(n)
            i += 1
    assert i == len(want), (want[i] if i < len(want) else "", [lines[n].strip()[:60] for n in at])
    got = [lines[n].strip() for n in at]
    assert got[1].endswith("--daemon-param FREQ=")                     # the member's own FREQ (none): the undo clears
    assert got[2].endswith("--daemon-param FREQ=868.300")
    assert got[5].endswith('config reticulum@r2 frequency ""') and got[6].endswith('frequency "868300000"')
    assert "meshchat@r2" in got[7] and "reticulum@r2" in got[8]         # pushed last = undone first: the Zero's node
    for tag in ("13-member-send", "13-zero-send"):
        tx = next(ln for ln in lines if ln.startswith("TX | ") and f"X {tag}.txt" in ln)
        assert f"FRAME | {tx.split(' | ')[1].split(':')[0]}:* | {tx.split(' | ')[3]}" in lines, tag


# ---- the channel journal: the member's own dp_FREQ, the Zero's own file_frequency ------------------------------------------

@pytest.mark.parametrize("own", [None, "868.100"])
def test_the_members_own_freq_is_restored_exactly(tmp_path, own):
    root = _runtime(tmp_path)
    toml = root / "config" / "stacks" / "reticulum@r4.toml"
    if own:
        toml.write_text(f'dp_FREQ = "{own}"\n')
    o = _box_run(tmp_path, root, _form(tmp_path, "rt_own", rid="r4", k="dp_FREQ")).stdout
    assert o == f"OWN {own or ''}\n"
    assert _box_run(tmp_path, root, _form(tmp_path, "rt_dfreq", rid="r4", f="868.300")).returncode == 0
    assert 'dp_FREQ = "868.300"' in toml.read_text()
    undo = _form(tmp_path, "rt_dfreq", rid="r4", f=o.split(" ", 1)[1].strip())          # the undo the row pushes
    assert _box_run(tmp_path, root, undo).returncode == 0
    # a25 B1: the OWN value comes back (absent -> cleared), never a rendered one
    assert ("dp_FREQ" in toml.read_text()) is bool(own) and (not own or f'dp_FREQ = "{own}"' in toml.read_text())


def _rendered_frequency(root):
    """The `frequency` of `[[LoRa r2]]` as the node's file renders it on the runtime `root` (what the radio gets)."""
    from lhpc.core import instances
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=root))
    inst = instances.copy_of(svc, "reticulum", "r2")[0]
    svc.write_config_files("rns", inst.band, inst=inst)
    lines = [ln.strip() for ln in (root / "state" / "reticulum" / "config").read_text().splitlines()]
    return next(ln for ln in lines[lines.index("[[LoRa r2]]"):] if ln.startswith("frequency"))


def test_the_zeros_channel_is_set_and_its_rendered_frequency_restored(tmp_path):
    root = _runtime(tmp_path, spi=["r2"])
    toml = root / "config" / "stacks" / "reticulum@r2.toml"
    before, own = _rendered_frequency(root), tomllib.loads(toml.read_text())
    o = _box_run(tmp_path, root, _form(tmp_path, "rt_own", rid="r2", k="file_frequency")).stdout
    assert o == "OWN \n"
    assert _box_run(tmp_path, root, _form(tmp_path, "rt_zfreq", rid="r2", hz="868300000")).returncode == 0
    assert _rendered_frequency(root) == "frequency = 868300000"
    # the undo the row pushes: the own value, here none -> a blank (unquoted it was a show and the Zero stayed on 868.3)
    assert _box_run(tmp_path, root, _form(tmp_path, "rt_zfreq", rid="r2", hz="")).returncode == 0
    # the rendered value is back, and the Zero's own settings are what they were: no frequency of its own, its backend kept
    assert before == "frequency = 868500000" and _rendered_frequency(root) == before
    assert tomllib.loads(toml.read_text()) == own


# ---- the bounded send ---------------------------------------------------------------------------------------------------

class _MeshChat(http.server.BaseHTTPRequestHandler):
    send_delay, cancel_delay, body_delay, seen = 0.0, 0.0, 0.0, []

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
        type(self).seen.append((round(time.monotonic(), 2), self.path, body))  # wallclock: when the form's requests came
        time.sleep(self.send_delay if self.path.endswith("/send") else self.cancel_delay)  # wallclock: a slow MeshChat
        out = {"lxmf_message": {"hash": "ab" * 16, "state": "cancelled"}}
        data = json.dumps(out).encode()
        try:
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if self.path.endswith("/send"):
                time.sleep(self.body_delay)  # wallclock: the send's headers in time, its body late
            self.wfile.write(data)
        except OSError:
            pass

    def log_message(self, *a):
        pass


@pytest.fixture
def meshchat():
    _MeshChat.seen = []
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MeshChat)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()


def _node(root):
    """The node's interpreter dir and config dir on the runtime `root`, as the product names them."""
    from lhpc.core import reticulum_members
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=root))
    return svc._lifecycle().source_dir(reticulum_members._comp(svc)) / ".venv" / "bin", reticulum_members._config_dir(svc)


def _send(tmp_path, srv, path=True, send_delay=0.0, cancel_delay=0.0, patch=(), body_delay=0.0, kind="up", family="tcp",
          rpckey=False, python=True, rpc_patch=(), patch_re=(), reply=None):
    """RTSEND_PY as the kit holds it (its port the stub's; `patch` / `rpc_patch`: (old, new) edits of RTSEND_PY /
    RNSRPC_PY), the node's shared instance an rnsfake.Rpc of `kind` (badreply: answering `reply`) on its config dir, the node's interpreter the fake python
    (and the base's rnpath stub of the same scenario): the python's (returncode, stdout, (whole, after_post)) and what
    MeshChat got. `whole` runs from the form's start (its interpreter start-up included) to its exit; `after_post` from
    the send POST's arrival at MeshChat to the exit (None when nothing was posted): the part on the form's own clock."""
    root = _runtime(tmp_path)
    bindir, cfg = _node(root)
    paths = [DEST if path else "ff" * 16]
    code = _sourced(tmp_path, 'printf "%s" "$RTSEND_PY"').stdout.replace("127.0.0.1:8790", f"127.0.0.1:{srv.server_port}")
    rpc = _sourced(tmp_path, 'printf "%s" "$RNSRPC_PY"').stdout
    for old, new in patch:
        assert code.count(old) == 1, old
        code = code.replace(old, new)
    for rx, new in patch_re:
        code, k = re.subn(rx, new, code)
        assert k == 1, rx
    for old, new in rpc_patch:                    # (the base holds no RNSRPC_PY: its read runs unpatched)
        assert not rpc or rpc.count(old) == 1, old
        rpc = rpc.replace(old, new)
    _MeshChat.send_delay, _MeshChat.cancel_delay, _MeshChat.body_delay = send_delay, cancel_delay, body_delay
    with rnsfake.Rpc(kind, cfg, family=family, rpckey=rpckey, paths=paths, reply=reply):
        if python:
            rnsfake.fake_python(tmp_path, bindir)
            rnsfake.cli(tmp_path, bindir, "rnpath", kind, paths)
        t = time.monotonic()  # wallclock: the form's start (start-up before its t0 included)
        r = subprocess.run([sys.executable, "-c", code, DEST, NONCE, rpc], env=_env(tmp_path, LHPC_RUNTIME_ROOT=str(root),
                           PYTHONPATH=f"{REPO}:{REPO}/testlab"), stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           timeout=60, check=False)
        end = time.monotonic()  # wallclock: the form's exit
    seen = _MeshChat.seen
    return r.returncode, r.stdout, (end - t, end - seen[0][0] if seen else None), seen


@pytest.mark.slow
@pytest.mark.wallclock("the form's own clock (cancel at t0 + 8 s) is what is under test")
def test_the_send_is_opportunistic_and_cancelled_at_t0_plus_8(tmp_path, meshchat):
    rc, out, _secs, seen = _send(tmp_path, meshchat)
    assert rc == 0 and out.startswith(f"SENT {'ab' * 16}\nCANCEL ") and out.rstrip().endswith(" cancelled"), out
    (t_send, p1, body), (t_cancel, p2, _) = seen
    assert p1 == "/api/v1/lxmf-messages/send" and p2 == f"/api/v1/lxmf-messages/{'ab' * 16}/cancel"
    assert body == {"delivery_method": "opportunistic", "lxmf_message": {"destination_hash": DEST, "content": NONCE}}
    assert 7.8 <= t_cancel - t_send <= 8.6


@pytest.mark.slow
@pytest.mark.wallclock("a send answered after 6 s runs into the form's 5 s POST bound")
@pytest.mark.parametrize("delay", [6.0, 30.0])                       # late, and never within the run
def test_a_late_or_unanswered_send_is_late_and_never_cancelled(tmp_path, meshchat, delay):
    # red-before (G1 row 237 B2): the 8 s ran from the POST's return, an unbounded POST held the clock
    rc, out, (_whole, after_post), seen = _send(tmp_path, meshchat, send_delay=delay)
    assert rc == 5 and out.startswith("LATE: no send answer within 5 s") and [p for _, p, _ in seen] == [
        "/api/v1/lxmf-messages/send"] and after_post < 7


@pytest.mark.slow
@pytest.mark.wallclock("a send whose headers come at 3 s and its body at 6 s: each read within the 5 s socket timeout")
def test_a_send_answered_after_5_s_in_parts_is_late_and_never_cancelled(tmp_path, meshchat):
    # red-before (d7f86ac8, G2 row 240 B2): no clock read after the send: SENT, CANCEL 8.0 cancelled, exit 0
    rc, out, (_whole, after_post), seen = _send(tmp_path, meshchat, send_delay=3.0, body_delay=3.0)
    assert rc == 5 and out.startswith("LATE: the send answered after 6.") and "SENT" not in out, (rc, out)
    assert [p for _, p, _ in seen] == ["/api/v1/lxmf-messages/send"] and after_post < 7.5


@pytest.mark.slow
@pytest.mark.wallclock("only the interval timer can end a hung cancel here: SIGALRM at t0 + 9.5 s")
def test_a_hung_cancel_is_ended_by_the_interval_timer_at_t0_plus_9_5(tmp_path, meshchat):
    # the cancel's own 1.5 s timeout widened to 30 s, so the HTTP timeout cannot end it first (G1 row 238 B1: a
    # signal.alarm(9.5) raised TypeError)
    rc, out, (whole, after_post), _seen = _send(tmp_path, meshchat, cancel_delay=30.0,
                                                patch=[('/cancel", {}, 1.5)', '/cancel", {}, 30)')])
    assert rc == -signal.SIGALRM and out.startswith("SENT ") and "CANCEL" not in out, (rc, out)
    assert whole >= 9.3 and after_post <= 11.5  # start-up only lengthens `whole`; `after_post` starts after t0


@pytest.mark.slow
@pytest.mark.wallclock("a cancel answered at t0 + 10 s meets the t0 + 9.5 s LATE comparison")
def test_a_cancel_ending_after_t0_plus_9_5_is_late(tmp_path, meshchat):
    # the timer off and the cancel's timeout 3 s: the LATE comparison itself decides
    rc, out, _secs, _seen = _send(tmp_path, meshchat, cancel_delay=2.0,
                                patch=[("signal.setitimer(signal.ITIMER_REAL, 9.5)", "None"),
                                       ('/cancel", {}, 1.5)', '/cancel", {}, 3)')])
    assert rc == 5 and "\nCANCEL 10." in out, out


def test_no_path_sends_nothing(tmp_path, meshchat):
    rc, out, _secs, seen = _send(tmp_path, meshchat, path=False)
    assert rc == 4 and out.startswith("NO-PATH") and seen == []


# ---- the path read: one authenticated request to the node's shared instance, never an instance of its own ---------------
# (red-before on 0abf45ea: `rnpath -t` read a failed read, or one of an instance it started itself
# with the node's radios, as NO-PATH)

def _rnsrpc(tmp_path):
    return _sourced(tmp_path, 'printf "%s" "$RNSRPC_PY"').stdout


REFUSED = "ConnectionRefusedError: [Errno 111] Connection refused"
BADPATH = "bad answer: path_table is no list of entries each with a 16-byte hash"


@pytest.mark.parametrize("kind, err", [("none", REFUSED), ("bound", REFUSED), ("acceptclose", "EOFError"),
                                       ("wrongkey", "multiprocessing.context.AuthenticationError: digest sent was rejected"),
                                       ("badreply", BADPATH)])
def test_a_path_read_that_fails_is_path_check_failed_and_starts_no_instance(tmp_path, meshchat, kind, err):
    # red-before (0abf45ea): NO-PATH (4); in none and bound after an instance of its own (the
    # OWN mark: 1.6.1's standalone fallback brings up the config's interfaces), in wrongkey after its "RPC failed" line
    rc, out, _secs, seen = _send(tmp_path, meshchat, kind=kind)
    assert (rc, out.strip()) == (7, "PATH-CHECK-FAILED: the path read ended 1: " + err), out
    assert seen == [] and rnsfake.marks(tmp_path) == []


@pytest.mark.parametrize("reply", [{}, "", [5], [{"hash": b"bad"}], [{"hash": "00" * 16}],
                                   [{"hash": bytes.fromhex(DEST)}, {"hash": b"bad"}], [{"hash": list(bytes.fromhex(DEST))}]])
def test_a_path_answer_not_of_the_pins_shape_is_path_check_failed(tmp_path, meshchat, reply):
    # red-before (the reader without its shape check): {} and "" were an empty table (NO-PATH, 4); a table with the PC's
    # destination and a bad entry, or the destination's hash as a list of ints, SENT
    rc, out, _secs, seen = _send(tmp_path, meshchat, kind="badreply", reply=reply)
    assert (rc, out.strip(), seen) == (7, "PATH-CHECK-FAILED: the path read ended 1: " + BADPATH, []), out


def test_an_empty_path_table_is_no_path(tmp_path, meshchat):
    # the control (a pin: green with and without the shape check): a table that is a list, without the PC, is NO-PATH
    rc, out, _secs, seen = _send(tmp_path, meshchat, kind="badreply", reply=[])
    assert (rc, out.strip(), seen) == (4, "NO-PATH: the node has no path to the PC (its path table): nothing sent", []), out


@pytest.mark.parametrize("kind, kw", [("up", {}), ("none", {}), ("bound", {}), ("acceptclose", {}), ("wrongkey", {}),
                                      ("badreply", {}), ("up", {"rpckey": True}), ("up", {"family": "unix"}),
                                      ("badport", {})])
def test_the_path_read_is_one_rpc_read_by_the_nodes_python_in_every_scenario(tmp_path, meshchat, kind, kw):
    # red-before (0abf45ea): no python call (it ran rnpath)
    _send(tmp_path, meshchat, path=False, kind=kind, **kw)
    bindir, cfg = _node(tmp_path / "rt")
    calls = rnsfake.argvs(tmp_path)
    assert calls == [[str(bindir / "python"), "-I", "-c", _rnsrpc(tmp_path), str(cfg), "path_table"]], calls
    assert rnsfake.marks(tmp_path) == []                   # no RNS.Reticulum, no instance of its own


def test_the_failed_reads_line_is_shown_with_every_hex_run_masked(tmp_path, meshchat):
    # red-before (0abf45ea): NO-PATH (4)
    rc, out, _secs, seen = _send(tmp_path, meshchat, kind="badport")
    assert out.strip() == ("PATH-CHECK-FAILED: the path read ended 1: ValueError: invalid literal for int() with base 10: "
                           "'0x<hex>'") and rc == 7 and seen == []
    # anchor: the read alone shows the hex run the send's line masks
    with rnsfake.Rpc("badport", tmp_path / "anchor"):
        rnsfake.fake_python(tmp_path / "a", tmp_path / "a" / "bin")
        r = subprocess.run([str(tmp_path / "a" / "bin" / "python"), "-I", "-c", _rnsrpc(tmp_path), str(tmp_path / "anchor"),
                            "path_table"], capture_output=True, text=True, timeout=30, check=False)
    assert r.returncode == 1 and "0xdeadbeef1234" in r.stderr.strip().splitlines()[-1], r.stderr


def test_a_node_venv_without_python_is_path_check_failed(tmp_path, meshchat):
    # red-before (0abf45ea): no rnpath either: a traceback, exit 1
    rc, out, _secs, seen = _send(tmp_path, meshchat, python=False)
    assert (rc, out.strip(), seen) == (7, "PATH-CHECK-FAILED: the path read FileNotFoundError", [])


@pytest.mark.slow
@pytest.mark.wallclock("the read's own timeout (patched to 1 s) against an instance answering after 3 s")
def test_a_path_read_over_its_timeout_is_path_check_failed(tmp_path, meshchat):
    # red-before (0abf45ea): its rnpath stub sleeping 3 s: TimeoutExpired uncaught, a traceback, exit 1
    rc, out, _secs, seen = _send(tmp_path, meshchat, kind="delay", patch_re=[(r"timeout=(20|30)\)", "timeout=1)")])
    assert (rc, out.strip(), seen) == (7, "PATH-CHECK-FAILED: the path read TimeoutExpired", [])


@pytest.mark.slow
@pytest.mark.wallclock("the reader's own alarm (patched to 1 s) ends a read its instance authenticates and never answers")
def test_a_path_read_never_answered_ends_by_the_readers_own_alarm(tmp_path, meshchat):
    # red-before (0abf45ea): its rnpath stub blocking 30 s ran into the 30 s read timeout: exit 1
    rc, out, _secs, seen = _send(tmp_path, meshchat, kind="hung", rpc_patch=[("signal.alarm(15)", "signal.alarm(1)")])
    assert (rc, out.strip(), seen) == (7, "PATH-CHECK-FAILED: the path read ended -14:", [])


@pytest.mark.slow
@pytest.mark.parametrize("kw", [{"rpckey": True}, {"family": "unix"}])
def test_a_config_rpc_key_and_a_local_socket_instance_are_read(tmp_path, meshchat, kw):
    # the config's rpc_key is the key; an instance without shared_instance_type = tcp answers on \0rns/<name>/rpc
    rc, out, _secs, seen = _send(tmp_path, meshchat, **kw)
    assert rc == 0 and out.splitlines()[0] == f"SENT {'ab' * 16}" and len(seen) == 2, out


def test_the_path_reads_budget_fits_the_forms_outer_bound(tmp_path):
    # a pin (green before and after): the read's bound and the send's interval timer within the form's outer limit
    code = _sourced(tmp_path, 'printf "%s" "$RTSEND_PY"').stdout
    read = int(re.findall(r"timeout=(\d+)\)", code)[0])
    alarm = float(re.search(r"setitimer\(signal.ITIMER_REAL, ([\d.]+)\)", code).group(1))
    outer = int(re.search(r"timeout -k \d+ (\d+) ", _form(tmp_path, "rt_send", dest=DEST, n=NONCE)).group(1))
    assert read + alarm < outer - 15, (read, alarm, outer)


def test_the_rt_send_form_runs_its_path_read_with_the_forms_own_reader(tmp_path):
    # the form as the box runs it (every other send test hands RTSEND_PY its argv): its 3rd argument is the reader
    # (without it the send ends IndexError, exit 1); the instance "none" ends it 7 before any POST
    root = _runtime(tmp_path)
    bindir, cfg = _node(root)
    with rnsfake.Rpc("none", cfg):
        rnsfake.fake_python(tmp_path, bindir)
        r = _box_run(tmp_path, root, _form(tmp_path, "rt_send", dest=DEST, n=NONCE))
    assert (r.returncode, r.stdout.strip()) == (7, "PATH-CHECK-FAILED: the path read ended 1: " + REFUSED), r.stdout + r.stderr
    assert rnsfake.argvs(tmp_path) == [[str(bindir / "python"), "-I", "-c", _rnsrpc(tmp_path), str(cfg), "path_table"]]


def test_a_failed_path_read_stops_the_run_with_nothing_sent_and_no_node_stop(tmp_path):
    # red-before (0abf45ea): rc 7 was "the box's send ended 7", the node stopped first
    r = _sourced(tmp_path, STUBS + f'RC=7; rtsend 13-zero-send Z r2 {DEST} "{NONCE}" R13-Z-r2', RC="7")
    assert r.returncode == 2 and r.stdout.splitlines() == ["X Z 13-zero-send.txt"], r.stdout
    assert "13-zero-send.txt: the node's path read failed (PATH-CHECK-FAILED): nothing sent, no verdict" in r.stderr


def _rnsif(tmp_path, kind, ifaces=(), rpc_patch=(), reply=None, check="up"):
    """Row 13's node interface read (RNSIF) through must() on box Z, run here on a runtime whose node venv is the fake
    python (and the base's rnstatus stub of the same scenario), its shared instance an rnsfake.Rpc on state/reticulum; `check`:
    ifis()'s up or gone of r2, printed IS-<CHECK> when it holds."""
    root = tmp_path / "rt"
    bindir = root / "src" / "reticulum" / ".venv" / "bin"
    rnsfake.fake_python(tmp_path, bindir)
    rnsfake.cli(tmp_path, bindir, "rnstatus", kind, ifaces=ifaces)
    rnsif = _sourced(tmp_path, 'printf "%s" "$RNSIF"').stdout
    for old, new in rpc_patch:
        assert rnsif.count(old) == 1 or "rnstatus" in rnsif, old         # (the base reads with rnstatus: unpatched)
        rnsif = rnsif.replace(old, new)
    with rnsfake.Rpc(kind, root / "state" / "reticulum", ifaces=ifaces, reply=reply):
        r = _sourced(tmp_path, f'boxvar() {{ echo "{root}"; }}; sshrun() {{ bash -c "$3"; }}; RNSIF=$RNSIF_T; '
                               f'must Z 13-a-if.txt "$RNSIF"; if ifis 13-a-if.txt r2 {check}; then echo IS-{check.upper()}; '
                               f'else echo NOT-{check.upper()}; fi',
                     RNSIF_T=rnsif)
    return r, rnsfake.marks(tmp_path)


def test_the_nodes_interface_read_is_its_shared_instances_answer(tmp_path):
    # the IF lines as before, ifis() reads them
    r, marks = _rnsif(tmp_path, "up", [("LoRaSPIInterface[LoRa r2]", True), ("LoRaSPIInterface[LoRa r5]", False)])
    assert r.returncode == 0 and r.stdout.splitlines() == ["IS-UP"], r.stdout + r.stderr
    assert (tmp_path / "evd" / "13-a-if.txt").read_text().splitlines()[-2:] == [
        "IF up LoRaSPIInterface[LoRa r2]", "IF down LoRaSPIInterface[LoRa r5]"] and marks == []
    # one read by the node's python, isolated (-I), of the node's config
    assert rnsfake.argvs(tmp_path) == [["src/reticulum/.venv/bin/python", "-I", "-c", _rnsrpc(tmp_path), "state/reticulum",
                                        "interface_stats"]]


def test_a_node_interface_read_that_fails_stops_and_starts_no_instance(tmp_path):
    # red-before (0abf45ea): rnstatus in "bound" read an instance of its own: its LoRa r2 Up (the OWN mark), IS-UP
    r, marks = _rnsif(tmp_path, "bound", [("LoRaSPIInterface[LoRa r2]", True)])
    assert r.returncode == 2 and "13-a-if.txt: exit status 1 " in r.stderr and "IS-UP" not in r.stdout, r.stdout + r.stderr
    assert marks == []


@pytest.mark.parametrize("check", ["up", "gone"])
@pytest.mark.parametrize("reply", [{"interfaces": {}}, {"interfaces": [{"name": "LoRaSPIInterface[LoRa r2]", "status": "yes"}]},
                                   {"interfaces": [{"status": True}]}, {"interfaces": [5]}, {}, [],
                                   {"interfaces": [{"name": b"LoRaSPIInterface[LoRa r2]", "status": True}]},
                                   {"interfaces": [{"name": 5, "status": True}]}])
def test_a_node_interface_answer_not_of_the_pins_shape_stops(tmp_path, reply, check):
    # red-before (the reader without its shape check): {"interfaces": {}} was no interface: r2 "gone" held (the leave leg's
    # check passed); a non-bool status was a "down", an unnamed entry an "up" of no name, a bytes name an "up" of r2, an int
    # name an "up" of another: each read ended 0, no STOP
    r, _marks = _rnsif(tmp_path, "badreply", reply=reply, check=check)
    assert r.returncode == 2 and "13-a-if.txt: exit status 1 " in r.stderr and "IS-" not in r.stdout, r.stdout + r.stderr


@pytest.mark.slow
@pytest.mark.wallclock("the reader's own alarm (patched to 1 s) ends a read its instance authenticates and never answers")
def test_a_node_interface_read_never_answered_ends_by_the_readers_own_alarm(tmp_path):
    # red-before (0abf45ea): rnstatus has no RPC deadline either (its stub blocks 30 s), then STOP on exit status 1
    r, marks = _rnsif(tmp_path, "hung", rpc_patch=[("signal.alarm(15)", "signal.alarm(1)")])
    assert r.returncode == 2 and "13-a-if.txt: exit status 142 " in r.stderr and marks == [], r.stderr


# ---- any end but SENT and NO-PATH stops the box's node first -------------------------------------------------------------

STUBS = ('tx() { [ "$4" = -- ] && { shift 4; "$@"; }; return 0; }; '
         'X() { echo "X $1 $2"; case "$2" in *-node-stop.txt) echo "  $3"; XRC=0;; *) XRC=$RC;; esac; }; ')


@pytest.mark.parametrize("rc", [5, 6, 124, 142, 255])
def test_every_other_end_of_the_send_stops_its_node_first(tmp_path, rc):
    # red-before (80068d70): no node stop; (v7) only LATE stopped it, an ssh exit 255 ran on
    r = _sourced(tmp_path, STUBS + f'RC={rc}; rtsend 13-zero-send Z r2 {DEST} "{NONCE}" R13-Z-r2', RC=str(rc))
    lines = r.stdout.splitlines()
    assert r.returncode == 2 and lines[0] == "X Z 13-zero-send.txt" and lines[1] == "X Z 13-zero-send-node-stop.txt"
    assert "stack stop reticulum@r2" in lines[2] and "the box's send ended" in r.stderr


@pytest.mark.parametrize("rc, want", [(0, 0), (4, 1)])
def test_sent_and_no_path_leave_the_node_running(tmp_path, rc, want):
    r = _sourced(tmp_path, STUBS + f'RC={rc}; rtsend 13-member-send H r2 {DEST} "{NONCE}" R13-H-r2 R13-H-r5; echo "rc=$?"')
    assert r.stdout.splitlines() == ["X H 13-member-send.txt", f"rc={want}"], r.stdout


# ---- each direction's own outcome: a NO-PATH direction is NOT RUN, never a PASS ------------------------------------------

def _leg(r, row, direction):
    return [ln for ln in r.stdout.splitlines() if ln.startswith(f"REPORT | {row} | ") and f" | {direction} | " in ln]


@pytest.mark.parametrize("nopath, want", [
    ("", None),
    ("13-member-send", "FAIL: row 13 member: heard, no path: H -> Zero: H's node had no path to the Zero, nothing sent; Zero -> H "
                       "delivered and stored"),
    ("13-zero-send", "FAIL: row 13 member: heard, no path: Zero -> H: the Zero's node had no path to H, nothing sent; H -> Zero "
                     "delivered and stored"),
    ("13-member-send 13-zero-send", "FAIL: row 13 member: heard, no path: H -> Zero: H's node had no path to the Zero, nothing "
                                    "sent; Zero -> H: the Zero's node had no path to H, nothing sent")])
def test_row_13s_member_leg_passes_only_with_both_directions_delivered(tmp_path, nopath, want):
    # red-before (d7f86ac8, G2 row 240 B1): a NO-PATH direction still gave the leg's PASS, "both directions ... stored on
    # each side", with the NOT RUN note appended; (b7be347b, PLAN-D172 K-d): with both announces heard it was NOT RUN, not FAIL
    from test_rf_proof_guards import dry
    r = dry(tmp_path, LANE="rns", DRY_NOPATH=nopath)
    assert r.returncode == 0, r.stderr[-1500:]
    (leg,) = _leg(r, 13, "member both ways")
    if want is None:
        assert leg.endswith(" | DRY-PASS") and "NOT RUN" not in leg, leg
    else:
        assert leg.endswith(" | " + want) and "stored on each side" not in leg, leg
        assert not [ln for ln in r.stdout.splitlines() if ln.startswith("NOT RUN: row 13 ") and "member both ways:" in ln]


def _cmds(r):
    """The dry run's box commands, in order: (box, evidence file)."""
    import re
    return [m.groups() for ln in r.stdout.splitlines() if (m := re.match(r"  \[dry\] (\S+) > (\S+): ", ln))]


@pytest.mark.parametrize("unheard, want, called", [
    ("13-zero-heard", "the Zero's start announce not heard on H r5 (13-zero-heard.txt; H's RX/TX lines: 13-zero-heard-win.txt)",
     False),
    ("13-member-heard", "H's announce not heard on the Zero r2 (13-member-heard.txt; the Zero's RX/TX lines: "
                        "13-member-heard-win.txt)", True)])
def test_row_13s_member_leg_fails_on_an_announce_the_other_side_did_not_hear(tmp_path, unheard, want, called):
    # red-before (b7be347b, PLAN-D172 K-a/K-c): no one checked the announces were heard; a lost one became NO-PATH, NOT RUN
    from test_rf_proof_guards import dry
    r = dry(tmp_path, LANE="rns", DRY_UNHEARD=unheard)
    assert r.returncode == 0, r.stderr[-1500:]
    (leg,) = _leg(r, 13, "member both ways")
    assert leg.endswith(" | FAIL: row 13 member: " + want), leg
    files = [f for _, f in _cmds(r)]
    assert f"{unheard}-win.txt" in files and ("13-member-announce.txt" in files) == called, files
    assert "13-member-send.txt" not in files and "13-zero-send.txt" not in files, files     # no retry, no send after a miss


def test_row_13s_member_leg_hears_each_announce_before_the_next_step(tmp_path):
    # red-before (b7be347b, PLAN-D172 K-a..K-c): H called its announce right after the Zero's start, into the Zero's burst
    from test_rf_proof_guards import dry
    r = dry(tmp_path, LANE="rns")
    assert r.returncode == 0, r.stderr[-1500:]
    c = _cmds(r)
    order = [("H", "13-member-rfmark.txt"), ("Z", "13-zero-rfmark.txt"), ("Z", "13-zero-start.txt"), ("H", "13-zero-heard.txt"),
             ("Z", "13-zero-quiet.txt"), ("H", "13-member-announce.txt"), ("Z", "13-member-heard.txt"), ("H", "13-member-send.txt")]
    assert [c.index(x) for x in order] == sorted(c.index(x) for x in order), c
    assert "13-zero-heard-win.txt" not in [f for _, f in c]


def _rflog(tmp_path, lines):
    log = tmp_path / "rt" / "logs" / "r5" / "rf-reticulum.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("".join(ln + "\n" for ln in lines))
    return log


def test_rt_rfseen_takes_only_this_legs_rx_lines_of_the_address(tmp_path):
    # the identities are the same every run: an RX line of the address before the leg's mark is never this leg's
    _rflog(tmp_path, [f"2026-11-25T07:00:00.000Z RX rssi=-50 snr=9 len=236 hex=0071ab{DEST}",
                      f"2026-11-25T07:11:24.220Z TX rssi=- snr=- len=236 outcome=ok hex=0071ab{DEST}",
                      "2026-11-25T07:11:25.646Z RX rssi=-58 snr=11 len=198 hex=0051abcb730d11"])
    def run(frm):
        return _sourced(tmp_path, f'c=$(form rt_rfseen rid=r5 hex={DEST} from={frm}); bash -c "${{c//\\{{RT\\}}/{tmp_path}/rt}}"; echo "rc=$?"')
    assert run(1).stdout.splitlines()[-1] == "rc=0" and DEST in run(1).stdout
    assert run(2).stdout.splitlines() == ["rc=1"], run(2).stdout     # a TX of it and an RX of another address: not heard


ZADDR = "f0e1d2c3b4a5968778695a4b3c2d1e0f"   # made-up LXMF addresses (never a real device's)
HADDR = "0f1e2d3c4b5a69788796a5b4c3d2e1f0"


def test_rfheard_sees_a_masked_address_and_its_marker_keeps_it_out(tmp_path):
    # red-before (baeaf04b, kit r10 row 13): the marker echoed the address, the evidence masked it (lxmf.list), result()
    # never matched it: a heard announce was a STOP on every live run
    _rflog(tmp_path, [f"2026-11-25T15:48:29.000Z RX rssi=-58.00 snr=9 len=236 hex=0071ab{DEST}"])
    r = _sourced(tmp_path, f'SCRATCH=$EVD/s; mkdir -p "$SCRATCH"; echo {DEST} > "$SCRATCH/lxmf.list"; BOX_Z_RUNTIME={tmp_path}/rt; '
                           f'sshrun() {{ bash -c "$3"; }}; rfheard 13-member-heard Z r5 {DEST} 1; echo "rc=$?"')
    assert r.stdout.splitlines()[-1] == "rc=0", (r.stdout, r.stderr)
    seen = (tmp_path / "evd" / "13-member-heard.txt").read_text()
    assert seen.startswith("SEEN 13-member-heard ") and seen.rstrip().endswith(" rssi=-58.00") and DEST not in seen, seen


ROW13M = ('MODE=live; SCRATCH=$EVD/s; mkdir -p "$SCRATCH"; needs() { return 0; }; undo_push() { :; }; undo_mark() { echo 0; }; '
          'rmember() { echo H:KM; }; rzero() { echo Z:KZ; }; getk() { echo r5; }; rnsread() { :; }; spower() { :; }; '
          'hpower() { :; }; leg() { :; }; rnsx() { :; }; rnsback() { RNSB=; }; REPORT() { :; }; rnsnode() { :; }; keep() { :; }; '
          'must() { case $2 in 13-zero-lxmf.txt) echo "LXMF $ZA" > "$XRAW";; 13-member-lxmf.txt) echo "LXMF $HA" > "$XRAW";; '
          '*freq0.txt) echo "OWN " > "$OUT/$2";; esac; XRC=0; }; tx() { cat "$SCRATCH/lxmf.list"; exit 0; }; row_13 H:KO')


def test_row_13s_member_leg_masks_both_meshchat_addresses_it_reads(tmp_path):
    # red-before (baeaf04b, kit r10 row 13): the Zero's address was read but never put on lxmf.list: unmasked in the evidence
    # and not leak-scanned (H's only by the owner leg's list)
    r = _sourced(tmp_path, ROW13M, ZA=ZADDR, HA=HADDR)
    assert r.stdout.splitlines() == [ZADDR, HADDR], (r.stdout, r.stderr)


def test_rnsmark_and_rfline_give_the_first_line_after_the_mark(tmp_path):
    _rflog(tmp_path, ["a RX x", "b TX y"])
    r = _sourced(tmp_path, f'c=$(rnsmark r5); bash -c "${{c//\\{{RT\\}}/{tmp_path}/rt}}" > "$EVD/m.txt"; rfline m.txt; : > "$EVD/e.txt"; rfline e.txt')
    assert r.stdout.splitlines() == ["3", "1"], (r.stdout, r.stderr)


@pytest.mark.wallclock("rnsquiet polls its RF log once a second: 2 s without a new TX line")
def test_rnsquiet_says_quiet_after_two_seconds_without_a_new_tx_line(tmp_path):
    _rflog(tmp_path, ["a TX x"])
    t0 = time.monotonic()
    r = _sourced(tmp_path, f'c=$(rnsquiet r5); bash -c "${{c//\\{{RT\\}}/{tmp_path}/rt}}"')
    assert r.stdout.splitlines() == ["QUIET"] and time.monotonic() - t0 >= 1.9, (r.stdout, r.stderr)   # wallclock: 2 polls


def test_a_no_path_box_send_is_not_run_for_that_reason(tmp_path):
    # red-before (d7f86ac8): row 12's NO-PATH box -> peer was NOT RUN as "form not confirmed: rt_send"; the reason now names
    # the box's own RX of the PC's announce (here not heard: DRY_PCANNMISS)
    from test_rf_proof_guards import dry
    r = dry(tmp_path, LANE="full", ROWS_ONLY="5 12", DRY_NOPATH="12-box-send", DRY_PCANNMISS="12")
    assert r.returncode == 0, r.stderr[-1500:]
    (leg,) = _leg(r, 12, "box -> peer")
    assert leg.endswith(" | NOT RUN: PC-ANNOUNCE NOT heard by the box (9999-12-31T23:59:59.500Z), so the node had no path to "
                        "the PC, nothing sent"), leg
    assert _leg(r, 5, "box -> peer")[0].endswith(" | DRY-PASS")


# ---- the PC's second announce on air: the box's own RX of it (PCANN_PY, plan ROW12-PC-ANNOUNCE-QUIET v3 F2) --------------

PCHASH = "ab" * 16                                          # the PC's LXMF hash (a test value; the real one is new per run)
TID, BOXD = "11" * 16, "22" * 16                            # stand-ins: the rnsd's transport id, the box's LXMF address
RX = 'rssi=-15.00 snr=12.00 len={n} band=868 hex={h} ascii="..."'


def _frame(head, n):
    """A frame as the box's daemon logs it: `head` (the RNode header byte, flags, hops, addresses) and zeros up to n bytes
    (a21's kit run 00:01Z, box H r5 rf-daemon.log: the real layout and lengths; the payload is not needed)."""
    return head + "00" * (n - len(head) // 2)


def _pcann(tmp_path, lines, t="2026-11-25T00:02:10.500Z"):
    """PCANN_PY as the box runs it (this repo's lhpc, the product's rflog parser) over logs/r5/rf-daemon.log = `lines`."""
    from test_rf_proof_guards import source_only
    r, _ = source_only(tmp_path, 'printf %s "$PCANN_PY"')
    rt = tmp_path / "rt"
    (rt / "logs" / "r5").mkdir(parents=True)
    (rt / "logs" / "r5" / "rf-daemon.log").write_text("".join(ln + "\n" for ln in lines))
    out = subprocess.run([sys.executable, "-c", r.stdout, "r5", t, PCHASH], cwd=rt, env={**os.environ, "PYTHONPATH": str(REPO)},
                         capture_output=True, text=True, timeout=60, check=True).stdout
    assert PCHASH not in out and TID not in out, out                       # the evidence carries no address
    return out.splitlines()


def test_the_aired_check_finds_the_pcs_announce_by_the_header_types_destination(tmp_path):
    # the PC's rnsd re-sends a client's announce as HEADER_2 (flags 0x71: transport id at [3:19], dest at [19:35]), as the
    # box's own announce reads tonight; HEADER_1 (0x01) carries the dest at [3:19]
    h2 = _frame("9071" + "00" + TID + PCHASH, 236)
    h1 = _frame("2001" + "00" + PCHASH, 236)
    out = _pcann(tmp_path, [f"2026-11-25T00:02:10.230Z RX {RX.format(n=236, h=h2)}",
                            f"2026-11-25T00:02:11.000Z RX {RX.format(n=236, h=h1)}"])
    assert out == ["PCANN 2026-11-25T00:02:10.230Z rf-daemon.log len=236 flags=0x71 hops=0 header=2",
                   "PCANN 2026-11-25T00:02:11.000Z rf-daemon.log len=236 flags=0x01 hops=0 header=1",
                   "WINDOW 00:02:08 00:02:22 RX 2"], out


def test_the_aired_check_counts_no_other_frame(tmp_path):
    # tonight's lines in their layout: the PC's message (flags 0x00, LXMF DATA to the box: heard, not an announce), DATA to
    # the PC's hash (not an announce either), the PC's
    # hash at the HEADER_1 place of a HEADER_2 frame (there it is the transport id), another node's announce, the box's own
    # TX of an announce to the PC's hash, and a PC announce outside [t - 2 s, t + 12 s]
    lines = [f"2026-11-25T00:02:11.859Z RX {RX.format(n=228, h=_frame('2000' + '00' + BOXD, 228))}",
             f"2026-11-25T00:02:11.900Z RX {RX.format(n=228, h=_frame('2000' + '00' + PCHASH, 228))}",
             f"2026-11-25T00:02:12.000Z RX {RX.format(n=236, h=_frame('9071' + '00' + PCHASH + BOXD, 236))}",
             f"2026-11-25T00:02:13.000Z RX {RX.format(n=236, h=_frame('9071' + '00' + TID + BOXD, 236))}",
             "2026-11-25T00:02:10.230Z TX rssi=- snr=- len=236 outcome=ok band=868 hex=" + _frame("9071" + "00" + TID + PCHASH, 236)
             + ' ascii="..."',
             f"2026-11-25T00:02:08.400Z RX {RX.format(n=236, h=_frame('9071' + '00' + TID + PCHASH, 236))}",
             f"2026-11-25T00:02:22.600Z RX {RX.format(n=236, h=_frame('9071' + '00' + TID + PCHASH, 236))}"]
    assert _pcann(tmp_path, lines) == ["WINDOW 00:02:08 00:02:22 RX 4"]


def test_a_no_path_box_send_after_the_box_heard_the_pcs_announce_is_a_fail(tmp_path):
    # plan F2: heard by the box and still no path = a path defect (FAIL); not heard = the send could not be tried (NOT RUN,
    # by that reason); a sent message is judged by its delivery as before, the check recorded
    from test_rf_proof_guards import dry
    r = dry(tmp_path, LANE="full", ROWS_ONLY="5 12", DRY_NOPATH="12-box-send")
    assert r.returncode == 0, r.stderr[-1500:]
    (leg,) = _leg(r, 12, "box -> peer")
    assert leg.endswith(" | FAIL: row 12 box -> peer: PC-ANNOUNCE heard by the box (9999-12-31T23:59:59.500Z), yet the box's "
                        "node had no path to the PC (a path defect)"), leg
    ok = dry(tmp_path, LANE="full", ROWS_ONLY="5 12")
    assert _leg(ok, 12, "box -> peer")[0].endswith(" | DRY-PASS")
    assert "data: row 12: PC-ANNOUNCE heard by the box (9999-12-31T23:59:59.500Z)" in ok.stdout.splitlines()
    assert "data: row 5: PC-ANNOUNCE heard by the box (9999-12-31T23:59:59.500Z)" in ok.stdout.splitlines()


def test_a_delivered_box_send_passes_whatever_the_aired_check_found(tmp_path):
    # G2 280 B2, the rule (handler: option b): a delivered box -> peer send proves the box's path to the PC by itself; the
    # aired check is the NO-PATH diagnostic only, recorded here as a data line
    from test_rf_proof_guards import dry
    r = dry(tmp_path, LANE="full", ROWS_ONLY="5 12", DRY_PCANNMISS="12")
    assert r.returncode == 0, r.stderr[-1500:]
    assert _leg(r, 12, "box -> peer")[0].endswith(" | DRY-PASS")
    assert "data: row 12: PC-ANNOUNCE NOT heard by the box (9999-12-31T23:59:59.500Z)" in r.stdout.splitlines()


# ---- R0's prerequisite of the Reticulum rows: MeshChat's identity on each of their boxes ----------------------------------

NOMCID = "MeshChat has no identity yet (no state/meshchat/identity: it never started there); prerequisite: start MeshChat on it"


@pytest.mark.parametrize("lane, box, off, on", [("rns", "H", [13], []), ("rns", "Z", [13], []), ("full", "H", [12], [5]),
                                                ("full", "Z", [5], [12]), ("rns", "", [], [13])])
def test_r0_marks_a_reticulum_row_not_run_when_its_box_has_no_meshchat_identity(tmp_path, lane, box, off, on):
    # red-before (e14cf5be, R-P6 run 3): no such read; row 13 read H's identity before MeshChat's start and stopped on
    # "no identity" where MeshChat had never run
    from test_rf_proof_guards import dry
    r = dry(tmp_path, LANE=lane, DRY_NOMCID=box)
    assert r.returncode == 0, r.stderr[-1500:]
    lines = r.stdout.splitlines()
    r0 = r.stdout.split("== ROW R0", 1)[1].split("== ROW R1", 1)[0].splitlines()
    reads = sorted(ln.split(":")[0].strip() for ln in r0 if "-mcid.txt: " in ln)
    assert reads == ["[dry] H > R0-H-mcid.txt", "[dry] Z > R0-Z-mcid.txt"], reads  # each Reticulum box once (row 13: H twice)
    for row in off:
        legs = [ln for ln in lines if ln.startswith(f"REPORT | {row} | ")]
        assert legs and all(ln.endswith(f" | NOT RUN: box {box}: {NOMCID} once before the run (the row reads its LXMF "
                                         "address before its start)") for ln in legs), legs
        assert not any(f"> {row}-" in ln for ln in lines), row                     # the row ran no box command
    for row in on:
        assert any(ln.startswith(f"REPORT | {row} | ") and ln.endswith(" | DRY-PASS") for ln in lines), row


def test_the_meshchat_identity_read_needs_a_non_empty_file(tmp_path):
    root = tmp_path / "rt"
    mc = root / "state" / "meshchat"
    mc.mkdir(parents=True)
    cmd = _sourced(tmp_path, 'printf "%s" "$MCID"').stdout.replace("{RT}", str(root))
    got = []
    for content in (None, b"", b"\x01" * 64):
        if content is not None:
            (mc / "identity").write_bytes(content)
        r = subprocess.run(["bash", "-c", cmd], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30, check=False)
        got.append((r.returncode, r.stdout))
    assert got == [(0, "MCID none\n"), (0, "MCID none\n"), (0, "MCID yes\n")]
