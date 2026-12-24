"""MeshChat announces itself once at every start (the maintainer's 0.14.0 word "A").

LHPC writes nothing into MeshChat: MeshChat's own post-start step makes its Announce button's call,
`GET /api/v1/announce` (meshchat.py:1197-1200, answer {"message": "announcing"}), bounded as a whole by
ONE wall-clock deadline (a real-time interval timer in the script). The script tests run the script as
the post-start runner does, as its own process (the timer needs its main thread), each under a
subprocess timeout against a hang. The start-path tests run
`lhpc stack start meshchat@r2` through the CLI: the real service start, the real Lifecycle with a real
(sleeping) process for each launch, the real post-start scheduling and detached runner, against a fake
MeshChat on loopback that records the call. The service reads a copy of the shipped manifest in which
only the step's `--api` port (and, for the trickle case, its `--timeout`) is the fake's; the box reports
MeshChat's 8790 listener and the node's ready file. A failed announce is logged and never fails the start.
"""

import json
import socket
import subprocess
import sys
import threading
import time

import pytest

import repo_paths
import radios_fixture
from lhpc.adapters.cli import main as cli
from lhpc.core.lifecycle import Lifecycle
from lhpc.core.manifest import load_manifest
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem, Listener
from lhpc.core.services import ControllerService
from seams import seed_framing_driver

_SCRIPT = repo_paths.REPO / "lhpc" / "data" / "scripts" / "meshchat-announce.py"
_OK = b'{"message": "announcing"}'
SETTLE_S = 3.0                                       # the script's wait before its call (meshchat-announce.py SETTLE_S)


def _after_settle(seconds):
    """A --timeout value: `seconds` after the settle."""
    return f"{SETTLE_S + seconds:g}"


def _response(code=200, body=_OK, length=None, chunked=False):
    """MeshChat's answer as bytes, and where its header block ends."""
    if chunked:
        head = f"HTTP/1.1 {code} OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n".encode()
        return head + f"{len(body):x}\r\n".encode() + body + b"\r\n0\r\n\r\n", len(head)
    n = len(body) if length is None else length
    head = f"HTTP/1.1 {code} OK\r\nContent-Length: {n}\r\nConnection: close\r\n\r\n".encode()
    return head + body, len(head)


class FakeMeshChat:
    """MeshChat's announce route on a loopback socket; records every request path. `drip` sends the
    answer from `drip_from` on one byte every `drip` seconds: "status" (from the first byte),
    "headers" (after the status line), "body" (after the header block); `chunked` frames the body."""

    def __init__(self, code=200, body=_OK, length=None, chunked=False, drip=0.0, drip_from="body",
                 raw=None, stream=None):
        self.calls, self.at, self.called, self.stop = [], [], threading.Event(), threading.Event()
        self.stream = stream                           # "chunked" | "unframed" | "chunk-minus-1": 8 MB fast, then it stalls
        if stream == "chunked":
            raw = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
        elif stream == "chunk-minus-1":                # a chunk size of -1, then the bytes unframed
            raw = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n-1\r\n"
        elif stream == "trailers":                     # the last chunk, then trailer lines without end
            raw = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n0\r\n"
        elif stream == "unframed":
            raw = b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n"
        self.data, end_of_head = (raw, len(raw)) if raw is not None else _response(code, body, length, chunked)
        self.cut = {"status": 0, "headers": self.data.index(b"\r\n") + 2, "body": end_of_head}[drip_from] if drip else len(self.data)
        self.drip = drip
        self.srv = socket.socket()
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(8)
        self.srv.settimeout(0.2)
        self.api = f"127.0.0.1:{self.srv.getsockname()[1]}"
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while not self.stop.is_set():
            try:
                conn, _a = self.srv.accept()
            except (TimeoutError, OSError):
                continue
            threading.Thread(target=self._answer, args=(conn,), daemon=True).start()

    def _answer(self, conn):
        with conn:
            req = b""
            while b"\r\n\r\n" not in req:
                got = conn.recv(4096)
                if not got:
                    return
                req += got
            self.calls.append(req.split(b" ", 2)[1].decode())
            self.at.append(time.monotonic())               # wallclock: when the request arrived (the settle's proof)
            self.called.set()
            try:
                conn.sendall(self.data[:self.cut])
                if self.stream:                            # far over the 64 KB cap, then it stalls
                    piece = b"x" * 4096
                    for _ in range(2048):
                        conn.sendall(b"1000\r\n" + piece + b"\r\n" if self.stream == "chunked"
                                     else b"X-Pad: " + piece + b"\r\n" if self.stream == "trailers" else piece)
                    self.stop.wait()
                    return
                for i in range(self.cut, len(self.data)):  # one byte every `drip` seconds
                    if self.stop.wait(self.drip):
                        return
                    conn.sendall(self.data[i:i + 1])
            except OSError:
                return

    def close(self):
        self.stop.set()
        self.srv.close()


