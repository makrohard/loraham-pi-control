"""The firewall changes LHPC applies itself (`firewall_auto`): a pass asks the root helper over its socket.

The real controller and the real helper (`op_request`) are joined by a real socket; only the kernel's table, the box's
TCP listeners and `nginx` are simulated. What the helper refuses by itself is in test_firewall_request.py; here is what
LHPC asks for and when, what the gates then decide, and what is said when it did not work.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import socket
import threading
import time
import types

import pytest

import settings_fixture
from htmlq import parse
from firewall_fixture import (
    _REAL_OWNER, R1, R2, R3, Lab, _boot, _gate, _HostFs, _kiss, _nginx_stubs, _Nft, _remote_console, nft_table,
)
from lhpc.core import config as cfgmod
from lhpc.core import firewall as fw
from lhpc.core import firewall_helper as fh
from lhpc.adapters.cli import main as cli
from lhpc.core import ap_network, instances, maintenance, open_ports
from lhpc.core import service_firewall as sf
from lhpc.core import firewall_auto as auto
from lhpc.core.fw_card import port_blocked
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import Listener
from lhpc.core.services import ControllerService

pytestmark = pytest.mark.safety("firewall-fail-closed")

LONG = 30                      # seconds: bounds a wait for an event that always comes; its end is a failed test
RELEASED = "b6cc40704d2f330870d503a2ad15985ec341edb6bc39b6a6ed103be27a4b4795"      # the helper of 0.16.12 to 0.16.15
_REAL_ASK = auto.ask


def _ssh(source):
    return [{"name": "SSH", "port": "22", "proto": "tcp", "from": source, "on": True}]


WHY = "nft refused the candidate transaction: not supported"
# Settings the simulated kernel refuses, for its `refused` names their port.
REFUSED = [*_ssh("anywhere"), {"name": "Refused", "port": "4999", "proto": "tcp", "from": "anywhere", "on": True}]
EXTRA = [*_ssh("anywhere"), {"name": "Extra", "port": "4998", "proto": "tcp", "from": "anywhere", "on": True}]


class _Kernel(_Nft):
    """The simulated table with this boot's id and clock, so the controller finds the receipt fresh."""
    before = staticmethod(lambda argv: None)      # what a test does at one of the helper's commands
    late = 0.0                                    # seconds the helper gets to a request after it was sent
    refused = "dport 4999 "                       # it refuses a rule set with this text in it; None: none

    def run(self, argv, timeout=30.0, stdin_text=None):
        if argv[:2] == ["nft", "-c"] and self.refused and self.refused in stdin_text:
            return 1, "", "not supported"
        return self.before(argv) or super().run(argv, timeout, stdin_text)

    def boot_id(self):
        with open("/proc/sys/kernel/random/boot_id") as f:
            return f.read().strip()

    def boottime(self):
        return time.clock_gettime(time.CLOCK_BOOTTIME) + self.late


class _AutoBox(Lab):
    """A box whose apply command ran once, with r1 + r2 and a remote console: the request socket is served."""

    def __init__(self, tmp_path, sockets, monkeypatch):
        super().__init__(tmp_path, monkeypatch, (R1, R2))
        self.paths, self.asked, self.done = Paths(runtime_root=self.root), [], threading.Semaphore(0)
        self._said, self.units = [], True             # units: enabled at boot
        self.listen()
        self.nft = _Kernel(nft_table(monkeypatch).models)
        self.dirs = {"etc_dir": self.etc, "run_dir": self.run}
        monkeypatch.setattr(fw, "REQUEST_SOCKET", str(sockets / "request.sock"))
        monkeypatch.setattr(ControllerService, "_fw_units_enabled", lambda svc: self.units)
        monkeypatch.setattr(fh, "print", self._said.append, raising=False)       # what the unit sends back
        read = fh.read_request

        def noted(conn, uid):
            req, why = read(conn, uid)
            self.asked.append(req)
            return req, why
        monkeypatch.setattr(fh, "read_request", noted)

    def svc(self):
        host = _HostFs(self.host)
        host.listeners = list(self.listeners)
        known = host.exists
        host.exists = lambda path: os.path.exists(path) if path == fw.REQUEST_SOCKET else known(path)
        return ControllerService(system=host.system, paths=self.paths)

    def command(self, cand=None):
        """The apply command: `sudo bash firewall-apply.sh`."""
        os.makedirs(self.etc, exist_ok=True)
        cand = self.svc().firewall_candidate() if cand is None else cand
        for dest, text in ((fw.HELPER_DEST, fw.helper_source()), (fw.CANDIDATE_DEST, json.dumps(cand))):
            with open(dest, "w") as f:
                f.write(text)
        assert fh.op_apply(self.nft, fw.CANDIDATE_DEST, **self.dirs) == fh.EXIT_OK

    def check(self):
        """The check the box's timer runs every minute."""
        return fh.op_check(self.nft, **self.dirs)

    @contextlib.contextmanager
    def serving(self, answer=None):
        """The socket unit: one `op_request` per connection; or `answer(conn)` in its place."""
        srv = socket.socket(socket.AF_UNIX)
        srv.bind(fw.REQUEST_SOCKET)
        srv.listen()

        def loop():
            while True:
                try:
                    conn, _peer = srv.accept()
                except OSError:                       # the test is over
                    return
                with conn:
                    if answer:
                        answer(conn)
                    else:
                        self._said.clear()
                        fh.op_request(self.nft, conn, os.getuid(), **self.dirs)
                        with contextlib.suppress(OSError):          # its sender may have left
                            conn.sendall("".join(f"{line}\n" for line in self._said).encode())
                self.done.release()
        thread = threading.Thread(target=loop)
        thread.start()
        try:
            yield
        finally:
            srv.shutdown(socket.SHUT_RDWR)
            srv.close()
            thread.join(LONG)
            with contextlib.suppress(FileNotFoundError):       # the test took it away
                os.unlink(fw.REQUEST_SOCKET)

    def save(self, **firewall):
        """Saved by somebody else: nothing is asked for by the save itself."""
        cfgmod.save_firewall_config(self.paths, **firewall)

    def console(self, port):
        cfgmod.save_webserver_config(self.paths, bind="0.0.0.0", port=port, remote_exposed=True,
                                     allowed_cidrs=["192.168.178.0/24"])

    def listen(self, *ports, ip="0.0.0.0", uid=None):
        """What listens on the box, beside its SSH server (`uid` 0: sshd itself)."""
        self.listeners = [Listener("ipv4", "0.0.0.0", 22, 1, 0), *(Listener("ipv4", ip, port, 1, uid) for port in ports)]

    def status(self):
        return self.svc().firewall_status()

    def refusal(self):
        return self.svc().firewall_auto_refusal()

    def go(self, background=False):
        self.svc().firewall_auto_pass(background=background)

    def record(self):
        return json.loads(open(fw.TRANSITION_DEST).read()) if os.path.exists(fw.TRANSITION_DEST) else None

    def off(self):
        return self.snapshot()["candidate"].get("off", False)

    def blocked(self):
        return {r["port"] for r in self.snapshot()["model"]["rules"] if r["action"] == "drop" and "port" in r}


@pytest.fixture
def quiet(tmp_path, short_tmp_path, monkeypatch):
    """The box with nobody at the request socket (a test serves it itself)."""
    box = _AutoBox(tmp_path, short_tmp_path, monkeypatch)
    _remote_console(box)
    box.command()
    return box


@pytest.fixture
def box(quiet):
    with quiet.serving():
        yield quiet


def _scopes(svc, rid):
    """What Meshtastic's start on this radio binds for others to reach."""
    return svc._fw_prospective_stack_scopes("meshtastic", inst=instances.copy_of(svc, "meshtastic", rid)[0])


def _applied(box):
    st = box.status()
    return st["config_ok"] and st["live_ok"]


# --- the callers' gates ask first ---------------------------------------------------------------------------

def test_a_start_of_a_new_radios_stack_applies_the_firewall_itself(box):
    box.radios((R1, R2, R3))
    assert _gate(box.svc(), "meshtastic", "r3") == (True, "", [])                # the plan says it will start
    assert box.asked == [] and not _applied(box)                                # and asks for nothing
    assert _gate(box.svc(), "meshtastic", "r3", render=True) == (True, "", [])
    assert len(box.asked) == 1 and _applied(box)
    assert _gate(box.svc(), "meshtastic", "r3", render=True)[0] and len(box.asked) == 1       # nothing is owed now


def test_without_the_socket_the_start_is_refused_with_the_command(quiet):
    quiet.radios((R1, R2, R3))
    for render in (False, True):
        ok, _msg, cmds = _gate(quiet.svc(), "meshtastic", "r3", render=render)
        assert not ok and f"lhpc firewall --script > /dev/null && sudo bash {quiet.root}/config/files/firewall/firewall-apply.sh" in cmds
    assert not (quiet.root / "state" / "locks" / "firewall-auto.lock").exists()       # no pass, no file of one


def test_a_webserver_apply_applies_the_firewall_first(box, monkeypatch):
    box.console(9444)
    svc = box.svc()
    applied = _nginx_stubs(monkeypatch, svc)
    assert svc.webserver_apply().ok and applied == [1]
    assert _applied(box) and not svc.webserver_apply_pending()


def test_a_webserver_apply_for_this_box_only_waits_for_no_helper(box):
    box.radios((R1, R2, R3))
    assert box.svc().firewall_gate_activation([])[0] and box.asked == []


def test_the_maintenance_pass_finishes_a_deferred_webserver_apply_at_once(quiet, monkeypatch):
    """Its first task brings the firewall up to date, so the Apply that waited for it goes through in the same pass."""
    quiet.console(9444)
    svc = quiet.svc()
    applied = _nginx_stubs(monkeypatch, svc)
    assert not svc.webserver_apply().ok and svc.webserver_apply_pending()
    with quiet.serving():
        svc = quiet.svc()
        applied = _nginx_stubs(monkeypatch, svc)
        out = maintenance.run(svc)
    assert _applied(quiet) and applied == [1] and not svc.webserver_apply_pending()
    assert out["firewall"][0] is maintenance.Outcome.OK


