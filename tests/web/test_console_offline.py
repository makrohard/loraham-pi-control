"""The console on a box without internet or DNS: a page that reads the binary index (the Update/Install
confirmation, Check for updates) makes ONE try and answers with "could not read …" instead of waiting out the
download retries on its request thread; the confirmed update itself and the CLI keep the retries. A page's git and
curl calls keep to its network budget, and a gpsd host name that does not resolve holds no page.

The network doors are stubbed (`_open_stream` fails like a box without DNS, a fake runner whose network never
answers, a resolver that hangs); no request leaves the process."""
from __future__ import annotations

import html
import http.client
import re
import socket
import threading
import urllib.error
import urllib.parse
from contextlib import contextmanager
from dataclasses import dataclass, field

import pytest

from lhpc.core import binary_install as bi
from lhpc.core import source_registry, stable_lane
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import CommandResult, FakeSystem
from lhpc.core.services import ControllerService

_REAL_HTTP_GET = bi._http_get          # the conftest's autouse guard replaces it per test; these tests want the real one
_SCHEDULE = [0, 5, 15, 45, 120]        # P1's retry waits, kept by everything but a page


def _no_dns(url, timeout):
    raise urllib.error.URLError(socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution"))


@pytest.fixture
def offline_box(tmp_path, monkeypatch, binary_receipt):
    """`offline_box(stack)`: a box with `stack` installed from its binary artifact and no name resolution; the
    planned retry waits are recorded in `.waits` (they pass no time), each try's URL in `.tries`; returns its Paths."""
    monkeypatch.setattr(ControllerService, "binary_target", lambda self: "aarch64-trixie")
    monkeypatch.setattr(bi, "require_zstd", lambda: None)
    monkeypatch.setattr(bi, "_http_get", _REAL_HTTP_GET)
    tries = []
    monkeypatch.setattr(bi, "_open_stream", lambda url, timeout: (tries.append(url), _no_dns(url, timeout)))
    waits = []
    monkeypatch.setattr(bi.time, "sleep", waits.append)

    def make(stack):
        paths = Paths(runtime_root=tmp_path)
        binary_receipt(ControllerService(system=FakeSystem().system, paths=paths), stack)
        make.waits = waits
        make.tries = tries
        return paths
    return make


def _update(client, csrf, **extra):
    return client.post("/action", data={"_csrf": csrf(client), "op": "update", "target": "meshtastic",
                                        "source": "binary", **extra})


def test_the_update_confirmation_offline_makes_one_try_and_says_it_could_not_read(web, csrf, offline_box):
    resp = _update(web(paths=offline_box("meshtastic")), csrf)
    assert resp.status_code == 200
    assert offline_box.waits == [], f"the request thread waited {sum(offline_box.waits):.0f} s: {offline_box.waits}"
    text = resp.get_data(as_text=True)
    assert "could not read" in text and "does not wait for retries" in text


def test_check_for_updates_of_a_binary_stack_offline_waits_out_no_retries(web, csrf, offline_box):
    client = web(paths=offline_box("daemon"))
    resp = client.post("/source-check/daemon", data={"_csrf": csrf(client)}, follow_redirects=True)
    assert resp.status_code == 200 and "source(s) could not be checked for" in resp.get_data(as_text=True)
    assert offline_box.tries, "the check made no try to read the binary index"
    assert offline_box.waits == [], f"the request thread waited {sum(offline_box.waits):.0f} s: {offline_box.waits}"


def test_a_confirmed_update_offline_keeps_its_retries(web, csrf, offline_box):
    _update(web(paths=offline_box("meshtastic")), csrf, confirmed="yes")
    assert offline_box.waits == _SCHEDULE


def test_the_cli_update_offline_keeps_its_retries(offline_box, monkeypatch):
    import lhpc.adapters.cli.main as cli
    paths = offline_box("meshtastic")
    monkeypatch.setattr(cli, "ControllerService",
                        lambda *a, **k: ControllerService(system=FakeSystem().system, paths=paths))
    cli.main(["update", "meshtastic", "--source", "binary", "--yes"])
    assert offline_box.waits == _SCHEDULE


def test_a_page_request_leaves_its_thread_unmarked(web, offline_box):
    from lhpc.core import netbudget
    client = web(paths=offline_box("meshtastic"))          # the test client serves on this thread
    assert client.get("/").status_code == 200
    assert not netbudget.fail_fast()


class _UnixHTTP(http.client.HTTPConnection):
    def __init__(self, path, timeout):
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._path)


