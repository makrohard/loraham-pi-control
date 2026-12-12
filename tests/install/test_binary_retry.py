"""P1 (DEC-W340): the binary channel's two downloads (the index, an artifact) retry a TRANSFER failure.

The first retry runs at once, then waits of 5, 15, 45 and 120 s; a 4xx, a TLS error, a local write error, a size or
sha256 mismatch fail at once as before. Every failed attempt removes its staging file (a removal that fails is
reported, never swallowed), every attempt starts a fresh hash and byte count, every URL passes the one opener's
HTTPS-only check, and the 10 min deadline holds across a blocking connect or read and across the waits.

The network door `_open_stream(url, timeout)` is scripted; `time.sleep` and `time.monotonic` are recorded or driven,
so no test sleeps."""
import email.message
import errno
import hashlib
import http.client
import io
import json
import socket
import ssl
import urllib.error
import urllib.request
import urllib.response
from types import SimpleNamespace

import pytest

from lhpc.core import binary_install as bi

_REAL_HTTP_GET = bi._http_get        # captured at import, before the conftest's network stub
_REAL_OPEN_STREAM = bi._open_stream  # the same: the real door builds the opener and its redirect handler
DATA = bytes(range(256)) * 12        # 3072 bytes
URL = "https://github.com/makrohard/lhpc-binaries/releases/download/binaries/demo.tar.zst"
IDX = "https://github.com/makrohard/lhpc-binaries/releases/download/binaries/index-v3.json"


def _entry(data=DATA, url=URL):
    return bi.IndexEntry(stack="demo", filename="demo.tar.zst", url=url, sha256=hashlib.sha256(data).hexdigest(),
                         size=len(data), components={}, runtime_deps=(), target="t", provenance={})


def _http(code):
    return urllib.error.HTTPError(URL, code, "status", {}, None)


class _Body(io.BytesIO):
    """A response body read in 1000-byte pieces; `cut` = the stream breaks (IncompleteRead) at that offset."""

    def __init__(self, data, cut=None, on_read=None):
        super().__init__(data)
        self.cut, self.on_read = cut, on_read

    def read(self, n=-1):
        if self.on_read:
            self.on_read()
        if self.cut is not None and self.tell() >= self.cut:
            raise http.client.IncompleteRead(b"")
        return super().read(min(n, 1000))

    read1 = read


@pytest.fixture
def net(monkeypatch, tmp_path):
    """`script`: one outcome per opened URL (an exception to raise, bytes or a body to serve)."""
    s = SimpleNamespace(script=[], calls=[], waits=[], now=[0.0], dest=tmp_path / "dl.tar.zst", seen=[], per_open=0.0,
                        tick=0.0)

    def stream(url, timeout=None):
        s.calls.append((url, timeout))
        s.now[0] += s.per_open                            # the time a connect takes
        s.seen.append(s.dest.exists())                    # the staging file as the next attempt finds it
        out = s.script.pop(0)
        if isinstance(out, BaseException):
            raise out
        if callable(out):                                 # a real HTTP response (`_short_response`)
            return out(timeout)
        return out if isinstance(out, io.IOBase) else _Body(out)

    def sleep(t):
        if t < 0:
            raise ValueError("sleep length must be non-negative")      # as time.sleep
        s.waits.append(t)
        s.now[0] += t

    def monotonic():
        s.now[0] += s.tick                                # the time between two reads of the clock
        return s.now[0]
    monkeypatch.setattr(bi, "_open_stream", stream)
    monkeypatch.setattr(bi, "_http_get", _REAL_HTTP_GET)
    monkeypatch.setattr(bi.time, "sleep", sleep)
    monkeypatch.setattr(bi.time, "monotonic", monotonic)
    return s


def test_a_504_then_success_retries_once_at_once(net):
    net.script += [_http(504), DATA]
    bi.download_artifact(_entry(), net.dest)
    assert (net.dest.read_bytes(), net.waits, len(net.calls)) == (DATA, [0], 2)


def test_504_throughout_waits_0_5_15_45_120_then_refuses_and_leaves_no_file(net, capsys):
    net.script += [_http(504)] * 6
    with pytest.raises(bi.BinaryInstallError, match="download failed: HTTP Error 504"):
        bi.download_artifact(_entry(), net.dest)
    assert (net.waits, len(net.calls), net.dest.exists()) == ([0, 5, 15, 45, 120], 6, False)
    assert "retrying in 15 s" in capsys.readouterr().err                 # each wait is on the operator's output