@pytest.fixture
def meshchat():
    made = []

    def make(**kw):
        made.append(FakeMeshChat(**kw))
        return made[-1]
    yield make
    for f in made:
        f.close()


@pytest.fixture
def alarm_kept():
    """An in-process `main()` leaves SIGALRM ignored and the real-time timer disarmed (G2-RETI NOTE2): the test's
    process gets both back as they were. The real setitimer is taken here, before a test fakes it."""
    import signal
    handler, timer, setitimer = signal.getsignal(signal.SIGALRM), signal.getitimer(signal.ITIMER_REAL), signal.setitimer
    yield
    signal.signal(signal.SIGALRM, handler)
    setitimer(signal.ITIMER_REAL, *timer)


def _script(api, timeout=_after_settle(5), env=None):
    """The script as the runner runs it: its own process. -> (rc, output). The 30 s subprocess timeout only guards
    against a hang; the time taken is not checked here, it holds the interpreter's start-up, which grows with the
    machine's load."""
    p = subprocess.run([sys.executable, str(_SCRIPT), "--api", api, "--timeout", timeout],
                       capture_output=True, text=True, timeout=30, env=env)
    return p.returncode, p.stdout + p.stderr


def _free_port():
    with socket.socket() as s:                       # bound, closed: nothing listens there
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# --- the script, as its own process ---

def test_the_announce_is_the_buttons_call_and_its_answer_is_checked(meshchat):
    fake = meshchat()
    rc, out = _script(fake.api)
    assert (rc, fake.calls) == (0, ["/api/v1/announce"]) and "announced" in out, out


@pytest.mark.wallclock("the settle is a real wait in the child: the request's arrival after the spawn is the property")
def test_the_call_waits_out_the_settle_after_the_start(meshchat):
    """RNS announces a just-registered destination itself, as a path response the node never airs; an announce of the
    same destination in that emission second is dropped. So the call comes SETTLE_S after the start, once."""
    fake = meshchat()
    t0 = time.monotonic()                            # wallclock: before the spawn
    rc, out = _script(fake.api)
    assert (rc, fake.calls) == (0, ["/api/v1/announce"]), out
    assert fake.at[0] - t0 >= SETTLE_S, fake.at[0] - t0


@pytest.mark.wallclock("the settle runs inside the one deadline: a deadline inside it ends the run, nothing sent")
def test_a_deadline_inside_the_settle_ends_the_run_and_sends_nothing(meshchat):
    fake = meshchat()
    rc, out = _script(fake.api, timeout="1")
    assert rc == 1 and "announce timed out" in out, out
    assert not fake.called.wait(1), fake.calls        # the process has ended: no call, none in flight


@pytest.mark.parametrize("kw,why", [
    pytest.param({"code": 500, "body": b"{}"}, "HTTP 500", id="http-500"),
    pytest.param({"body": b"<html>"}, "not JSON", id="not-json"),
    pytest.param({"body": b'{"message": "nope"}'}, "did not confirm", id="wrong-answer"),
    pytest.param({"length": 200}, "IncompleteRead", id="body-cut-short"),      # the body ends before its length
    pytest.param({"length": 70000}, "larger than 65536 bytes", id="body-too-large"),
])
def test_an_announce_it_cannot_confirm_fails_by_name(meshchat, kw, why):
    rc, out = _script(meshchat(**kw).api)
    assert rc == 1 and why in out and "not announced" in out, out


@pytest.mark.wallclock("the bound is the script's real deadline")
def test_a_meshchat_that_never_listens_ends_by_the_deadline():
    """Only a refused connect is retried, until the one deadline."""
    rc, out = _script(f"127.0.0.1:{_free_port()}", timeout=_after_settle(1))
    assert rc == 1 and "announce timed out" in out, out