def _get(sock, path, cookie="", timeout=10.0):
    c = _UnixHTTP(sock, timeout)
    c.request("GET", path, headers={"Cookie": cookie} if cookie else {})
    r = c.getresponse()
    return r.status, r.getheader("Set-Cookie", ""), r.read().decode()


@contextmanager
def _served(app, sock, threads):
    """A real Waitress server on a unix socket, served by a loop thread. On exit it stops the worker threads, then
    closes every socket on the loop's OWN thread (closing them from the test thread races the loop's select(): EBADF
    there, reported on another test) and waits for the loop to end. The queued close waits on `gate` until our
    trigger write is done: a worker's pending wake-up can run it in between, and our write then hits a closed fd."""
    from waitress import wasyncore
    from waitress.server import create_server
    server = create_server(app, unix_socket=sock, unix_socket_perms="600", threads=threads)
    loop = threading.Thread(target=server.run, daemon=True)
    loop.start()
    try:
        yield
    finally:
        server.task_dispatcher.shutdown()
        gate = threading.Lock()

        def close():
            with gate:
                wasyncore.close_all(server._map)

        with gate:
            server.trigger.pull_trigger(close)
        loop.join(10)
    assert not loop.is_alive(), "the server loop did not end"


@pytest.mark.wallclock("a page request against a real Waitress server is bounded by a socket timeout")
def test_two_update_clicks_offline_leave_the_dashboard_served(offline_box, short_tmp_path, monkeypatch):
    """The console serves with a fixed worker pool (app.py `_waitress_serve(..., threads=8)`); here 2 workers. Two
    Update clicks on the offline box answer without a retry wait, and the dashboard is served after them."""
    from lhpc.adapters.web.app import create_app
    release, entered = threading.Event(), []

    def held_sleep(_s):                         # a retry wait on a request thread: held until the test ends
        entered.append(threading.current_thread().name)
        release.wait(60)
    monkeypatch.setattr(bi.time, "sleep", held_sleep)
    paths = offline_box("meshtastic")
    app = create_app(service_factory=lambda: ControllerService(system=FakeSystem().system, paths=paths))
    sock = str(short_tmp_path / "w.sock")
    clicks = []
    with _served(app, sock, threads=2):
        try:
            _st, cookie, body = _get(sock, "/stacks")
            cookie = cookie.split(";", 1)[0]
            token = re.search(r'name="_csrf" value="([^"]+)"', body).group(1)
            form = urllib.parse.urlencode({"_csrf": token, "op": "update", "target": "meshtastic", "source": "binary"})

            replies = []

            def click():
                c = _UnixHTTP(sock, 70)
                c.request("POST", "/action", body=form, headers={
                    "Cookie": cookie, "Content-Type": "application/x-www-form-urlencoded"})
                r = c.getresponse()
                replies.append((r.status, r.read().decode()))
            clicks = [threading.Thread(target=click, daemon=True) for _ in range(2)]
            for t in clicks:
                t.start()
            for t in clicks:
                t.join(10)                          # the clicks' own replies end the wait (bounded)
            assert (entered, [t.is_alive() for t in clicks]) == ([], [False, False]), "a click waits in a retry"
            assert [st for st, _ in replies] == [200, 200], "each click gets its confirmation page"
            assert all("could not read" in b for _, b in replies), "each confirmation names the refused read"
            assert _get(sock, "/", cookie, timeout=5.0)[0] == 200
        finally:
            release.set()
            for t in clicks:
                t.join(10)


# --- Check for updates, the self-update check and the update plan of a git source: every network command (git
# ls-remote/fetch, curl) of a page request keeps to the request's budget; once it is spent nothing more starts.

_TIP = "c" * 40
_NET_GIT = {"ls-remote", "fetch", "clone", "pull"}