@pytest.mark.parametrize("exc", [
    urllib.error.URLError(ConnectionResetError(104, "reset")), urllib.error.URLError(socket.timeout("timed out")),
    urllib.error.URLError(ConnectionRefusedError(111, "refused")), urllib.error.URLError(socket.gaierror(-3, "dns")),
    ConnectionResetError(104, "reset"), TimeoutError("timed out"), http.client.RemoteDisconnected("closed")],
    ids=["urlerror-reset", "urlerror-timeout", "urlerror-refused", "urlerror-dns", "reset", "timeout", "disconnected"])
def test_a_transfer_failure_is_retried_also_inside_a_urlerror(net, exc):
    net.script += [exc, DATA]
    bi.download_artifact(_entry(), net.dest)
    assert (net.dest.read_bytes(), net.waits) == (DATA, [0])


@pytest.mark.parametrize("exc", [
    _http(404), ssl.SSLError(1, "bad cert"), urllib.error.URLError(ssl.SSLError(1, "bad cert")),
    urllib.error.URLError("refusing a non-HTTPS redirect to http://x/")],
    ids=["404", "ssl", "urlerror-ssl", "redirect-refusal"])
def test_a_wrong_answer_is_not_retried(net, exc):
    net.script += [exc, DATA]
    with pytest.raises(bi.BinaryInstallError, match="download failed"):
        bi.download_artifact(_entry(), net.dest)
    assert (len(net.calls), net.waits, net.dest.exists()) == (1, [], False)


def test_a_local_write_error_is_not_retried(net, monkeypatch, tmp_path):
    class Full(io.BytesIO):
        def write(self, b):
            raise OSError(errno.ENOSPC, "No space left on device")
    monkeypatch.setattr(bi, "open", lambda *a, **k: Full(), raising=False)
    net.script += [DATA, DATA]
    with pytest.raises(bi.BinaryInstallError, match="No space left"):
        bi.download_artifact(_entry(), net.dest)
    assert (len(net.calls), net.waits) == (1, [])


def test_a_sha256_mismatch_is_not_retried(net):
    net.script += [DATA, DATA]
    bad = _entry()
    bad = bi.IndexEntry(**{**bad.__dict__, "sha256": "0" * 64})
    with pytest.raises(bi.BinaryInstallError, match="sha256 mismatch"):
        bi.download_artifact(bad, net.dest)
    assert (len(net.calls), net.dest.exists()) == (1, False)


def test_a_stream_cut_short_is_removed_and_the_next_attempt_starts_fresh(net):
    # the second attempt finds no staging file, and its own hash and count verify (a carried-over count of the first
    # attempt's 2000 bytes would read "larger than its published size")
    net.script += [_Body(DATA, cut=2000), DATA]
    bi.download_artifact(_entry(), net.dest)
    assert (net.seen, net.dest.read_bytes(), net.waits) == ([False, False], DATA, [0])


def test_a_staging_file_that_cannot_be_removed_is_reported_and_no_attempt_follows(net, monkeypatch):
    def unlink(p, *a, **k):
        raise PermissionError(13, "Permission denied", str(p))
    monkeypatch.setattr(bi.os, "unlink", unlink)
    net.script += [_Body(DATA, cut=2000), DATA]
    with pytest.raises(bi.BinaryInstallError, match=f"could not remove the partial download {net.dest}"):
        bi.download_artifact(_entry(), net.dest)
    assert len(net.calls) == 1


@pytest.mark.parametrize("url", ["http://github.com/makrohard/lhpc-binaries/releases/download/binaries/x",
                                 "file:///etc/passwd"])
def test_the_one_opener_refuses_a_non_https_url_for_the_index_and_an_artifact(net, url):
    with pytest.raises(bi.BinaryInstallError, match="non-HTTPS"):
        bi.fetch_index(url)
    with pytest.raises(bi.BinaryInstallError, match="non-HTTPS"):
        bi.download_artifact(_entry(url=url), net.dest)
    assert net.calls == []


@pytest.mark.parametrize(("per_open", "timeouts", "waits"), [
    (290.0, [60.0, 60.0, 15.0], [0, 5]),     # the third connect gets only the 15 s left
    (298.0, [60.0, 60.0], [0, 4.0])],        # the second wait is cut to the 4 s left; no third attempt
    ids=["connect-capped", "wait-capped"])
def test_the_deadline_caps_each_connect_and_each_wait(net, per_open, timeouts, waits):
    net.per_open = per_open
    net.script += [_http(504)] * 6
    with pytest.raises(bi.BinaryInstallError, match="did not finish within 600 s"):
        bi.download_artifact(_entry(), net.dest)
    assert ([t for _, t in net.calls], net.waits) == (timeouts, waits)


