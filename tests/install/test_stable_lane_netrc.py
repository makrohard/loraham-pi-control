"""The stable lane's GitHub API call sends curl's own credentials for the host from `~/.netrc`, so a box with a
token there gets the API's authenticated hourly limit. The unchanged caller `stable_lane._api` runs for real, with the
real curl and the real command runner, against a loopback server that records the Authorization header it gets.
"""
import base64
import http.server
import threading

import pytest

from lhpc.core import stable_lane
from lhpc.core.probes import backends


@pytest.fixture
def api_server():
    """A loopback HTTP server answering every GET with 200 and a JSON body; `seen` holds each request's
    Authorization header ("" when none). Bound (and so ready) before the fixture returns."""
    state = {"seen": []}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            state["seen"].append(self.headers.get("Authorization") or "")
            body = b'{"tag_name": "v1.0"}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state["url"] = f"http://127.0.0.1:{server.server_address[1]}/x"
    yield state
    server.shutdown()
    server.server_close()
    thread.join()


@pytest.mark.parametrize("netrc", [True, False])
def test_the_api_call_sends_netrc_credentials_for_its_host(api_server, tmp_path, monkeypatch, netrc):
    home = tmp_path / "home"
    home.mkdir()
    if netrc:
        (home / ".netrc").write_text("machine 127.0.0.1 login u password p\n")
        (home / ".netrc").chmod(0o600)
    monkeypatch.setitem(backends._FIXED_ENV, "HOME", str(home))
    code, body = stable_lane._api(backends.RealCommandRunner().run, api_server["url"])
    assert (code, body) == ("200", '{"tag_name": "v1.0"}')
    want = "Basic " + base64.b64encode(b"u:p").decode() if netrc else ""
    assert api_server["seen"] == [want]