@dataclass
class _HangingNet(FakeSystem):
    """A box whose network never answers: each network command runs out its whole timeout on `clock` (a fake clock)
    and ends timed out, unless `answers` holds its argv. `started` records (argv, timeout, start time) per command."""
    clock: object = None
    answers: dict = field(default_factory=dict)
    started: list = field(default_factory=list)

    def run(self, argv, timeout, cwd=None, env=None):
        if not (argv[0] in ("curl", "wget") or (argv[0] == "git" and _NET_GIT & set(argv))):
            return super().run(argv, timeout, cwd, env)
        self.calls.append(list(argv))
        self.started.append((list(argv), timeout, self.clock.now))
        if tuple(argv) in self.answers:
            return self.answers[tuple(argv)]
        self.clock.advance(timeout)
        return CommandResult(124, "", "", timed_out=True)


def _git_source(tmp_path, fake_clock, sid, selector, head=_TIP):
    """`sid`'s main source installed at `head` from `selector`: (system, remote, dev branch)."""
    paths = Paths(runtime_root=tmp_path)
    svc = ControllerService(system=FakeSystem().system, paths=paths)
    comp = next(c for c in svc.stack(sid).components if c.id == svc.stack(sid).main)
    remote, src = svc._effective_remote(comp), tmp_path / comp.source.path
    (src / ".git").mkdir(parents=True)
    a = str(src)
    assert source_registry.write_record(paths, source_registry.RegistryRecord(
        source_rel=comp.source.path, remote=remote, selector=selector, resolved_commit=head, adopted_at=1000.0,
        txn_id="t" * 32, components=(comp.id,)))
    cmds = {("git", "-C", a, "rev-parse", "HEAD"): CommandResult(0, head + "\n", ""),
            ("git", "-C", a, "status", "--porcelain=v2", "--branch", "--untracked-files=no"):
                CommandResult(0, f"# branch.oid {head}\n# branch.head main\n", ""),
            ("git", "-C", a, "rev-parse", "--is-shallow-repository"): CommandResult(0, "false\n", ""),
            **{("git", "init", "--quiet", "--bare", str(stable_lane.history_dir(paths, remote, b))): CommandResult(0, "", "")
               for b in (comp.source.branch, comp.source.dev_branch)}}
    return _HangingNet(commands=cmds, paths={a, f"{a}/.git"}, clock=fake_clock), remote, comp.source.dev_branch


def _self_update_box(tmp_path, fake_clock, monkeypatch):
    """lhpc itself as a checkout whose origin is set (the self-update check fetches it)."""
    from lhpc.core import selfupdate
    root = tmp_path / "lhpc-checkout"
    monkeypatch.setattr(selfupdate, "repo_root", lambda: root)
    url = CommandResult(0, "https://github.com/makrohard/loraham-pi-control.git\n", "")
    return _HangingNet(commands={("git", "-C", str(root), "config", "--get", "remote.origin.url"): url,
                                 ("git", "-C", str(root), "remote", "get-url", "origin"): url}, clock=fake_clock)


def _check(client, csrf, page):
    if page == "source-check":
        return client.post("/source-check/chat", data={"_csrf": csrf(client)})
    if page == "self-update-check":
        return client.post("/self-update/check", data={"_csrf": csrf(client)})
    return client.post("/action", data={"_csrf": csrf(client), "op": "update", "target": "chat", "source": "dev"})


@pytest.mark.parametrize("page", ["source-check", "self-update-check", "dev-update-plan"])
def test_a_page_s_network_commands_keep_to_the_request_budget(web, csrf, tmp_path, fake_clock, monkeypatch, page):
    """A budget below the commands' own timeouts (25 s self-update fetch, 15 s ls-remote, 120 s history fetch), so
    each page shows it is held to it: no command runs past the budget's end, none starts once it is spent."""
    from lhpc.core import netbudget
    budget = 10.0
    monkeypatch.setattr(netbudget, "clock", fake_clock.monotonic)
    monkeypatch.setattr(netbudget, "REQUEST_NET_S", budget)
    fake = (_self_update_box(tmp_path, fake_clock, monkeypatch) if page == "self-update-check"
            else _git_source(tmp_path, fake_clock, "chat", "stable" if page == "source-check" else "dev")[0])
    client = web(system=fake.system)
    start = fake_clock.now
    assert _check(client, csrf, page).status_code in (200, 302)
    assert fake.started, "the page ran no network command: nothing was measured"
    late = [(argv, t0 - start, t) for argv, t, t0 in fake.started if t0 + t > start + budget]
    assert late == [], f"network commands past the {budget:.0f} s budget (argv, started at, timeout): {late}"