def test_the_deadline_is_checked_before_every_body_read(net):
    # each read takes 280 s: the third ends at 840 s, past the deadline, and no fourth read starts; the socket is
    # left as the opener set it (no private attribute of urllib's response is touched)
    sock = SimpleNamespace(timeouts=[])
    sock.settimeout = sock.timeouts.append

    def tick():
        net.now[0] += 280.0
    body = _Body(DATA, on_read=tick)
    body.fp = SimpleNamespace(raw=SimpleNamespace(_sock=sock))
    net.script.append(body)
    with pytest.raises(bi.BinaryInstallError, match="did not finish within 600 s"):
        bi.download_artifact(_entry(), net.dest)
    assert (sock.timeouts, net.now[0], len(net.calls), net.dest.exists()) == ([], 840.0, 1, False)


def test_the_index_retries_too_and_its_bound_is_not_retried(net):
    net.script += [_http(503), json.dumps({"schema": 3, "stacks": {}}).encode()]
    assert bi.fetch_index(IDX) == {"schema": 3, "stacks": {}} and net.waits == [0]
    net.script += [b" " * (bi._INDEX_MAX_BYTES + 1), b"{}"]
    with pytest.raises(bi.BinaryInstallError, match="byte bound"):
        bi.fetch_index(IDX)
    assert len(net.calls) == 3


@pytest.fixture
def short_response():
    """A real http.client response that announces Content-Length len(body) and ends after `sent` bytes (parsed from
    the raw bytes a server would send, over a socket stand-in): http.client's read then returns b"", not
    IncompleteRead."""
    def make(body, sent):
        raw = b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body) + body[:sent]

        def opened(timeout):
            resp = http.client.HTTPResponse(SimpleNamespace(makefile=lambda mode: io.BytesIO(raw)))
            resp.begin()
            return resp
        return opened
    return make


def test_a_body_shorter_than_its_content_length_is_a_transfer_failure_and_retried(net, short_response):
    # G1-C55 (1): 2000 of 3072 announced bytes, then the connection closes: a cut transfer, not a wrong published size
    net.script += [short_response(DATA, 2000), DATA]
    bi.download_artifact(_entry(), net.dest)
    assert (net.dest.read_bytes(), net.waits) == (DATA, [0])
    index = json.dumps({"schema": 3, "stacks": {}}).encode()
    net.script += [short_response(index, 10), index]
    assert bi.fetch_index(IDX) == {"schema": 3, "stacks": {}} and net.waits == [0, 0]


def test_a_complete_body_of_the_wrong_size_is_refused_at_once(net, short_response):
    net.script += [short_response(DATA[:2000], 2000), DATA]           # the server's whole answer, 2000 bytes
    with pytest.raises(bi.BinaryInstallError, match="size 2000 != published size 3072"):
        bi.download_artifact(_entry(), net.dest)
    assert (len(net.calls), net.dest.exists()) == (1, False)


def test_the_deadline_holds_inside_a_trickling_read(net):
    # G1-C55 (2): one byte every 50 s never trips a 60 s socket timeout; each read returns what has arrived, so the
    # deadline is checked between them (a read that waits for a whole chunk would run for 42 hours here)
    class Trickle(io.BytesIO):
        def read1(self, n=-1):
            net.now[0] += 50.0
            return super().read1(1)

        def read(self, n=-1):
            net.now[0] += 50.0 * min(n, len(DATA))
            return super().read(n)
    net.script.append(Trickle(DATA))
    with pytest.raises(bi.BinaryInstallError, match="did not finish within 600 s"):
        bi.download_artifact(_entry(), net.dest)
    assert (len(net.calls), net.dest.exists()) == (1, False) and net.now[0] <= 600 + 50     # ends at the deadline


@pytest.mark.parametrize("where", ["open", "write", "close"])
def test_a_local_timeout_on_the_staging_file_is_not_retried(net, monkeypatch, where):
    # G1-C55 (3): an NFS/FUSE staging directory can raise TimeoutError: a local failure, not a transfer one
    class Slow(io.BytesIO):
        def write(self, b):
            if where == "write":
                raise TimeoutError(110, "Connection timed out")
            return len(b)

        def close(self):
            was_open = not self.closed
            super().close()
            if where == "close" and was_open:
                raise TimeoutError(110, "Connection timed out")

    def opener(*a, **k):
        if where == "open":
            raise TimeoutError(110, "Connection timed out")
        return Slow()
    monkeypatch.setattr(bi, "open", opener, raising=False)
    net.script += [DATA] * 6
    with pytest.raises(bi.BinaryInstallError, match="timed out"):
        bi.download_artifact(_entry(), net.dest)
    assert (len(net.calls), net.waits) == (1, [])