def test_a_refusal_is_no_failed_maintenance_task(box):
    box.save(open_ports=REFUSED)
    for _ in range(2):
        assert maintenance.run(box.svc())["firewall"][0] is maintenance.Outcome.OK
    assert len(box.asked) == 1 and WHY in box.refusal()


@pytest.mark.parametrize("ask", [lambda svc: _gate(svc, "meshtastic", "r3", render=True),
                                 lambda svc: svc.firewall_gate_activation([8443])], ids=["start", "webserver apply"])
def test_the_gates_wait_for_an_automatic_apply_that_is_at_work(box, monkeypatch, ask):
    """The background applies a new radio; a start of its stack or a webserver apply comes while the helper's journal
    is on the disk, which alone reads as a half-installed firewall."""
    box.radios((R1, R2, R3))
    at_load, let_go = threading.Event(), threading.Event()

    def hold(argv):
        if argv[:2] == ["nft", "-f"]:
            at_load.set()
            assert let_go.wait(LONG)
    box.nft.before = hold
    background = threading.Thread(target=box.go, kwargs={"background": True})
    background.start()
    assert at_load.wait(LONG)
    assert box.svc()._fw_integration_state() == "partial"

    def its_turn(_seconds):                                                     # the gate found the pass at work
        let_go.set()
        background.join(LONG)
    monkeypatch.setattr(auto, "time", types.SimpleNamespace(
        monotonic=lambda: 1000.0, sleep=its_turn, clock_gettime=time.clock_gettime, CLOCK_BOOTTIME=time.CLOCK_BOOTTIME))
    assert ask(box.svc()) == (True, "", [])
    assert let_go.is_set() and len(box.asked) == 1


# --- a change that limits SSH ---------------------------------------------------------------------------------

def _ssh_from(box):
    return {e["cidr"] for e in box.snapshot()["candidate"]["extra_allow"] if e["port"] == 22}


def test_a_change_that_limits_ssh_is_applied_once_confirmed_and_not_even_asked_for_before(box):
    box.go(background=True)                                                     # writes the script
    script, saved = _script(box), box.svc().config().firewall
    r = box.svc().firewall_configure(open_ports=_ssh("home"))
    assert not r.ok and "limits SSH" in r.summary
    assert box.asked == [] and _script(box) == script and box.svc().config().firewall == saved
    r = box.svc().firewall_configure(open_ports=_ssh("home"), confirm_close_ssh=True)
    assert r.ok and _applied(box) and _ssh_from(box) == set(open_ports.HOME)
    assert len(box.asked) == 1 and "firewall-apply.sh" not in "\n".join(r.details)


def test_the_background_applies_a_saved_limit_on_ssh_without_a_question(box):
    box.save(open_ports=[])
    box.go(background=True)
    assert _applied(box) and _ssh_from(box) == set() and box.refusal() == ""


# --- refusals and failures: kept, said, not asked again by the background --------------------------------------

def test_a_refused_change_is_saved_but_not_applied_and_the_reason_is_said(box):
    before = box.snapshot()
    r = box.svc().firewall_configure(open_ports=REFUSED)
    assert r.ok and box.snapshot() == before and WHY in box.refusal()
    assert WHY in r.details[0] and "firewall-apply.sh" in r.details[1]
    for render in (False, True):
        ok, msg, cmds = _gate(box.svc(), "meshtastic", "r2", render=render)
        assert not ok and WHY in msg and f"lhpc firewall --script > /dev/null && sudo bash {box.root}/config/files/firewall/firewall-apply.sh" in cmds
    assert len(box.asked) == 2                                                  # the save and the start, not its plan
    box.nft.refused = None
    box.command()
    assert _applied(box) and box.refusal() == "" and _gate(box.svc(), "meshtastic", "r2")[0]


def test_the_background_asks_once_for_refused_settings_and_a_start_asks_again(box):
    box.save(open_ports=REFUSED)
    for _ in range(3):
        box.go(background=True)
    assert len(box.asked) == 1
    box.save(open_ports=_ssh("anywhere"))                                       # the applied settings again
    box.go(background=True)
    assert _applied(box) and box.refusal() == ""
    box.save(open_ports=REFUSED)                                                # and the refused ones again
    box.go(background=True)
    assert len(box.asked) == 1 and WHY in box.refusal()
    box.go()
    assert len(box.asked) == 2
    box.save(open_ports=_ssh("anywhere"))
    box.radios((R1, R2, R3))                                                    # other settings: a new question
    box.go(background=True)
    assert len(box.asked) == 3 and _applied(box)
    assert not (box.root / "state" / "firewall-auto.json").exists()             # an old reason holds back no later ask


def _script(box):
    """The settings the apply command on the page carries."""
    text = (box.root / "config/files/firewall/firewall-apply.sh").read_text()
    held, = (line for line in text.splitlines() if line.startswith("{") and '"endpoints"' in line)
    return json.loads(held)


def test_the_command_applies_a_change_saved_elsewhere_that_was_refused(box):
    assert box.svc().firewall_configure(open_ports=REFUSED).ok                  # the helper refuses it
    box.radios((R1, R2, R3))
    box.go(background=True)
    assert len(box.asked) == 2 and box.refusal() and not _applied(box)
    box.nft.refused = None
    box.command(_script(box))
    assert _applied(box) and box.refusal() == ""


@pytest.mark.parametrize("answer", [None, lambda conn: None], ids=["applied", "no-answer"])
def test_the_command_is_never_older_than_what_the_background_asked_for(quiet, answer):
    assert quiet.svc().firewall_render().ok
    with quiet.serving(answer):
        quiet.radios((R1, R2, R3))
        quiet.go(background=True)
    assert _applied(quiet) is (answer is None)
    assert _script(quiet) == quiet.svc().firewall_candidate()


@pytest.mark.parametrize("refused", [True, False], ids=["refused", "applied"])
def test_nothing_is_asked_for_before_the_script_carries_the_settings(box, monkeypatch, refused):
    """A candidate request waits until its apply script has been written successfully."""
    if refused:
        assert box.svc().firewall_configure(open_ports=REFUSED).ok
    asked = len(box.asked)
    box.radios((R1, R2, R3))

    def full(*args, **kwargs):
        raise OSError("no space left")
    with monkeypatch.context() as disk:
        disk.setattr(sf, "_atomic_write_script", full)
        box.go(background=True)
    assert len(box.asked) == asked and not _applied(box) and box.refusal() == ""
    box.go(background=True)
    assert _script(box) == box.svc().firewall_candidate()
    assert _applied(box) is not refused and bool(box.refusal()) is refused


def _refuse(conn):
    conn.makefile("rb").read()
    conn.sendall(f"too wide\n{fw.ANSWER_END}\n".encode())


@pytest.mark.parametrize("answer", [_refuse, lambda conn: None], ids=["refused", "no answer"])
def test_the_script_follows_a_radio_that_comes_and_goes(quiet, answer):
    with quiet.serving(answer):
        quiet.radios((R1, R2, R3))
        quiet.go(background=True)
        assert not _applied(quiet) and _script(quiet) == quiet.svc().firewall_candidate()
        assert quiet.refusal() == ("too wide" if answer is _refuse else "")
        quiet.radios((R1, R2))
        quiet.go(background=True)
    assert _applied(quiet) and _script(quiet) == quiet.svc().firewall_candidate() and quiet.refusal() == ""


def test_without_the_socket_a_pass_still_writes_the_script(quiet):
    """A box whose apply command last ran with a helper of before the request socket."""
    assert quiet.svc().firewall_render().ok
    script = quiet.root / "config/files/firewall/firewall-apply.sh"
    script.write_text(script.read_text().replace(fw.REQUEST_SOCKET_UNIT, "other.unit"))   # an older version's script
    assert _script(quiet) == quiet.svc().firewall_candidate()
    quiet.go(background=True)
    assert fw.REQUEST_SOCKET_UNIT in script.read_text()
    assert _line(quiet) == "Run the apply command once, then LHPC applies changes itself."
    for radios in ((R1, R2, R3), (R1, R2)):
        quiet.radios(radios)
        assert _script(quiet) != quiet.svc().firewall_candidate()
        quiet.go(background=True)
        assert _script(quiet) == quiet.svc().firewall_candidate()


def test_a_pass_whose_write_failed_writes_the_script_next_time(box, monkeypatch):
    _asked_and_refused(box)
    box.save(open_ports=_ssh("anywhere"))                                       # the applied settings again

    def full(*args, **kwargs):
        raise OSError("no space left")
    _unverified(box)
    with monkeypatch.context() as disk:
        disk.setattr(sf, "_atomic_write_script", full)
        box.go(background=True)
    assert _script(box) != box.svc().firewall_candidate()
    assert _line(box) == "Not applied automatically: the live rules are not verified. Run the apply command."
    box.go(background=True)
    assert _script(box) == box.svc().firewall_candidate()


def _moved(box, *listening):
    box.console(9443)
    box.listen(8443)
    box.go()
    box.listen(*listening)


def _unverified(box):
    box.nft.loaded = None
    box.check()


def _asked_and_refused(box):
    box.save(open_ports=REFUSED)
    box.go()