def test_a_check_whose_history_fetch_spends_the_budget_starts_no_more_network(web, csrf, tmp_path, fake_clock,
                                                                              monkeypatch):
    """The dev tip answers (ahead of the installed commit), the history fetch hangs: it gets the request's whole 45 s,
    then the fallback ls-remote and the gone-branch fetch never start (not even for a second), and the check gives
    its existing answer for a source it could not place against the tip."""
    from lhpc.core import netbudget
    monkeypatch.setattr(netbudget, "clock", fake_clock.monotonic)
    fake, remote, branch = _git_source(tmp_path, fake_clock, "chat", "dev", head="d" * 40)
    full = f"refs/heads/{branch}" if branch else "HEAD"
    fake.answers[("git", "ls-remote", remote, full)] = CommandResult(0, f"{_TIP}\t{full}\n", "")
    client = web(system=fake.system)
    start = fake_clock.now
    resp = client.post("/source-check/chat", data={"_csrf": csrf(client)}, follow_redirects=True)
    assert [(argv[1] if argv[1] != "-C" else argv[3], t) for argv, t, _t0 in fake.started] == [
        ("ls-remote", 12.0), ("fetch", 45.0)]
    assert fake_clock.now - start == 45.0
    text = html.unescape(resp.get_data(as_text=True))
    assert "1 of 1 source(s) could not be checked for 'chat'" in text and "loraham-chat: could not check" in text


def test_outside_a_page_the_check_keeps_the_full_timeouts(tmp_path, fake_clock, monkeypatch):
    from lhpc.core import netbudget
    monkeypatch.setattr(netbudget, "clock", fake_clock.monotonic)
    fake, _remote, _branch = _git_source(tmp_path, fake_clock, "chat", "stable")
    ControllerService(system=fake.system, paths=Paths(runtime_root=tmp_path)).source_check("chat")
    assert ("fetch", 120.0) in [(argv[3], t) for argv, t, _t0 in fake.started if argv[1] == "-C"]


# --- The doctor page asks a gpsd by host name: the lookup keeps to its own short deadline (1 s) when the resolver
# hangs. (The GPS settings save asks this box's gpsd by address, never a host name.)

def _doctor(client, csrf):
    return client.get("/api/doctor")


@pytest.mark.slow
@pytest.mark.wallclock("the page request is bounded by a real thread join")
@pytest.mark.parametrize("host, ask", [("gps-doctor.lan", _doctor)], ids=["doctor"])
def test_a_page_answers_while_a_gpsd_host_name_does_not_resolve(web, csrf, tmp_path, monkeypatch, host, ask):
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    (tmp_path / "config" / "local.toml").write_text(f'[gps]\nsource = "gpsd"\nhost = "{host}"\n')
    release, asked = threading.Event(), threading.Event()
    real = socket.getaddrinfo

    def stuck_resolver(name, *a, **k):                      # a resolver with no reachable DNS server
        if name == host:
            asked.set()
            release.wait(60)
            raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")
        return real(name, *a, **k)
    monkeypatch.setattr(socket, "getaddrinfo", stuck_resolver)
    client = web(paths=Paths(runtime_root=tmp_path))
    out: list = []
    t = threading.Thread(target=lambda: out.append(ask(client, csrf).status_code), daemon=True)
    try:
        t.start()
        t.join(10)
        assert asked.is_set(), f"the page never looked up {host}: nothing was measured"
        assert out in ([200], [302]), f"the page still runs after 10 s while {host} does not resolve"
    finally:
        release.set()
        t.join(10)