@pytest.mark.parametrize("per_open", [596.5, 597.5, 598.5])
def test_the_wait_is_never_negative_when_the_clock_moves_between_two_reads(net, per_open):
    # G1-C55 (4): the time left is read once per decision: a deadline that passes between two reads of the clock
    # is the typed refusal, never a negative sleep (time.sleep raises ValueError)
    net.tick, net.per_open = 1.0, per_open
    net.script += [_http(504)] * 6
    with pytest.raises(bi.BinaryInstallError, match="did not finish within 600 s"):
        bi.download_artifact(_entry(), net.dest)


@pytest.fixture
def page(net, monkeypatch):
    """A console request thread (netbudget) on the `net` clock."""
    from lhpc.core import netbudget
    monkeypatch.setattr(netbudget, "clock", lambda: net.now[0])
    with netbudget.request():
        yield netbudget


def test_a_page_reads_once_and_names_the_host_instead_of_waiting(net, page):
    net.script += [_http(504)] * 6
    with pytest.raises(bi.BinaryInstallError, match=r"could not read github\.com \(.*504.*\): the page does not wait"):
        bi._http_get(URL, 1 << 20)
    assert (net.waits, len(net.calls)) == ([], 1)


def test_a_pages_read_ends_at_its_10_s_limit_not_the_600_s_deadline(net, page):
    def tick():
        net.now[0] += 6.0                                 # each body read takes 6 s: the second ends past 10 s
    net.script.append(_Body(DATA, on_read=tick))
    with pytest.raises(bi.BinaryInstallError, match=r"could not read github\.com \(no answer within 10 s\)"):
        bi.download_artifact(_entry(), net.dest)
    assert (net.now[0], len(net.calls), net.dest.exists()) == (12.0, 1, False)


def test_a_page_whose_network_time_is_spent_starts_no_read(net, page):
    net.now[0] += 44.5
    with pytest.raises(bi.BinaryInstallError, match="network time is spent"):
        bi._http_get(URL, 1 << 20)
    assert net.calls == []


def test_the_confirmed_operation_of_a_page_keeps_the_retries(net, page):
    net.script += [_http(504)] * 6
    with page.patient(), pytest.raises(bi.BinaryInstallError, match="download failed: HTTP Error 504"):
        bi.download_artifact(_entry(), net.dest)
    assert net.waits == [0, 5, 15, 45, 120]


class _Drain(io.BytesIO):
    """A 302's body: urllib reads it out before it opens the next hop, and that read takes `cost` s of net time."""

    def __init__(self, now, cost):
        super().__init__(b"moved")
        self.now, self.cost = now, cost

    def read(self, *a):
        self.now[0] += self.cost
        return super().read(*a)


@pytest.fixture
def hop(net, monkeypatch):
    """`hop(drain)`: the real door (urllib's own opener and redirect handling) opens URL at net time 40 with a 5 s
    timeout; the answer is a 302 whose body read takes `drain` s, the hop's answer a 200. Returns (net time, timeout)
    of each request opened."""
    opened, cost = [], [0.0]

    class Answer(urllib.request.BaseHandler):
        handler_order = 100                 # ahead of urllib's HTTPSHandler: no socket is made

        def https_open(self, req):
            opened.append((net.now[0], req.timeout))
            hdr = email.message.Message()
            if len(opened) == 1:
                hdr["location"] = URL + "?hop=2"
                resp = urllib.response.addinfourl(_Drain(net.now, cost[0]), hdr, req.full_url, 302)
            else:
                resp = urllib.response.addinfourl(io.BytesIO(b"ok"), hdr, req.full_url, 200)
            resp.msg = "Found" if len(opened) == 1 else "OK"
            return resp
    real = urllib.request.build_opener
    monkeypatch.setattr(bi.urllib.request, "build_opener",  # rule-4: no network, a handler answers https_open
                        lambda *handlers: real(*handlers, Answer()))

    def redirect(drain):
        cost[0], net.now[0] = drain, 40.0
        _REAL_OPEN_STREAM(URL, 5.0)
        return opened
    redirect.opened = opened
    return redirect


def test_a_pages_redirect_whose_302_body_reads_past_the_deadline_opens_no_hop(page, hop):
    with pytest.raises(bi._Deadline):
        hop(8.0)
    assert hop.opened == [(40.0, 5.0)]


def test_a_pages_redirect_hop_gets_only_the_time_left(page, hop):
    assert hop(1.0) == [(40.0, 5.0), (41.0, 4.0)]


def test_outside_a_page_a_redirect_hop_keeps_the_opener_timeout(hop):
    assert hop(8.0) == [(40.0, 5.0), (48.0, 5.0)]