# What a pass with a request socket, a lock and a buildable candidate finds, and how often it then asks the helper.
PASSES = {
    "nothing owed": (lambda box: None, 0),
    "applied": (lambda box: box.radios((R1, R2, R3)), 1),
    "refused": (lambda box: box.save(open_ports=REFUSED), 1),
    "refused before": (_asked_and_refused, 0),
    "live rules not verified": (_unverified, 0),
    "no receipt": (lambda box: os.unlink(fw.RECEIPT_PATH), 0),
    "apply interrupted": (lambda box: box.write(fw.JOURNAL_DEST, {}), 0),
    "old port in use": (lambda box: _moved(box, 8443), 0),
    "cleanup": (_moved, 1)}


@pytest.mark.parametrize("finds, asks", PASSES.values(), ids=PASSES)
def test_every_pass_brings_the_script_to_the_saved_settings(box, finds, asks):
    finds(box)
    cand, asked = box.svc().firewall_candidate(), len(box.asked)
    box.svc().firewall_scripts(candidate={**cand, "mode": "compatibility"})
    box.go(background=True)
    assert len(box.asked) == asked + asks and _script(box) == cand
    path = box.root / "config/files/firewall/firewall-apply.sh"
    written = path.stat().st_ino
    box.go(background=True)
    assert path.stat().st_ino == written                                       # the same text is not written again
    path.symlink_to(path.rename(box.root / "elsewhere.sh"))
    box.go(background=True)
    assert not path.is_symlink() and _script(box) == cand


def test_a_cleanup_does_not_need_the_script(box, monkeypatch):
    _moved(box)
    assert box.snapshot()["transitional"]

    def full(*args, **kwargs):
        raise OSError("no space left")
    monkeypatch.setattr(sf, "_atomic_write_script", full)
    (box.root / "config/files/firewall/firewall-apply.sh").unlink()
    box.go(background=True)
    assert "cleanup" in box.asked[-1] and not box.snapshot()["transitional"]


def test_a_refused_webserver_apply_says_why(box, monkeypatch):
    box.save(open_ports=REFUSED)
    box.console(9444)
    svc = box.svc()
    _nginx_stubs(monkeypatch, svc)
    r = svc.webserver_apply()
    assert not r.ok and WHY in r.summary and svc.webserver_apply_pending()


@pytest.mark.parametrize("at, answer, why", [
    (["nft", "-c", "-f"], (1, "", "kernel says no"), "kernel says no"),
    (["nft", "-f"], (1, "", "no memory"), "apply failed at")], ids=["rules refused", "load rolled back"])
def test_a_failed_apply_is_kept_like_a_refusal(box, at, answer, why):
    before = box.snapshot()
    box.radios((R1, R2, R3))
    failed = []

    def fail(argv):                               # the first load only: the way back to the old rules works
        if argv[:len(at)] == at and not failed:
            failed.append(1)
            return answer
    box.nft.before = fail
    for _ in range(3):
        box.go(background=True)
    assert len(box.asked) == 1 and why in box.refusal()
    assert box.check() == fh.EXIT_OK and box.snapshot() == before and not box.status()["config_ok"]
    box.go(background=True)                                                    # the minute's check is no new question
    assert len(box.asked) == 1 and why in box.refusal()
    box.go()
    assert _applied(box) and box.refusal() == ""


def test_a_late_helper_is_no_refusal(box):
    box.radios((R1, R2, R3))
    box.nft.late = 20.0
    box.go(background=True)
    assert len(box.asked) == 1 and not _applied(box) and box.refusal() == ""
    box.nft.late = 0.0
    box.go(background=True)
    assert len(box.asked) == 2 and _applied(box)


@pytest.mark.parametrize("about_now", fh.NOT_NOW)
def test_an_answer_about_this_moment_is_no_refusal(quiet, about_now):
    """The helper is busy, or could not read the request: the same settings are asked for again."""
    quiet.radios((R1, R2, R3))

    def answer(conn):
        conn.makefile("rb").read()
        conn.sendall(f"{about_now}another firewall operation is running\n{fh.ANSWER_END}\n".encode())
    with quiet.serving(answer):
        quiet.go(background=True)
    assert not _applied(quiet) and quiet.refusal() == ""
    with quiet.serving():
        quiet.go(background=True)
    assert _applied(quiet)


def test_a_start_is_refused_when_the_helper_does_not_answer(quiet):
    """The dry run could only say that the start would ask; the start itself goes by what is applied."""
    quiet.radios((R1, R2, R3))
    with quiet.serving(lambda conn: conn.makefile("rb").read()):
        assert _gate(quiet.svc(), "meshtastic", "r3")[0]
        assert not _gate(quiet.svc(), "meshtastic", "r3", render=True)[0]


def test_a_very_long_answer_is_kept_in_part_and_silence_does_not_replace_it(quiet):
    quiet.radios((R1, R2, R3))

    def answer(conn):
        conn.makefile("rb").read()
        conn.sendall(b"too wide " * 2000 + f"\n{fw.ANSWER_END}\n".encode())
    with quiet.serving(answer):
        quiet.go()
    assert quiet.refusal() == ("too wide " * 2000)[:500]
    with quiet.serving(lambda conn: conn.makefile("rb").read()):
        quiet.go()
    assert quiet.refusal() == ("too wide " * 2000)[:500]


@pytest.mark.parametrize("ends", [False, True], ids=["falls silent", "hangs up"])
@pytest.mark.parametrize("part", [b"", b"it would", b"candidate rejected:\n"])
def test_no_answer_or_half_of_one_is_no_refusal(quiet, monkeypatch, part, ends):
    quiet.radios((R1, R2, R3))
    over, heard = threading.Event(), []

    def answer(conn):
        heard.append(conn.makefile("rb").read())                                # else the end is a reset, not an end
        conn.sendall(part)
        if not ends:
            assert over.wait(LONG)
    with monkeypatch.context() as short, quiet.serving(answer):
        if not ends:
            short.setattr(auto, "ask", lambda request, wait_s: _REAL_ASK(request, wait_s=0.2))     # gives up soon
        quiet.go(background=True)
        over.set()
    assert len(heard) == 1 and not _applied(quiet) and quiet.refusal() == ""
    with quiet.serving():
        quiet.go(background=True)
    assert _applied(quiet)


def _clock(monkeypatch):
    """The seconds `firewall_auto` reads, moved by the test."""
    now = [0.0]
    monkeypatch.setattr(auto, "time", types.SimpleNamespace(
        monotonic=lambda: now[0], clock_gettime=time.clock_gettime, CLOCK_BOOTTIME=time.CLOCK_BOOTTIME))
    return now


def test_an_answer_after_the_wait_is_no_answer(quiet, monkeypatch):
    """The wait for each piece of the answer ends with the one bound, also when the whole answer is there by then."""
    now = _clock(monkeypatch)

    def late(conn):
        conn.makefile("rb").read()                                              # the request is sent as a whole
        now[0] = 16.0
        with contextlib.suppress(OSError):                                      # its sender may have left
            conn.sendall(f"refused\n{fw.ANSWER_END}\n".encode())
    with quiet.serving(late):
        assert auto.ask({"cleanup": ""}, wait_s=15.0) == ""


@pytest.mark.parametrize("took,left", [(4.0, 11.0), (16.0, -1.0)], ids=["slow", "too slow"])
def test_the_look_at_the_settings_counts_against_the_pass(box, monkeypatch, took, left):
    """A slow read of the status leaves less for the request, and nothing is sent once the time is up."""
    now, waits, looks, status = _clock(monkeypatch), [], [], ControllerService.firewall_status
    box.radios((R1, R2, R3))

    def slow(svc):
        now[0] += 0.0 if looks else took                                        # the first look of the pass
        looks.append(1)
        return status(svc)

    def ask(request, wait_s):
        waits.append(wait_s)
        return _REAL_ASK(request, wait_s=wait_s)
    monkeypatch.setattr(ControllerService, "firewall_status", slow)
    monkeypatch.setattr(auto, "ask", ask)
    box.go(background=True)
    if left > 0:
        assert waits == [left] and len(box.asked) == 1
    else:
        assert not box.asked


def test_rules_changed_by_hand_are_reported_and_not_put_back(box):
    before, loaded = box.snapshot(), box.nft.loaded
    box.radios((R1, R2, R3))
    box.nft.loaded = None                                                       # somebody removed the table
    for _ in range(2):
        box.go()
    assert box.snapshot() == before and box.nft.loaded is None
    assert "the live rules are not the ones applied last" in box.refusal()
    box.check()
    asked = len(box.asked)
    box.go(background=True)                                                    # the check says so too: not asked again
    assert len(box.asked) == asked
    box.nft.loaded = loaded                                                    # the applied rules are back
    box.check()
    box.go(background=True)
    assert _applied(box) and box.refusal() == ""


def test_a_list_with_everyone_and_one_network_keeps_that_networks_rules_after_an_update(box):
    """The rules in force for such a list let that network alone in; no pass of a later LHPC opens the ports wider."""
    lan = "192.168.178.0/24"

    def lists(cidrs):
        cfgmod.save_webserver_config(box.paths, bind="0.0.0.0", port=8443, remote_exposed=True, allowed_cidrs=cidrs)
        cfgmod.save_stackweb_config(box.paths, "meshtastic", mode="lan", port=8445, allowed_cidrs=cidrs)
    lists([lan])
    box.go(background=True)
    asked, rules = len(box.asked), box.snapshot()
    assert [e["allow_cidrs"] for e in rules["candidate"]["proxy_ingress"] if e["port"] in (8443, 8445)] == [[lan]] * 2
    lists(["0.0.0.0/0", lan])
    box.go(background=True)
    assert len(box.asked) == asked and box.snapshot() == rules and _applied(box)


def test_a_drift_with_nothing_saved_asks_for_nothing(box):
    box.go(background=True)                                                     # it writes the script
    assert _line(box) == "LHPC applies changes itself."
    box.nft.loaded = None
    box.check()
    box.go()
    assert box.asked == [] and box.status()["reason"] == "unverified"
    assert "the live rules are not verified. Run the apply command" in _line(box)       # it does not say LHPC applies


