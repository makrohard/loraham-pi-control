"""The console on a box without internet or DNS: a page that reads the binary index (the Update/Install
confirmation, Check for updates) makes ONE try and answers with "could not read …" instead of waiting out the
download retries on its request thread; the confirmed update itself and the CLI keep the retries.

The network door (`_open_stream`) is stubbed to fail like a box without DNS; no request leaves the process."""
from __future__ import annotations

import http.client
import re
import socket
import threading
import urllib.error
import urllib.parse

import pytest

from lhpc.core import binary_install as bi
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService

_REAL_HTTP_GET = bi._http_get          # the conftest's autouse guard replaces it per test; these tests want the real one
_SCHEDULE = [0, 5, 15, 45, 120]        # P1's retry waits, kept by everything but a page


def _no_dns(url, timeout):
    raise urllib.error.URLError(socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution"))


@pytest.fixture
def offline_box(tmp_path, monkeypatch, binary_receipt):
    """`offline_box(stack)`: a box with `stack` installed from its binary artifact and no name resolution; the
    planned retry waits are recorded in `.waits` (they pass no time); returns its Paths."""
    monkeypatch.setattr(ControllerService, "binary_target", lambda self: "aarch64-trixie")
    monkeypatch.setattr(bi, "require_zstd", lambda: None)
    monkeypatch.setattr(bi, "_http_get", _REAL_HTTP_GET)
    monkeypatch.setattr(bi, "_open_stream", _no_dns)
    waits = []
    monkeypatch.setattr(bi.time, "sleep", waits.append)

    def make(stack):
        paths = Paths(runtime_root=tmp_path)
        binary_receipt(ControllerService(system=FakeSystem().system, paths=paths), stack)
        make.waits = waits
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
    resp = client.post("/source-check/daemon", data={"_csrf": csrf(client)})
    assert resp.status_code in (200, 302)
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


@pytest.mark.wallclock("a page request against a real Waitress server is bounded by a socket timeout")
def test_two_update_clicks_offline_leave_the_dashboard_served(offline_box, short_tmp_path, monkeypatch):
    """The console serves with a fixed worker pool (app.py `_waitress_serve(..., threads=8)`); here 2 workers. Two
    Update clicks on the offline box answer without a retry wait, and the dashboard is served after them."""
    from waitress.server import create_server

    from lhpc.adapters.web.app import create_app
    release, entered = threading.Event(), []

    def held_sleep(_s):                         # a retry wait on a request thread: held until the test ends
        entered.append(threading.current_thread().name)
        release.wait(60)
    monkeypatch.setattr(bi.time, "sleep", held_sleep)
    paths = offline_box("meshtastic")
    app = create_app(service_factory=lambda: ControllerService(system=FakeSystem().system, paths=paths))
    sock = str(short_tmp_path / "w.sock")
    server = create_server(app, unix_socket=sock, unix_socket_perms="600", threads=2)
    threading.Thread(target=server.run, daemon=True).start()
    clicks = []
    try:
        _st, cookie, body = _get(sock, "/stacks")
        cookie = cookie.split(";", 1)[0]
        token = re.search(r'name="_csrf" value="([^"]+)"', body).group(1)
        form = urllib.parse.urlencode({"_csrf": token, "op": "update", "target": "meshtastic", "source": "binary"})

        def click():
            c = _UnixHTTP(sock, 70)
            c.request("POST", "/action", body=form, headers={
                "Cookie": cookie, "Content-Type": "application/x-www-form-urlencoded"})
            c.getresponse().read()
        clicks = [threading.Thread(target=click, daemon=True) for _ in range(2)]
        for t in clicks:
            t.start()
        for t in clicks:
            t.join(10)                          # the clicks' own replies end the wait (bounded)
        assert (entered, [t.is_alive() for t in clicks]) == ([], [False, False]), "a click waits in a retry"
        assert _get(sock, "/", cookie, timeout=5.0)[0] == 200
    finally:
        release.set()
        for t in clicks:
            t.join(10)
        server.close()