def test_an_error_other_than_refused_is_not_retried():
    """A MeshChat that accepts and drops the connection is not "not listening yet": the failure names the
    call, not the deadline a retry would run into."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)

    def drop():
        conn, _a = srv.accept()
        conn.close()
    t = threading.Thread(target=drop, daemon=True)
    t.start()
    try:
        rc, out = _script(f"127.0.0.1:{srv.getsockname()[1]}", timeout=_after_settle(10))
    finally:
        t.join(5)
        srv.close()
    assert not t.is_alive(), "the script never connected"
    assert rc == 1 and "GET /api/v1/announce" in out, out


@pytest.mark.wallclock("a stalled server: the bound is the script's real deadline")
def test_a_meshchat_that_accepts_and_never_answers_ends_by_the_deadline():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)                                      # accepted by the kernel; nobody ever reads
    try:
        rc, out = _script(f"127.0.0.1:{srv.getsockname()[1]}", timeout=_after_settle(1))
        srv.settimeout(0)
        conn, _a = srv.accept()                        # the script's connect, queued by the kernel
        conn.close()
    finally:
        srv.close()
    assert rc == 1 and "announce timed out" in out, out


@pytest.mark.wallclock("a trickling answer: the bound is the script's real deadline")
@pytest.mark.parametrize("kw", [
    pytest.param({"drip_from": "status"}, id="status-line"),
    pytest.param({"drip_from": "headers"}, id="headers"),
    pytest.param({"drip_from": "body"}, id="body"),
    pytest.param({"drip_from": "body", "chunked": True}, id="chunked"),
])
def test_an_answer_that_trickles_in_ends_by_the_deadline(meshchat, kw):
    """One byte every 0.3 s from the status line, the headers, the body or the chunk framing on:
    every read completes in time, only the one deadline ends it — 1 s after the settle (code re-rounds 1, 2)."""
    fake = meshchat(drip=0.3, **kw)
    rc, out = _script(fake.api, timeout=_after_settle(1))
    assert fake.calls == ["/api/v1/announce"], "the trickle was never reached"
    assert rc == 1 and "announce timed out" in out, out


@pytest.mark.parametrize("stream", ["chunked", "unframed"])
def test_an_answer_without_a_declared_length_is_capped_by_the_bytes_read(meshchat, stream):
    """Chunked, or no Content-Length at all, streaming far past 64 KB: refused once more than 64 KB
    has arrived — not read on until the deadline (code re-round 3, B1)."""
    fake = meshchat(stream=stream)
    rc, out = _script(fake.api, timeout=_after_settle(10))
    assert fake.calls == ["/api/v1/announce"], fake.calls
    assert rc == 1 and "larger than 65536 bytes" in out, out


@pytest.mark.parametrize("kw", [
    pytest.param({"stream": "chunk-minus-1"}, id="minus-1-then-8-MB"),
    pytest.param({"stream": "trailers"}, id="trailer-lines-without-end"),
    pytest.param({"raw": b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n-2\r\nxx\r\n0\r\n\r\n"},
                 id="minus-2"),
])
def test_malformed_chunk_framing_is_refused_before_any_unbounded_read(meshchat, kw):
    """G2-FINAL1A B (chunk framing): a chunk size of -1 made http.client read to the end of the stream below the
    64 KB read (`fp.read(-1)`): the 8 MB were read on until the deadline. Now every read below the chunk decoding
    is bounded and a negative one is the named failure, at once (-2 was a bare ValueError, G2-GROUP11 r3 B2)."""
    fake = meshchat(**kw)
    rc, out = _script(fake.api, timeout=_after_settle(10))
    # An http.client that checks the chunk size itself (cpython `_is_legal_chunk_size`) refuses it as IncompleteRead.
    want = ("larger than 65536 bytes",) if kw.get("stream") == "trailers" else ("malformed chunk framing", "IncompleteRead")
    assert fake.calls == ["/api/v1/announce"], fake.calls
    assert rc == 1 and any(w in out for w in want), out
    assert "Traceback" not in out and "read length must" not in out.lower(), out


def _full_pipe():
    """A pipe whose write end is full and blocking, its read end never read: (read fd, write fd)."""
    import fcntl
    import os
    r, w = os.pipe()
    flags = fcntl.fcntl(w, fcntl.F_GETFL)
    fcntl.fcntl(w, fcntl.F_SETFL, flags | os.O_NONBLOCK)
    try:
        while True:
            os.write(w, b"x" * 65536)
    except BlockingIOError:
        pass
    fcntl.fcntl(w, fcntl.F_SETFL, flags)              # blocking again: the child's write would wait
    return r, w


def _closed_pipe():
    """A pipe whose read end is closed: a write raises BrokenPipeError (Python ignores SIGPIPE). -> (None, write fd)."""
    import os
    r, w = os.pipe()
    os.close(r)
    return None, w


@pytest.mark.wallclock("the script's own deadline and report bound are real timers in a child; a 10 s kill ends a held one")
@pytest.mark.parametrize("out, err, ok", [
    pytest.param("devnull", "full", False, id="failure-on-full-stderr"),
    pytest.param("full", "devnull", True, id="success-on-full-stdout"),
    pytest.param("devnull", "closed", False, id="failure-on-closed-stderr"),
    pytest.param("closed", "devnull", True, id="success-on-closed-stdout"),
    pytest.param("closed", "full", True, id="success-on-closed-stdout-and-full-stderr"),
])
def test_the_final_line_never_holds_the_process_past_its_bound(meshchat, out, err, ok):
    """G2-FINAL1A B (output after the deadline): the report is written after the timer is disarmed, so a full
    blocking pipe (stderr for a failure, stdout for a success, also at the interpreter's exit flush) held the
    process with no bound; a closed reader raised BrokenPipeError, a traceback that a full stderr held again
    (second read of the fix). Now the line is expendable: the process ends by its own bound with its exit code."""
    import os
    api = meshchat().api if ok else f"127.0.0.1:{_free_port()}"
    made = {k: (_full_pipe() if v == "full" else _closed_pipe()) for k, v in (("out", out), ("err", err)) if v != "devnull"}
    fd = {k: made[k][1] if k in made else subprocess.DEVNULL for k in ("out", "err")}
    p = subprocess.Popen([sys.executable, str(_SCRIPT), "--api", api, "--timeout", _after_settle(1)], stdout=fd["out"], stderr=fd["err"])
    for r, w in made.values():
        os.close(w)
    try:
        rc = p.wait(timeout=10)                       # wallclock: a bound on the child, never paces
    except subprocess.TimeoutExpired:
        p.kill()
        p.wait()
        rc = None
    finally:
        for r, _w in made.values():
            if r is not None:
                os.close(r)
    assert rc == (0 if ok else 1), rc


@pytest.mark.parametrize("failure, rc", [(None, 0), (OSError("refused"), 1)], ids=["announced", "failed"])
def test_the_run_and_its_final_line_each_have_their_own_bound(monkeypatch, alarm_kept, failure, rc):
    """Past its start-up a run is bounded by the two timers it arms: --timeout around the announce, 1 s around the
    final line. In process with a recorded timer, so the machine's load has no part in it."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("meshchat_announce_inproc4", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    steps = []

    def announce(api):
        steps.append("announce")
        if failure:
            raise failure
    monkeypatch.setattr(mod, "announce", announce)
    monkeypatch.setattr(mod.signal, "setitimer", lambda which, seconds: steps.append(seconds))
    monkeypatch.setattr(mod, "print", lambda *_a, **_kw: steps.append("line"), raising=False)
    assert mod.main(["--api", "127.0.0.1:1", "--timeout", "5"]) == rc
    assert steps == [5, "announce", 0, 1, "line", 0], steps


def test_the_settle_the_call_and_its_answer_run_under_the_timer_armed_before_them(meshchat, monkeypatch, alarm_kept):
    """The real announce, in process with a recorded timer: between the arming for the run and its disarming
    nothing sets the timer again, so a stalled call gets no second deadline after the settle."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("meshchat_announce_inproc5", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    fake, timers = meshchat(), []
    monkeypatch.setattr(mod, "SETTLE_S", 0)           # the order is the property, not the wait
    monkeypatch.setattr(mod.signal, "setitimer", lambda which, seconds: timers.append((seconds, len(fake.calls))))
    assert mod.main(["--api", fake.api, "--timeout", "5"]) == 0
    assert timers == [(5, 0), (0, 1), (1, 1), (0, 1)], timers     # (seconds, calls MeshChat had by then)


def test_a_redirect_is_refused_and_never_followed(meshchat):
    """The call is direct: a 302 to another address is the named failure; that address is never
    contacted (code re-round 3, B2)."""
    elsewhere = meshchat()
    to = f"http://{elsewhere.api}/api/v1/announce"
    fake = meshchat(raw=f"HTTP/1.1 302 Found\r\nLocation: {to}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode())
    rc, out = _script(fake.api)
    assert rc == 1 and "HTTP 302" in out, out
    assert fake.calls == ["/api/v1/announce"] and elsewhere.calls == []


def test_a_proxy_in_the_environment_is_not_used(meshchat):
    """The call is direct: with http_proxy / HTTP_PROXY set (no no_proxy), MeshChat on loopback
    gets the call and the proxy gets nothing (code re-round 3, B2)."""
    import os
    proxy, fake = meshchat(), meshchat()
    env = {k: v for k, v in os.environ.items() if k.lower() not in ("no_proxy", "http_proxy")}
    env.update(http_proxy=f"http://{proxy.api}", HTTP_PROXY=f"http://{proxy.api}")
    rc, out = _script(fake.api, env=env)
    assert rc == 0 and "announced" in out, out
    assert fake.calls == ["/api/v1/announce"] and proxy.calls == []


def test_a_tiny_deadline_ends_as_the_named_failure_never_a_traceback():
    """An alarm that fires at any moment, even right after the timer is armed, is the named failure
    (code re-round 3, note 1). Ten tries, each on a port nothing listens on."""
    for _ in range(10):
        rc, out = _script(f"127.0.0.1:{_free_port()}", timeout="0.000001")
        assert rc == 1 and "Traceback" not in out and "not announced" in out, out


def test_an_alarm_pending_at_the_disarm_never_turns_a_success_into_a_failure(monkeypatch, alarm_kept):
    """In process, deterministic (SR delta note 1): the timer's disarm is faked to deliver a real
    SIGALRM at that very moment — the alarm "pending after cleanup". Cleanup ignores SIGALRM before it
    disarms, so a confirmed announce stays a success (rc 0). Without that order the alarm becomes
    "announce timed out" after the announce went out."""
    import importlib.util
    import signal
    spec = importlib.util.spec_from_file_location("meshchat_announce_inproc", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "announce", lambda api: None)               # the announce went out
    real = signal.setitimer

    def setitimer(which, seconds, *rest):
        if seconds == 0:
            signal.raise_signal(signal.SIGALRM)                          # the alarm lands at the disarm
        return real(which, 0)                                            # never a real timer here
    monkeypatch.setattr(mod.signal, "setitimer", setitimer)
    assert mod.main(["--api", "127.0.0.1:1", "--timeout", "5"]) == 0


def test_an_alarm_at_the_arm_is_the_named_failure(monkeypatch, capsys, alarm_kept):
    """Its sibling: the arm itself is faked to deliver SIGALRM at once. The timer is armed inside the
    protected region, so main returns the named failure (rc 1) — nothing escapes (SR delta note)."""
    import importlib.util
    import signal
    spec = importlib.util.spec_from_file_location("meshchat_announce_inproc2", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    real = signal.setitimer

    def setitimer(which, seconds, *rest):
        real(which, 0)                                                   # never a real timer here
        if seconds == 5:                                                 # the run's arm (--timeout 5), not the report's
            signal.raise_signal(signal.SIGALRM)                          # the alarm lands at the arm
    monkeypatch.setattr(mod, "announce", lambda api: pytest.fail("the arm raised nothing"))
    monkeypatch.setattr(mod.signal, "setitimer", setitimer)
    assert mod.main(["--api", "127.0.0.1:1", "--timeout", "5"]) == 1
    assert "not announced — announce timed out" in capsys.readouterr().err


@pytest.mark.parametrize("kw", [
    pytest.param({"body": b'{"message": "unexpected", "token": "CANARY_SECRET"}'}, id="answer-values"),
    pytest.param({"raw": b"HTTP/1.1 CANARY_SECRET\r\n\r\n"}, id="status-line"),
    pytest.param({"code": 500, "body": b'{"error": "CANARY_SECRET"}'}, id="error-body"),
])
def test_a_failed_announce_never_logs_meshchats_answer(meshchat, kw):
    """G2-GROUP11 note: the post-start log gets a fixed message plus at most an exception type or the
    HTTP status — never a value from the answer, nor an exception's text that carries it."""
    rc, out = _script(meshchat(**kw).api)
    assert rc == 1 and "not announced" in out, out
    assert "CANARY" not in out, out


_CHUNKED_HEAD = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n"


@pytest.mark.parametrize("raw, kind, text", [
    pytest.param(b"HTTP/1.1 200 OK\r\nContent-Length: 20000\r\nConnection: close\r\n\r\n" + b"[" * 10000 + b"]" * 10000,
                 "", "recursion depth", id="nested-json"),
])
def test_a_parser_failure_outside_the_named_ones_logs_its_type_only(meshchat, raw, kind, text):
    """G2-GROUP11 round 3 B2: a parser failure no named except covers (a negative chunk size, JSON
    nested past the recursion limit) ends as the fixed message plus the exception type — never the
    exception's text, never a traceback. The nested JSON raises RecursionError up to Python 3.13; 3.14
    parses it (a list: "did not confirm"), so its kind is not asserted; the boundary test below is."""
    rc, out = _script(meshchat(raw=raw).api)
    assert rc == 1 and "not announced — GET /api/v1/announce: " + kind in out, out
    assert "Traceback" not in out and text not in out.lower(), out


@pytest.mark.parametrize("exc", [RecursionError("maximum recursion depth exceeded CANARY_SECRET"),
                                 KeyError("CANARY_SECRET")], ids=["recursion", "any-type"])
def test_any_other_exception_ends_as_the_fixed_message_and_its_type(monkeypatch, capsys, exc, alarm_kept):
    """The B2 boundary itself, on any Python: an exception none of the named excepts covers, its text
    carrying a canary, ends as rc 1 with the fixed message and the type name only. KeyError stands for
    any type outside the two seen (ValueError, RecursionError), so the boundary is `Exception`."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("meshchat_announce_inproc3", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    def deep(api):
        raise exc
    monkeypatch.setattr(mod, "announce", deep)
    assert mod.main(["--api", "127.0.0.1:1", "--timeout", "5"]) == 1
    err = capsys.readouterr().err
    assert err == "meshchat-announce: not announced — GET /api/v1/announce: " + type(exc).__name__ + "\n", err


def test_a_chunked_answer_in_time_is_read_whole(meshchat):
    rc, out = _script(meshchat(chunked=True).api)
    assert rc == 0 and "announced" in out, out


def test_a_timeout_of_zero_is_refused():
    rc, out = _script("127.0.0.1:1", timeout="0")
    assert rc == 2 and "--timeout must be > 0" in out


# --- the real manifest step through the real post-start runner ---

def _meshchat():
    stack = next(s for s in load_manifest() if s.id == "reticulum")
    return stack, stack.component("meshchat")


def test_the_manifest_announces_meshchat_once_per_start_as_an_optional_step():
    _stack, comp = _meshchat()
    (step,) = comp.post_steps
    assert step["kind"] == "exec" and step["label"] == "announce" and not step.get("required")
    assert step["argv"] == ["{controller_python}", "{asset}/scripts/meshchat-announce.py",
                            "--api", "127.0.0.1:8790", "--timeout", "60"]     # MeshChat's fixed loopback port


_SHIPPED = repo_paths.REPO / "lhpc" / "data" / "manifest.example.toml"
_API = '"--api", "127.0.0.1:8790", "--timeout", "60"'


@pytest.fixture
def box(tmp_path, monkeypatch, capsys):
    """A built box with a hardware list (Reticulum on r2) whose `lhpc` runs the real start path;
    each launch is a real detached `sleep` (ownable), the node's ready file and MeshChat's listener
    are what the box reports. `start(fake)` -> (rc, out, svc)."""
    spawned = []

    def spawn(argv, log, cwd=None, env=None):
        open(str(log), "a").close()
        spawned.append(subprocess.Popen(["sleep", "120"], start_new_session=True,   # wallclock: a live launch, ended after the test; never paces
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        return spawned[-1].pid

    def start(fake, *argv, step_timeout="60"):
        man = _SHIPPED.read_text()                       # the step itself is pinned by the manifest test
        api = _API.replace("127.0.0.1:8790", fake.api).replace('"--timeout", "60"', f'"--timeout", "{step_timeout}"')
        (tmp_path / "manifest.toml").write_text(man.replace(_API, api))
        radios_fixture.write(tmp_path, (radios_fixture.R1, radios_fixture.R2_868))
        radios_fixture.reticulum_backend(tmp_path, ["r1", "r2"])       # the direct-SPI node (B1): no daemon here
        seed_framing_driver(tmp_path)
        for name, value in (("hardware_configured", lambda self: True), ("radio_bands", lambda self: ["433", "868"]),
                            ("is_built", lambda self, c: True), ("_build_complete", lambda self, c: True),
                            ("_source_present", lambda self, c: True)):
            monkeypatch.setattr(ControllerService, name, value)
        monkeypatch.setattr(Lifecycle, "missing_requirements", lambda self, comp: [])   # the PC has no SPI
        system = FakeSystem(listeners=[Listener(family="ipv4", ip="127.0.0.1", port=8790, inode=1)],
                            paths={str(tmp_path / "state" / "reticulum" / "ready")}).system
        svc = ControllerService(system=system, paths=Paths(runtime_root=tmp_path), manifest_path=tmp_path / "manifest.toml")
        monkeypatch.setattr(ControllerService, "_lifecycle",
                            lambda self: Lifecycle(self._paths, self.stacks(), self.config(), self._system, spawn=spawn))
        monkeypatch.setattr(cli, "ControllerService", lambda *a, **k: svc)
        rc = cli.main(["stack", "start", "meshchat@r2", "--yes", *argv])
        got = capsys.readouterr()
        return rc, got.out + got.err, svc

    yield start
    for p in spawned:
        p.terminate()
        p.wait()


def _runner_result(svc, deadline_s=30.0):
    """MeshChat's post-start runner's own result, once it has ended (bounded; no fixed sleep)."""
    life = svc._lifecycle()
    (rec,) = life.owned_records("meshchat", role="post")
    tick = threading.Event()
    for _ in range(int(deadline_s / 0.05)):
        if life._proc_ceased(rec["pid"]):
            break
        tick.wait(0.05)
    return json.loads(open(rec["result_path"]).read())["steps"]


@pytest.mark.needs_session
def test_a_meshchat_start_sends_exactly_one_announce(meshchat, box):
    fake = meshchat()
    rc, out, svc = box(fake)
    assert rc == 0, out
    assert "[verified] meshchat" in out and "optional post-start scheduled" in out, out
    assert fake.called.wait(30), "the start's runner never called MeshChat"
    (step,) = _runner_result(svc)
    assert (step["label"], step["outcome"], step["rc"]) == ("announce", "ok", 0)
    assert fake.calls == ["/api/v1/announce"], "one announce per start"


@pytest.mark.needs_session
def test_a_failed_announce_is_logged_and_never_fails_the_start(meshchat, box):
    fake = meshchat(code=500, body=b"{}")
    rc, out, svc = box(fake)
    assert rc == 0, out
    assert fake.called.wait(30)
    (step,) = _runner_result(svc)
    assert (step["label"], step["outcome"], step["rc"]) == ("announce", "failed", 1)


@pytest.mark.needs_session
@pytest.mark.wallclock("a trickling answer through the real runner: its bound is the step's real deadline")
def test_a_trickling_meshchat_ends_the_step_by_its_bound_and_the_start_stands(meshchat, box):
    """The re-rounds' case through `lhpc stack start`: MeshChat sends its headers one byte every 0.3 s;
    the step (its --timeout SETTLE_S + 2 s in the copied manifest) ends `failed` rc 1 by its bound, "announce timed
    out" is in the post-start log, and the start exits 0."""
    fake = meshchat(drip=0.3, drip_from="headers")
    rc, out, svc = box(fake, step_timeout=_after_settle(2))
    assert rc == 0, out
    assert fake.called.wait(30)
    (step,) = _runner_result(svc, deadline_s=20.0)
    assert (step["label"], step["outcome"], step["rc"]) == ("announce", "failed", 1)
    assert step["elapsed_s"] < SETTLE_S + 6.0, step
    (rec,) = svc._lifecycle().owned_records("meshchat", role="post")
    assert "not announced — announce timed out" in open(rec["log_path"]).read()