def test_a_drift_with_kept_rules_left_asks_for_no_cleanup(box):
    """Nothing listens on the old port any more, but the rules are not proven live: the check or the command first."""
    _moved(box)
    assert box.status()["transitional"]
    box.nft.loaded = None
    box.check()
    box.go()
    assert len(box.asked) == 1 and box.record() and box.status()["reason"] == "unverified"


def test_settings_the_firewall_cannot_be_built_from_are_not_asked_for(box, monkeypatch):
    def broken(svc, **kw):
        raise ValueError("no such mode")
    monkeypatch.setattr(ControllerService, "firewall_candidate", broken)
    box.go()
    assert box.asked == [] and box.refusal() == ""
    assert _line(box).endswith("saved settings: no such mode. Fix that first; until then LHPC applies no change. "
                               "Do not run the apply command.")


@pytest.mark.parametrize("name", ["firewall-auto.json", "locks/firewall-auto.lock"])
def test_a_file_of_its_own_that_cannot_be_written_breaks_no_save(box, name):
    (box.root / "state" / name).mkdir(parents=True)
    assert box.svc().firewall_configure(open_ports=REFUSED).ok
    assert not _applied(box)


# --- one pass at a time, and what comes too late ----------------------------------------------------------------

def test_a_pass_that_read_older_settings_never_undoes_a_later_save(box, monkeypatch):
    """The first pass has read "off" and is about to ask; "on" is saved and wants its own pass meanwhile."""
    at_ask, let_go = threading.Event(), threading.Event()

    def ask(request, **kw):
        if request["candidate"].get("off"):
            at_ask.set()
            assert let_go.wait(LONG)
        return _REAL_ASK(request, **kw)
    monkeypatch.setattr(auto, "ask", ask)
    box.save(enabled=False)
    first = threading.Thread(target=box.go)
    first.start()
    assert at_ask.wait(LONG)
    box.save(enabled=True, open_ports=_ssh("anywhere"))

    def its_turn(_seconds):
        let_go.set()
        first.join(LONG)
    monkeypatch.setattr(auto, "time", types.SimpleNamespace(
        monotonic=lambda: 1000.0, sleep=its_turn, clock_gettime=time.clock_gettime, CLOCK_BOOTTIME=time.CLOCK_BOOTTIME))
    box.go()
    assert [r["candidate"].get("off", False) for r in box.asked] == [True, False]
    assert _applied(box) and not box.off()


def test_a_pass_reads_settings_saved_since_its_program_last_did(box):
    svc = box.svc()
    assert svc.config().firewall.enabled
    box.save(enabled=False)
    svc.firewall_auto_pass()
    assert box.off()


def test_a_pass_gives_up_its_turn_while_there_is_still_time_for_a_request(box, monkeypatch, fake_clock):
    box.radios((R1, R2, R3))
    monkeypatch.setattr(auto, "time", types.SimpleNamespace(
        monotonic=fake_clock.monotonic, sleep=fake_clock.sleep, clock_gettime=time.clock_gettime,
        CLOCK_BOOTTIME=time.CLOCK_BOOTTIME))
    lock, began = box.root / "state" / "locks" / "firewall-auto.lock", fake_clock.now
    lock.parent.mkdir(parents=True, exist_ok=True)
    with open(lock, "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        box.go()
    assert box.asked == [] and fake_clock.now - began == pytest.approx(9.0, abs=0.2)        # 6 of the 15 s are left
    box.go()
    assert len(box.asked) == 1 and _applied(box)


def test_time_spent_waiting_for_its_turn_is_taken_from_the_requests(box, monkeypatch, fake_clock):
    """The whole pass ends in 15 s: after 5 s in the queue the helper gets 10."""
    waits = []
    monkeypatch.setattr(auto, "ask", lambda request, wait_s: waits.append(wait_s) or "")
    box.radios((R1, R2, R3))
    began, lock = fake_clock.now, box.root / "state" / "locks" / "firewall-auto.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    with open(lock, "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)

        def sleep(seconds):
            fake_clock.sleep(seconds)
            if fake_clock.now - began >= 5.0:
                fcntl.flock(held, fcntl.LOCK_UN)
        monkeypatch.setattr(auto, "time", types.SimpleNamespace(monotonic=fake_clock.monotonic, sleep=sleep))
        box.go()
    assert waits == [pytest.approx(10.0, abs=0.2)]


def test_a_request_leaves_the_helper_time_for_its_work(box):
    box.radios((R1, R2, R3))
    began = time.clock_gettime(time.CLOCK_BOOTTIME)
    box.go()
    ended = time.clock_gettime(time.CLOCK_BOOTTIME)
    assert 12.0 - (ended - began) <= box.asked[0]["until"] - began <= 12.0 + (ended - began)     # 3 s before 15


def test_an_off_nobody_waits_for_any_longer_changes_nothing(box):
    """SSH only from home: "Off" reaches the helper after its sender gave up and "On" was saved again."""
    assert box.svc().firewall_configure(open_ports=_ssh("home"), confirm_close_ssh=True).ok
    box.command()
    before = box.snapshot()
    box.save(enabled=False)
    box.nft.late = 20.0
    box.go()
    assert box.asked[-1]["candidate"]["off"] is True and box.snapshot() == before
    box.save(enabled=True)
    box.nft.late = 0.0
    box.go(background=True)
    assert _applied(box) and not box.off()                                     # still on, no command needed


@pytest.mark.parametrize("kernel_refuses", [False, True])
def test_an_off_still_at_work_when_its_sender_gives_up(box, monkeypatch, kernel_refuses):
    """SSH only from home. "Off" began in time and is held at its load; its sender's wait ends, "On" is saved and
    confirmed, then the load goes on. The next pass switches on again, unless the kernel refuses the rules."""
    box.save(open_ports=_ssh("home"))
    box.command()
    at_load, let_go = threading.Event(), threading.Event()

    def hold(argv):
        if argv[:2] == ["nft", "-f"] and not at_load.is_set():
            at_load.set()
            assert let_go.wait(LONG)
    box.nft.before = hold
    box.nft.late = -20.0                                                       # in time, however slow this machine is
    box.save(enabled=False)
    with monkeypatch.context() as short:
        short.setattr(auto, "ask", lambda request, wait_s: _REAL_ASK(request, wait_s=0.2))         # gives up soon
        box.go()
    assert at_load.wait(LONG)
    assert "limits SSH" in box.svc().firewall_configure(enabled=True).summary
    assert box.svc().firewall_configure(enabled=True, confirm_close_ssh=True).ok
    assert len(box.asked) == 1 and not _applied(box)                           # the helper is at work: nothing is asked
    box.nft.late = 0.0
    let_go.set()
    assert box.done.acquire(timeout=LONG) and box.off()
    st = box.status()
    assert (st["reason"], "Still off" in st["line"]) == ("changes-pending", True)
    if kernel_refuses:
        box.nft.refused = "table"
    box.go(background=True)
    if kernel_refuses:
        assert box.off() and "Still off" in box.status()["line"] and WHY in box.refusal()
        box.nft.refused = None
        box.command()
    assert _applied(box) and not box.off() and box.refusal() == ""
    assert {e["cidr"] for e in box.snapshot()["candidate"]["extra_allow"]} == set(open_ports.HOME)


def _kiss_on(box, port):
    return any(e["port"] == port and "kiss" in e["id"] for e in box.snapshot()["candidate"]["endpoints"])


def test_a_stack_on_sshs_port_is_confirmed_through_lhpc_config_and_applied_without_the_command(box, monkeypatch, capsys):
    """Case 3. Root's helper takes the settings; when the stack leaves the port again, one pass ends the block."""
    monkeypatch.setattr(open_ports, "sshd_config_ports", lambda etc: {2222})
    box.listen(2222, uid=0)
    ssh = {"name": "SSH 2222", "port": "2222", "proto": "tcp", "from": "anywhere", "on": True}
    assert box.svc().firewall_configure(open_ports=[*_ssh("anywhere"), ssh]).ok and _applied(box)
    monkeypatch.setattr(cli, "ControllerService", box.svc)
    assert cli.main(["config", "kiss@r1", "kiss_bind", "192.168.178.0/24"]) == 0
    port = ["config", "kiss@r1", "kiss_port"]
    assert cli.main([*port, "2222"]) == 1 and "this box's SSH port" in capsys.readouterr().out
    box.go(background=True)
    assert _applied(box) and not _kiss_on(box, 2222)
    assert cli.main([*port, "2222", "--confirm-phrase", "close-ssh"]) == 0
    box.go(background=True)
    assert _applied(box) and box.refusal() == "" and _kiss_on(box, 2222) and 2222 not in box.blocked()
    assert cli.main([*port, "8001"]) == 0
    box.go(background=True)                                                    # though sshd still listens there
    assert _applied(box) and 2222 not in box.blocked() and not box.snapshot()["transitional"]
    assert box.refusal() == "" and {e["port"] for e in box.snapshot()["candidate"]["extra_allow"]} == {22, 2222}


@pytest.mark.parametrize("sshd", [0, 65534, 4_000_000], ids=["root", "root in the web console", "another user"])
@pytest.mark.parametrize("uid", [1000, None], ids=["the stack", "user not read"])
def test_a_block_on_sshs_port_stays_while_lhpcs_user_or_an_unread_one_listens_there(box, monkeypatch, uid, sshd):
    """Saved away from the port but not restarted: the block is what keeps the stack from the network. Any other user's
    socket lets it go: the sandboxed web console sees root's as 65534."""
    monkeypatch.setattr(auto, "os", types.SimpleNamespace(getuid=lambda: 1000))
    monkeypatch.setattr(open_ports, "sshd_config_ports", lambda etc: {2222})
    _kiss(box.svc(), {"kiss_host": "0.0.0.0", "kiss_port": "2222"})
    assert box.svc().firewall_configure(mode="compatibility").ok
    box.go()
    box.listen(2222, uid=uid)
    box.listeners.append(Listener("ipv6", "::", 2222, 1, sshd))                # sshd, beside it
    _kiss(box.svc(), {"kiss_port": "8001"})
    for _ in range(2):
        box.go(background=True)
        assert 2222 in box.blocked() and box.snapshot()["transitional"]
    box.listen(2222, uid=sshd)                                                 # the stack has left, sshd is there
    box.go(background=True)
    assert 2222 not in box.blocked() and not box.snapshot()["transitional"]


# --- the end of a transition ----------------------------------------------------------------------------------

def test_after_a_radio_is_removed_one_pass_ends_the_transition_unless_its_page_still_listens(box):
    box.radios((R1, R2, R3))
    box.go()
    page = box.svc()._page_ports()["meshtastic@r3"]

    def removed(*listening):
        box.listen(*listening)
        box.radios((R1, R2))
        box.go(background=True)
        return box.status()["reason"]
    assert removed() == "active" and [list(r)[0] for r in box.asked[-2:]] == ["candidate", "cleanup"]
    box.radios((R1, R2, R3))
    box.go()
    assert removed(page) == "transition" and page in {e["port"] for e in box.record()["old_allow"]}
    assert "LHPC removes the old openings and blocks itself" in _line(box)     # and no command
    box.listen()                                                               # nginx drops the page after the apply
    box.go(background=True)
    assert box.status()["reason"] == "active" and box.record() is None


def test_the_cleanup_of_the_same_pass_gets_only_the_time_the_change_left(box, monkeypatch, fake_clock):
    """One limit for both requests: a web request or a start waits for the whole pass."""
    monkeypatch.setattr(auto, "time", types.SimpleNamespace(
        monotonic=fake_clock.monotonic, sleep=fake_clock.sleep, clock_gettime=time.clock_gettime,
        CLOCK_BOOTTIME=time.CLOCK_BOOTTIME))
    waits = []

    def slow(request, wait_s):
        waits.append((list(request)[0], wait_s))
        answer = _REAL_ASK(request, wait_s=wait_s)
        fake_clock.sleep(5.0)
        return answer
    box.console(9443)
    monkeypatch.setattr(auto, "ask", slow)
    box.go()
    assert waits == [("candidate", 15.0), ("cleanup", 10.0)] and box.status()["reason"] == "active"


def test_a_moved_console_port_stays_open_until_nothing_listens_there(box):
    box.console(9444)
    box.listen(8443)
    for _ in range(2):
        box.go(background=True)
    assert box.snapshot()["transitional"] and len(box.asked) == 1
    box.listen()
    box.go(background=True)
    assert not box.snapshot()["transitional"] and list(box.asked[-1]) == ["cleanup", "until"]


@pytest.mark.parametrize("change", [{"kiss_port": "9002"}, {"kiss_host": "127.0.0.1"}])
def test_a_blocked_port_stays_blocked_while_its_program_still_runs_there(box, change):
    """Compatibility mode: the kept drop rule is all that protects a program on its old address."""
    _kiss(box.svc(), {"kiss_host": "0.0.0.0", "kiss_port": "9001"})
    assert box.svc().firewall_configure(mode="compatibility").ok and 9001 in box.blocked()
    _kiss(box.svc(), change)
    box.listen(9001, uid=0)                                                    # root's too: not a port of SSH
    for _ in range(3):
        box.go()
    assert 9001 in box.blocked() and all("candidate" in r for r in box.asked)
    box.listen(9001, ip="127.0.0.1")                                           # nobody else reaches that one
    box.go()
    assert 9001 not in box.blocked() and not box.snapshot()["transitional"]


def test_off_and_on_again_keeps_a_port_blocked_while_its_program_still_runs_there(box):
    _kiss(box.svc(), {"kiss_host": "0.0.0.0", "kiss_port": "9001"})
    assert box.svc().firewall_configure(mode="compatibility").ok
    box.listen(9001)
    _kiss(box.svc(), {"kiss_port": "9002"})
    assert box.svc().firewall_configure(enabled=False).ok
    box.go()
    st = box.status()
    assert not box.blocked() and (st["reason"], st["transitional"]) == ("off", True)
    assert box.svc().firewall_configure(enabled=True).ok
    box.go()
    assert 9001 in box.blocked()
    box.listen()
    box.go()
    assert 9001 not in box.blocked()


@pytest.mark.parametrize("record, probe_fails", [
    ({"old_allow": [], "old_drop": [{"proto": "udp", "port": 22}]}, False),
    ({"old_allow": [], "old_drop": [{"proto": "tcp", "port": 5000}]}, True),
    ({"old_allow": []}, False), (None, False)], ids=["udp", "no socket table", "half a record", "no record"])
def test_a_kept_port_that_cannot_be_looked_up_counts_as_in_use(box, record, probe_fails):
    svc = box.svc()
    assert auto._kept_ports_in_use(svc, {"old_allow": [], "old_drop": [{"proto": "tcp", "port": 5000}]}) is False
    if probe_fails:
        svc._system = types.SimpleNamespace(etc_root=None, procfs=types.SimpleNamespace(tcp_listeners=lambda: []))   # what it answers then
    assert auto._kept_ports_in_use(svc, record) is True


def test_a_cleanup_never_ends_a_transition_it_did_not_look_at(box, monkeypatch):
    """The command applies again between the read of the record and the look at its ports."""
    box.console(9444)
    box.listen(8443)
    box.go()
    first = box.record()
    look = auto._kept_ports_in_use

    def meanwhile(svc, record):
        if record == first:
            box.console(9555)
            box.command()
        return look(svc, record)
    monkeypatch.setattr(auto, "_kept_ports_in_use", meanwhile)
    box.listen()
    box.go()
    assert list(box.asked[-1]) == ["cleanup", "until"] and box.snapshot()["transitional"]
    assert box.record() not in (None, first) and box.refusal() == ""           # the next look is for the new record
    box.go()
    assert not box.snapshot()["transitional"]


def test_while_off_a_cleanup_is_only_for_the_record_it_was_asked_for(box):
    """Two transitions with the same live rules: the hash of the rules would not tell them apart."""
    _kiss(box.svc(), {"kiss_host": "0.0.0.0", "kiss_port": "9001"})
    assert box.svc().firewall_configure(mode="compatibility").ok
    box.listen(9001, 9002)
    assert box.svc().firewall_configure(enabled=False).ok
    _kiss(box.svc(), {"kiss_port": "9002"})
    box.go()
    first, first_rules = box.record(), box.snapshot()["model_hash"]
    _kiss(box.svc(), {"kiss_port": "9003"})
    box.go()
    second = box.record()
    assert first != second and box.snapshot()["model_hash"] == first_rules
    assert auto.ask({"cleanup": fw.record_hash(first)}).startswith(fw.NOT_NOW[0])  # rule-10: the fixed text both sides tell a "not now" answer by
    assert box.record() == second
    assert auto.ask({"cleanup": fw.record_hash(second)}).split()[0] == "applied" and box.record() is None


def test_a_refused_cleanup_is_kept_for_that_transition_only(box):
    box.console(9444)
    box.listen(8443)
    box.go()
    box.listen()
    box.nft.refused = "table"                                                   # every rule set from here on
    for _ in range(3):
        box.go(background=True)
    assert len(box.asked) == 2 and WHY in box.refusal()
    assert _applied(box) and _gate(box.svc(), "meshtastic", "r2")[0]            # the settings are applied
    assert auto.refusal_note(box.svc(), box.status()) == ""                       # no start waits for a cleanup
    assert _line(box) == (f"Old openings or blocks are not removed automatically: {box.refusal()}. Run the cleanup "
                          "command on the Firewall page.")    # the apply command would keep them
    box.nft.refused = None
    box.go()
    assert not box.snapshot()["transitional"] and box.refusal() == ""


# --- what the page and the command say ----------------------------------------------------------------------

def _line(box):
    """The sentence; Home shows the command beside it exactly when the sentence asks for it."""
    said, command = auto.advice(box.svc(), box.status())
    assert command == (box.svc()._fw_apply_lines()[0] if "Run the apply command" in said else "") and said == box.svc().firewall_settings_view()["auto_line"]
    return said


def test_the_page_says_who_applies_a_change(quiet):
    """Without the socket the command comes first; with it LHPC applies, and a refusal is said with its reason."""
    quiet.go(background=True)
    assert _line(quiet).startswith("Run the apply command once")  # rule-10: the three cases differ in their first words
    with quiet.serving():
        assert _line(quiet) == "LHPC applies changes itself."
        quiet.save(open_ports=REFUSED)
        quiet.go()
        assert _line(quiet) == f"Not applied automatically: {quiet.refusal()}. Run the apply command." and quiet.refusal()
    with quiet.serving(lambda conn: conn.makefile("rb").read()):                # no answer is no refusal
        quiet.radios((R1, R2, R3))
        quiet.go()
        # that pass wrote the script: no word of the apply command
        assert _line(quiet) == "Not applied yet: LHPC asks for it in its next maintenance pass."


class _Home:
    """Home of a console started now, and its poll."""

    def __init__(self, box, web):
        self.client = web(service_factory=box.svc)

    def look(self):
        """(what the page shows of the firewall, the signature it carries)"""
        doc = parse(self.client.get("/").get_data(as_text=True))
        pills = [p.text.strip() for p in doc.find("span") if (p["title"] or "").startswith(("Managed firewall", "Foreign"))]
        advice = [m.text for m in doc.find("span", class_="muted") if "apply" in m.text or "old openings" in m.text]
        grid, = (d for d in doc.find("div") if d.has_attr("data-dash-sig"))
        return (" · ".join(pills), advice), grid["data-dash-sig"]

    def poll(self):
        return self.client.get("/api/dash-signature").get_json()["sig"]


def _receipt(box, **changed):
    with open(fw.RECEIPT_PATH) as f:
        box.write(fw.RECEIPT_PATH, {**json.load(f), **changed})


def _refused(box):
    box.save(open_ports=REFUSED)
    box.go(background=True)


HOME_LINK = "/stacks?open=firewall&fw=apply#firewall-apply"


@pytest.mark.parametrize("change, command, link", [
    (_refused, True, True),
    (_unverified, True, False),
    (lambda box: _receipt(box, integration_rev="0" * 64), True, False),
    (lambda box: box.write(fw.JOURNAL_DEST, {}), True, False),
    (lambda box: (box.save(open_ports=EXTRA), box.svc().firewall_render()), False, False),
], ids=["refused", "live rules gone", "the command is needed first", "apply at work", "LHPC applies it later"])
def test_home_links_to_the_apply_button_below_its_commands_where_a_press_can_help(quiet, web, change, command, link):
    with quiet.serving():
        client = _Home(quiet, web).client
        change(quiet)
        doc = parse(client.get("/").get_data(as_text=True))
        commands = [doc.by_id(c) for c in ("fw-apply", "ws-apply") if doc.present(c)]
        links = [a for a in doc.find("a") if a["href"] == HOME_LINK]
        assert auto.advice(quiet.svc(), quiet.status())[0] in doc.text      # the firewall's follow-up lines are there
        assert len(commands) == 2 * command and len(links) == link
        if link:
            assert links[0].index > commands[-1].index and links[0].text.startswith("Apply here:")
            page = parse(client.get(HOME_LINK).get_data(as_text=True))
            there = page.by_id("firewall-apply")
            assert there.has_attr("open") and page.within(there).find("form", action="/firewall/apply")


def test_home_reloads_when_the_transition_cleanup_is_done(quiet, web):
    """Seen on a box: Home kept "Transition cleanup pending" after a port change, for its poll knew no firewall."""
    with quiet.serving():
        home = _Home(quiet, web)
        quiet.console(9443)
        quiet.listen(8443)
        quiet.go()
        (pill, _advice), sig = home.look()
        assert "Transition cleanup pending" in pill and home.poll() == sig           # as rendered: no reload
        quiet.check()                                                               # the timer's: a new receipt
        quiet.go(background=True)
        assert home.poll() == sig
        quiet.listen()
        quiet.go(background=True)
        assert home.poll() != sig
        (pill, _advice), sig = home.look()
        assert pill.startswith("Active") and home.poll() == sig


@pytest.mark.parametrize("before, change", [
    (lambda box: None, lambda box: (box.save(open_ports=REFUSED), box.svc().firewall_render())),
    (lambda box: (box.save(open_ports=REFUSED), box.svc().firewall_render()), lambda box: box.go(background=True)),
    (lambda box: (box.save(open_ports=EXTRA), box.svc().firewall_render()), lambda box: box.go(background=True)),
    (lambda box: None, _unverified),
    (lambda box: None, lambda box: (setattr(box.nft, "late", -2.0 * fw.FRESH_WINDOW_S), box.check())),
    (lambda box: None, lambda box: box.write(fw.JOURNAL_DEST, {})),
    (lambda box: None, lambda box: _receipt(box, foreign_tables=["ip docker"])),
    (lambda box: None, lambda box: _receipt(box, integration_rev="0" * 64)),
    (lambda box: None, lambda box: setattr(box, "units", False)),
    (_refused, lambda box: os.unlink(fw.REQUEST_SOCKET)),
    (_refused, lambda box: _receipt(box, integration_rev=RELEASED)),
], ids=["saved, not asked for yet", "refused", "applied", "live rules gone", "last check too old", "apply at work",
        "foreign tables", "another helper", "not on at boot", "nobody to ask", "a released helper"])
def test_home_reloads_when_its_firewall_line_changes(quiet, web, before, change):
    with quiet.serving():
        home = _Home(quiet, web)
        before(quiet)
        shown, sig = home.look()
        assert home.poll() == sig
        change(quiet)
        assert home.poll() != sig and home.look()[0] != shown


# --- the helper of a released LHPC, and any other ---------------------------------------------------------------

def test_a_box_that_did_not_run_the_command_since_the_update_works_as_before(quiet, monkeypatch):
    monkeypatch.setattr(fh, "integration_rev", lambda: RELEASED)
    quiet.command()
    svc = quiet.svc()
    st = svc.firewall_status()
    assert (st["reason"], st["live_ok"], st["helper_stale"]) == ("active", True, False)
    assert svc.firewall_reapply_notice(st) is None and not svc.firewall_auto_ready()
    assert _gate(svc, "meshtastic", "r2")[0] and _boot(monkeypatch, svc)[1] is None        # the remote console stays
    quiet.radios((R1, R2, R3))
    ok, _msg, cmds = _gate(quiet.svc(), "meshtastic", "r3", render=True)
    assert not ok and f"lhpc firewall --script > /dev/null && sudo bash {quiet.root}/config/files/firewall/firewall-apply.sh" in cmds
    assert _gate(quiet.svc(), "meshtastic", "r2", render=True)[0]               # its rows are applied


def test_an_unknown_helper_is_not_trusted_and_not_asked(box, monkeypatch):
    with monkeypatch.context() as other:
        other.setattr(fh, "integration_rev", lambda: "0" * 64)
        box.command()
    svc = box.svc()
    st = svc.firewall_status()
    assert (st["reason"], st["live_ok"], st["helper_stale"]) == ("update-required", False, True)
    assert svc.firewall_reapply_notice(st) and _boot(monkeypatch, svc)[1] == "127.0.0.1"
    assert not _gate(box.svc(), "meshtastic", "r2", render=True)[0]
    box.radios((R1, R2, R3))
    box.go()
    assert box.asked == [] and not box.svc().firewall_auto_ready()


def test_an_incomplete_operation_is_said_with_the_command_and_when_to_run_it(box):
    """A journal beside every installed file: an operation is at work or was interrupted; the command comes with the
    condition under which to run it."""
    box.write(fw.JOURNAL_DEST, {})
    said = _line(box)
    assert "in progress or was interrupted" in said and "only if the operation has stopped" in said, said


@pytest.mark.parametrize("gone", ["HELPER_DEST", "JOURNAL_DEST", "RECEIPT_PATH"])
def test_an_incomplete_install_or_one_without_a_receipt_is_not_asked(box, gone):
    """A file the command installed is missing, an apply was interrupted (its journal is there) or no receipt of this
    boot exists: that is the command's to repair, the socket is left alone and nothing raises."""
    if gone == "JOURNAL_DEST":
        box.write(fw.JOURNAL_DEST, {})
    else:
        os.unlink(getattr(fw, gone))
    box.radios((R1, R2, R3))
    box.go()
    assert box.asked == [] and not box.svc().firewall_auto_ready()


# --- the Apply button of the Firewall page --------------------------------------------------------------------

BUTTON_PAGE = "/stacks/controller/menu/firewall-apply"
COMMANDS = {"fw-apply-cmd", "ws-apply-cmd"}


class _Button:
    """The page Firewall › Apply & commands of a console started now."""

    def __init__(self, box, web, csrf):
        self.client = web(service_factory=box.svc)
        self.sent = {"_csrf": csrf(self.client), "_slot": "slot-fw-apply"}     # then the form of the last look with one

    def page(self):
        r = self.client.get(BUTTON_PAGE)
        assert r.status_code == 200
        doc = parse(r.get_data(as_text=True))
        return doc.within(doc.by_id("firewall-apply"))

    def offered(self):
        page = self.page()
        assert all(page.by_id(c) for c in COMMANDS)                # the commands stay, with a button or without
        for found in page.find("form", action="/firewall/apply"):
            form = page.within(found)
            self.sent = {c["name"]: c["value"] for c in form.find("input") + form.find("button")}
            return True
        return False

    def press(self):
        """The result the next page shows: (it is a success, its text)."""
        r = self.client.post("/firewall/apply", data=self.sent)
        assert r.status_code == 302
        self.landed = r.headers["Location"].split("#")[0]
        doc = parse(self.client.get(r.headers["Location"]).get_data(as_text=True))
        shown, = doc.find("div", class_="panel-result")
        return "depnote-ok" in shown["class"].split(), shown.text


@pytest.fixture
def console(quiet, web, csrf):
    """`console()`: a console started now, on a box whose socket nobody serves yet."""
    return lambda: _Button(quiet, web, csrf)


def test_the_button_applies_what_was_saved_elsewhere_and_says_when_nothing_was_owed(console, quiet):
    quiet.radios((R1, R2, R3))
    with quiet.serving():
        button = console()
        assert button.offered() and not _applied(quiet) and quiet.asked == []           # a look asks for nothing
        ok, said = button.press()
        assert ok and "are applied and verified" in said and _applied(quiet) and len(quiet.asked) == 1
        assert button.landed == BUTTON_PAGE
        ok, said = button.press()
        assert ok and "were already applied and verified" in said and len(quiet.asked) == 1 and button.offered()


def test_the_button_asks_again_for_what_the_helper_refused_and_says_why(console, quiet):
    with quiet.serving():
        button = console()
        quiet.save(open_ports=REFUSED)
        quiet.go(background=True)
        assert button.offered()
        ok, said = button.press()
        assert not ok and WHY in said and len(quiet.asked) == 2 and not _applied(quiet)
        quiet.nft.refused = None
        ok, said = button.press()
        assert ok and WHY not in said and _applied(quiet)


def test_the_button_says_that_an_old_port_stays_open_while_it_is_in_use_and_removes_it_after(console, quiet):
    with quiet.serving():
        quiet.console(9443)
        quiet.listen(8443)
        button = console()
        for n, answer in enumerate(("are applied", "were already applied")):          # the second press: nothing to ask
            assert button.offered()
            ok, said = button.press()
            assert ok and answer in said and "still uses an old port" in said and quiet.record(), n
            assert auto.advice(quiet.svc(), quiet.status())[0] in said and len(quiet.asked) == 1
        quiet.listen()
        button = console()                                                      # it reads the sockets of now
        assert button.offered()
        ok, said = button.press()
        assert ok and "are removed" in said and "still uses" not in said
        assert "cleanup" in quiet.asked[1] and len(quiet.asked) == 2 and not quiet.record()


@contextlib.contextmanager
def _full_disk(box, patch, clock):
    def full(*args, **kwargs):
        raise OSError("no space left")
    os.unlink(box.root / "config/files/firewall/firewall-apply.sh")
    patch.setattr(sf, "_atomic_write_script", full)
    with box.serving():
        yield


@contextlib.contextmanager
def _pass_at_work(box, patch, clock):
    patch.setattr(auto, "time", types.SimpleNamespace(monotonic=clock.monotonic, sleep=clock.sleep))
    with box.serving(), open(box.root / "state" / "locks" / "firewall-auto.lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        yield


def _busy(box, patch, clock):
    def answer(conn):
        conn.makefile("rb").read()
        conn.sendall(f"{fh.NOT_NOW[0]}another firewall operation is running\n{fh.ANSWER_END}\n".encode())
    return box.serving(answer)


def _silent(box, patch, clock):
    return box.serving(lambda conn: conn.makefile("rb").read())


@pytest.mark.parametrize("stopped, reason", [
    (_full_disk, "no space left"), (_pass_at_work, "another pass"), (_busy, "another firewall operation"),
    (_silent, "no answer")], ids=["full disk", "pass at work", "helper busy", "no answer"])
def test_a_press_that_stops_early_says_why_this_time(console, quiet, monkeypatch, fake_clock, stopped, reason):
    """Not only what the helper refused before; the next press applies."""
    with quiet.serving():
        _asked_and_refused(quiet)
    quiet.nft.refused = None
    with monkeypatch.context() as patch, stopped(quiet, patch, fake_clock):
        button = console()
        assert button.offered() and quiet.refusal() == WHY
        ok, said = button.press()
        assert not ok and reason in said.lower() and not _applied(quiet)
    with quiet.serving():
        ok, said = button.press()
        assert ok and reason not in said.lower() and _applied(quiet)


@pytest.mark.parametrize("breaks", [
    _unverified, lambda box: box.write(fw.JOURNAL_DEST, {}), lambda box: os.unlink(fw.RECEIPT_PATH),
    lambda box: _unreadable(box),
], ids=["live rules not verified", "apply interrupted", "no receipt", "settings that do not read"])
def test_no_button_where_a_press_could_only_fail(console, quiet, breaks):
    """The page says why, and a press on a page opened before asks for nothing and says the same."""
    with quiet.serving():
        button = console()
        assert button.offered()
        breaks(quiet)
        why = auto.advice(quiet.svc(), quiet.status())[0]
        assert not button.offered() and why in button.page().text
        ok, said = button.press()
        assert not ok and why in said and quiet.asked == []
        assert button.landed == "/stacks"                     # its form is gone: the same section on the Apps page


def test_no_button_before_the_command_ran_once(console, quiet):
    quiet.radios((R1, R2, R3))
    button = console()
    assert not button.offered() and "Run the apply command once" in button.page().text           # no request socket
    ok, said = button.press()
    assert not ok and "Run the apply command once" in said and not _applied(quiet)


def test_the_button_needs_the_forms_token(console, quiet):
    quiet.radios((R1, R2, R3))
    with quiet.serving():
        button = console()
        assert button.client.post("/firewall/apply", data={}).status_code == 400
        assert quiet.asked == [] and not _applied(quiet)


# --- off ----------------------------------------------------------------------------------------------------

def test_off_blocks_nothing_and_says_so(box):
    svc = box.svc()
    dropped = next(e for e in svc.firewall_candidate()["endpoints"] if e["deny_default"])
    port = {"proto": "tcp", "family": "ipv4", "addr": "*", "port": dropped["port"]}
    assert svc.firewall_containment([port]) == "denied" and port_blocked(svc, port["port"])
    assert svc.firewall_configure(enabled=False).ok
    svc = box.svc()
    st = svc.firewall_status()
    assert (st["reason"], st["level"], st["config_ok"], st["live_ok"]) == ("off", "warn", True, True)
    assert box.snapshot()["model"]["chain"]["policy"] == "accept"
    assert svc.firewall_containment([port], st) == "unknown" and not fw.firewall_verified(st)
    assert not port_blocked(svc, port["port"])
    asked = len(box.asked)
    box.radios((R1, R2, R3))                                                   # off: a new port waits for nothing
    scopes = _scopes(box.svc(), "r3")
    assert scopes and box.svc()._fw_gate_decision(listeners=scopes) == "" and len(box.asked) == asked


@pytest.mark.parametrize("enabled,subnet,refused", [
    (False, "10.42.0.0/24", None), (True, "10.42.0.0/24", None),
    (False, "192.168.4.0/24", "ap-firewall-subnet-differs")], ids=["off", "on", "off, another subnet"])
def test_back_to_ap_while_off_saves_the_ap_rules_for_the_next_on(box, monkeypatch, enabled, subnet, refused):
    """Without them the AP works while off, and switching the firewall on cuts its clients off. With the firewall on they are
    saved and live before the AP may start."""
    monkeypatch.setattr(ControllerService, "_nmcli", lambda svc, argv, **kw: (0, "wlan0\nshared\n\n", ""))
    box.save(enabled=enabled, ap_enabled=False, ap_interface="wlan0", ap_cidr=subnet)
    box.go()
    assert _applied(box) and box.off() is not enabled
    gate = ap_network.ap_start_gate(box.svc())
    assert (gate and gate.data["reason"]) == refused
    box.save(enabled=True)
    box.go()
    assert _applied(box) and box.snapshot()["candidate"]["ap"]["enabled"] is (subnet == "10.42.0.0/24")


def _unreadable(box):
    """A stack's settings file the firewall cannot be built without."""
    bad = box.root / "config/stacks/kiss@r1.toml"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_text("kiss_port = \n")
    return bad


@pytest.mark.parametrize("why", ["no space left", "kiss@r1.toml"], ids=["disk full", "unreadable"])
@pytest.mark.parametrize("enabled", [False, True], ids=["off", "on"])
def test_back_to_ap_is_refused_when_the_ap_rules_cannot_be_saved(box, monkeypatch, enabled, why):
    """The AP rules are live but saved as switched off: the next apply would cut the AP's clients off."""
    ap, calls = {"ap_interface": "wlan0", "ap_cidr": "10.42.0.0/24"}, []

    def nmcli(svc, argv, **kw):
        calls.append(argv)
        if argv[-2:] == ["connection", "show"] and "UUID,NAME,TYPE,AUTOCONNECT,AUTOCONNECT-PRIORITY" in argv:
            return 0, f"U1:{ControllerService.AP_PROFILE}:802-11-wireless:yes:0\n", ""
        return 0, "wlan0\nshared\n10.42.0.1/24\n", ""

    def full(*args, **kwargs):
        raise OSError("no space left")
    for name, answer in (("_ap_profile", ControllerService.AP_PROFILE), ("_network_authorized", True), ("_net_hand_over", "busy")):
        monkeypatch.setattr(ControllerService, name, lambda svc, *args, answer=answer: answer)
    monkeypatch.setattr(ControllerService, "_nmcli", nmcli)
    box.save(enabled=True, ap_enabled=True, **ap)
    box.go()
    box.save(enabled=enabled)
    box.go()
    assert _applied(box) and box.off() is not enabled
    box.save(ap_enabled=False, **ap)
    with monkeypatch.context() as disk:
        if why == "no space left":
            disk.setattr(cfgmod, "save_firewall_config", full)
        else:
            bad = _unreadable(box)
        res = box.svc().network_ap_now(apply=True)
    assert not res.ok and res.data.get("reason") == "ap-rules-not-saved" and why in res.summary
    assert not [argv for argv in calls if "modify" in argv]                     # the profile is left as it was
    if why != "no space left":
        bad.unlink()
    assert "busy" in box.svc().network_ap_now(apply=True).summary               # saved: the switch goes on


@pytest.mark.parametrize("other", [{"ap_interface": "wlan1"}, {"ap_cidr": "192.168.4.0/24"}], ids=["interface", "subnet"])
def test_ap_rules_saved_for_another_access_point_are_saved_anew(box, other):
    box.save(**{"ap_enabled": True, "ap_interface": "wlan0", "ap_cidr": "10.42.0.0/24", **other})
    assert ap_network.ap_rules_follow(box.svc(), True, "wlan0", "10.42.0.0/24") is None
    saved = box.svc().config().firewall
    assert (saved.ap_enabled, saved.ap_interface, saved.ap_cidr) == (True, "wlan0", "10.42.0.0/24")


def test_the_ap_rules_go_off_with_their_access_point_and_are_applied(box):
    mine, other = ("wlan0", "10.42.0.0/24"), ("wlan1", "10.42.0.0/24")
    assert ap_network.ap_rules_follow(box.svc(), True, *mine) is None and box.svc()._fw_ap_live(*mine)
    assert ap_network.ap_rules_follow(box.svc(), False, *other) is None
    assert box.svc().config().firewall.ap_enabled and box.svc()._fw_ap_live(*mine)      # another one's stay
    assert ap_network.ap_rules_follow(box.svc(), False, *mine) is None
    assert not box.svc().config().firewall.ap_enabled
    assert _applied(box) and not box.svc()._fw_applied_candidate()["ap"]["enabled"]


@pytest.mark.parametrize("why", ["no space left", "kiss@r1.toml"], ids=["disk full", "unreadable"])
def test_ap_rules_that_cannot_go_off_are_named(box, monkeypatch, why):
    assert ap_network.ap_rules_follow(box.svc(), True, "wlan0", "10.42.0.0/24") is None

    def full(*args, **kwargs):
        raise OSError(why)
    if why == "no space left":
        monkeypatch.setattr(cfgmod, "save_firewall_config", full)
    else:
        _unreadable(box)
    res = ap_network.ap_rules_follow(box.svc(), False, "wlan0", "10.42.0.0/24")
    assert not res.ok and "still on" in res.summary and why in res.summary
    assert box.svc().config().firewall.ap_enabled


@pytest.mark.parametrize("other", ["refused", "unreadable"])
def test_back_to_ap_while_off_needs_no_save_when_its_rules_are_saved(box, monkeypatch, other):
    """The way back to the box's own Wi-Fi does not wait for other settings the firewall cannot take."""
    asked = []
    monkeypatch.setattr(ControllerService, "_nmcli",
                        lambda svc, argv, **kw: asked.append(argv) or (0, "wlan0\nshared\n10.42.0.1/24\n", ""))
    box.save(enabled=False, ap_enabled=True, ap_interface="wlan0", ap_cidr="10.42.0.0/24")
    box.go()
    assert _applied(box) and box.off()
    if other == "refused":
        game = {"name": "game", "port": "4600-4700", "proto": "tcp", "from": "home", "on": True}
        assert box.svc().firewall_configure(open_ports=[*_ssh("anywhere"), game]).ok
        box.radios((R1, R2, R3))
    else:
        _unreadable(box)
    assert box.status()["candidate"] is None
    saved = (box.paths.runtime_root / "config" / "local.toml").read_text()
    assert ap_network.ap_start_gate(box.svc()) is None                         # let go on
    assert (box.paths.runtime_root / "config" / "local.toml").read_text() == saved
    assert any("show" in argv for argv in asked) and not any("modify" in argv or "up" in argv for argv in asked)


def test_off_waits_for_its_apply_like_any_change(quiet):
    quiet.save(enabled=False)
    ok, _msg, cmds = _gate(quiet.svc(), "meshtastic", "r2")
    assert not ok and f"lhpc firewall --script > /dev/null && sudo bash {quiet.root}/config/files/firewall/firewall-apply.sh" in cmds
    assert quiet.status()["reason"] == "changes-pending" and "off" not in quiet.status()["line"].lower()


def test_the_command_of_a_save_applies_the_switch_it_saved(quiet):
    """Nobody at the socket: the printed script carries the settings, so it has to hold the new switch."""
    script = quiet.root / "config/files/firewall/firewall-apply.sh"
    for enabled in (False, True):
        for change in ({"enabled": enabled}, {"mode": "compatibility"}):        # another setting keeps the switch
            assert quiet.svc().firewall_configure(**change).ok
            assert ('"off":true' in script.read_text().replace(" ", "")) is not enabled


def test_switching_on_again_is_applied_before_a_start_goes_on(quiet):
    """Off is applied and "on" is saved: what the firewall lets in while off does not count for a start."""
    quiet.save(enabled=False)
    quiet.command()
    assert _gate(quiet.svc(), "meshtastic", "r2")[0]
    quiet.save(enabled=True)
    assert not _gate(quiet.svc(), "meshtastic", "r2")[0]


def test_still_off_is_said_only_while_the_check_confirms_it(box):
    box.save(enabled=False)
    box.go()
    box.save(enabled=True)
    assert "Still off" in box.status()["line"]
    box.nft.loaded = None
    box.check()
    assert box.status()["reason"] == "changes-pending" and "Still off" not in box.status()["line"]


def test_other_settings_saved_while_off_do_not_switch_it_on(box):
    assert box.svc().firewall_configure(enabled=False).ok and box.off()
    assert box.svc().firewall_configure(mode="compatibility").ok
    assert box.off() and box.svc().config().firewall.enabled is False
    assert box.svc().firewall_configure(recommended=True).ok
    assert _applied(box) and not box.off() and box.svc().config().firewall.enabled is True


@pytest.mark.parametrize("text, enabled, said", [
    ("", True, 0), ("enabled = false\n", False, 0), ("enabled = true\n", True, 0), ('enabled = "false"\n', True, 1),
    ("enabled = 0\n", True, 1)])
def test_only_a_real_false_switches_off(quiet, text, enabled, said):
    (quiet.root / "config" / "local.toml").write_text("[firewall]\n" + text)
    cfg = quiet.svc().config()
    assert cfg.firewall.enabled is enabled and sum("enabled" in d for d in cfg.diagnostics) == said


@pytest.mark.parametrize("how", ["syntax", "symlink", "table"])
@pytest.mark.parametrize("on", [True, False], ids=["limited", "closed"])
def test_the_rules_stay_while_the_settings_do_not_read(box, how, on):
    box.save(open_ports=[{**_ssh("192.168.178.7")[0], "on": on}])
    box.go()
    assert _applied(box)
    before, script, asked = box.snapshot(), _script(box), len(box.asked)
    repair = settings_fixture.spoil(box.root, how)
    box.go(background=True)
    box.go()
    assert len(box.asked) == asked and box.snapshot() == before and _script(box) == script
    st = box.status()
    assert st["candidate"] is None and settings_fixture.LINE in st["settings_error"]
    said, command = auto.advice(box.svc(), st)
    assert st["settings_error"] in said and command == ""
    let_go, why, _commands = _gate(box.svc(), "meshtastic", "r2", render=True)      # what it may open is unknown
    assert not let_go and st["settings_error"] in why and _script(box) == script
    repair()
    box.go(background=True)
    assert _applied(box) and len(box.asked) == asked and box.snapshot() == before


def test_no_firewall_setting_is_saved_over_settings_that_do_not_read(box, capsys, monkeypatch):
    assert box.svc().firewall_render().ok
    script = _script(box)
    settings_fixture.spoil(box.root)
    local = (box.root / "config" / "local.toml").read_bytes()
    monkeypatch.setattr(cli, "ControllerService", lambda *a, **k: box.svc())
    for command in (["--mode", "compatibility"], ["off"], ["--script"]):
        assert cli.main(["firewall", *command]) == 1
        out = capsys.readouterr()
        assert settings_fixture.LINE in out.err and "(at line " in out.err and "candidate" not in out.out
    assert box.asked == [] and _script(box) == script and (box.root / "config" / "local.toml").read_bytes() == local


def test_the_access_points_rules_count_as_live_after_an_automatic_apply(box):
    """The helper's accepted settings say so: the candidate file is the command's, and stays as it was."""
    with open(fw.CANDIDATE_DEST) as f:
        before = f.read()
    assert box.svc().firewall_configure(ap_enabled=True, ap_interface="wlan0", ap_cidr="10.42.0.0/24").ok
    assert box.svc()._fw_ap_live("wlan0", "10.42.0.0/24")
    with open(fw.CANDIDATE_DEST) as f:
        assert f.read() == before


# --- the plan of a start promises only what the start will do -----------------------------------------------------

def test_the_plan_of_a_start_refuses_what_the_saved_settings_do_not_allow(box):
    box.radios((R1, R2, R3))
    svc = box.svc()
    st = svc.firewall_status()
    scope = _scopes(svc, "r3")[0]
    assert svc._fw_start_would_apply(st, [scope])
    assert not svc._fw_start_would_apply(st, [{**scope, "port": 1}])            # no row for it, before and after
    assert not svc._fw_start_would_apply({**st, "candidate": None, "intent_hash": ""}, [scope])     # no settings to ask
    off = {**st, "candidate": {**st["candidate"], "off": True}}
    assert svc._fw_start_would_apply(off, [{**scope, "port": 1}])               # switched off: needs no row
    assert not svc._fw_start_would_apply({**st, "config_ok": True}, [scope])    # nothing would be asked for


def test_the_consoles_own_pass_ends_a_transition(box, monkeypatch):
    """The console's unit runs in a sandbox that shows root's files as nobody's: its pass reads the record there too."""
    box.console(9444)
    box.listen(8443)
    box.go()
    box.listen()
    monkeypatch.setattr(sf, "_owner_is_host_root", _REAL_OWNER)
    monkeypatch.setattr(sf, "_read_uid_map", lambda: [(os.getuid(), os.getuid(), 1)])
    monkeypatch.setattr(sf, "_overflow_uid", lambda: os.getuid())
    monkeypatch.setattr(sf, "_own_cgroup_text", lambda: "0::/user.slice/user@1000.service/app.slice/lhpc-web.service")
    assert _applied(box)
    box.go(background=True)
    assert not box.snapshot()["transitional"] and list(box.asked[-1]) == ["cleanup", "until"]


def test_the_line_says_why_lhpc_cannot_ask_for_invalid_saved_settings(box):
    """A new radio brings a port an open row covers: no pass asks. The form stays, so that the row can be taken out."""
    game = {"name": "game", "port": "4600-4700", "proto": "tcp", "from": "home", "on": True}
    assert box.svc().firewall_configure(open_ports=[*_ssh("anywhere"), game]).ok
    asked = len(box.asked)
    box.radios((R1, R2, R3))
    box.go(background=True)
    view = box.svc().firewall_settings_view()
    assert len(box.asked) == asked and view["built"] and view["endpoints"]
    assert "cannot build the rules from the saved settings: " in view["auto_line"]
    assert "covers deny-default endpoint 'meshtastic-r3.tcp-4403'" in view["auto_line"]
    assert box.svc().firewall_configure(open_ports=_ssh("anywhere")).ok
    assert _line(box) == "LHPC applies changes itself."
