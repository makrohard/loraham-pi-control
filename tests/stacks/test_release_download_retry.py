"""The box-side downloads of GitHub release files retry any failed answer.

GitHub sometimes answers a release download with a non-standard HTTP status (618); `curl --retry`
alone retries only 408, 429, 500, 502, 503, 504 and timeouts, so one such answer stopped the build. Each fetch
script runs for real, with the real curl, against a loopback server that answers the targeted path
once with 618 and then with the file; the sha256 checks stay as they are. A guard keeps every
curl/wget invocation of the asset and install scripts on `--retry-all-errors`.
"""
import hashlib
import http.server
import io
import re
import shutil
import subprocess
import tarfile
import threading

import pytest
import repo_paths

from lhpc.core.assets import asset_path

REAL_CURL = shutil.which("curl")
GW_VERSION = "0.0.0"                # never in graywolf-fetch.sh's sha256 table, so --from-upstream reads checksums.txt
GW_DEB = f"graywolf_{GW_VERSION}_arm64.deb"


@pytest.fixture
def flaky_server():
    """A loopback HTTP server: `files` maps a path to its bytes; the path in `fail_once` gets one 618 first.
    `hits` counts the requests per path. Bound (and so ready) before the fixture returns."""
    state = {"files": {}, "fail_once": None, "hits": {}}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            state["hits"][self.path] = state["hits"].get(self.path, 0) + 1
            if self.path == state["fail_once"] and state["hits"][self.path] == 1:
                self.send_response(618)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = state["files"].get(self.path)
            self.send_response(200 if body is not None else 404)
            self.send_header("Content-Length", str(len(body or b"")))
            self.end_headers()
            self.wfile.write(body or b"")

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state["base"] = f"http://127.0.0.1:{server.server_address[1]}"
    yield state
    server.shutdown()
    server.server_close()
    thread.join()


def _shim(dirpath, name, body):
    dirpath.mkdir(exist_ok=True)
    (dirpath / name).write_text(body)
    (dirpath / name).chmod(0o755)


@pytest.mark.slow                   # timed wait: curl's --retry-delay 2 (CPU share 0.13 of 2.8 s serial)
@pytest.mark.wallclock("curl --retry-delay waits 2 s in real time between the 618 and the retry")
def test_the_web_client_download_survives_one_unusual_http_error(tmp_path, flaky_server):
    assert REAL_CURL, "curl is needed: every supported install has it"
    member = io.BytesIO()
    with tarfile.open(fileobj=member, mode="w") as tf:
        data = b"<html>ok</html>"
        info = tarfile.TarInfo("index.html")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    tar = member.getvalue()
    path = "/meshtastic/web/releases/download/v2.7.2/build.tar"
    flaky_server["files"][path] = tar
    flaky_server["fail_once"] = path
    # The script's URL is GitHub's, fixed: the shim hands the real curl the same arguments, the URL moved to the server.
    shims = tmp_path / "shims"
    _shim(shims, "curl", '#!/bin/bash\na=()\nfor x in "$@"; do a+=("${x/#https:\\/\\/github.com/$FAKE_GH}"); done\n'
                         'exec "$REAL_CURL" "${a[@]}"\n')
    dest = tmp_path / "web"
    r = subprocess.run(["bash", str(asset_path("scripts/meshtastic-web-assets.sh")), str(dest), "2.7.2",
                        hashlib.sha256(tar).hexdigest()], capture_output=True, text=True, check=False, timeout=60,
                       env={"PATH": f"{shims}:/usr/bin:/bin", "REAL_CURL": REAL_CURL, "FAKE_GH": flaky_server["base"],
                            "TMPDIR": str(tmp_path)})
    assert r.returncode == 0, (r.returncode, r.stderr)
    assert (dest / "index.html").read_text() == "<html>ok</html>"
    assert flaky_server["hits"] == {path: 2}


@pytest.mark.slow                   # timed wait: curl's --retry-delay 2 (CPU share 0.13 of 2.8 s serial)
@pytest.mark.wallclock("curl --retry-delay waits 2 s in real time between the 618 and the retry")
@pytest.mark.parametrize("failing", ["checksums.txt", GW_DEB])
def test_the_graywolf_downloads_survive_one_unusual_http_error(tmp_path, flaky_server, failing):
    assert REAL_CURL, "curl is needed: every supported install has it"
    deb = b"not a real deb: dpkg-deb is a shim"
    flaky_server["files"][f"/v{GW_VERSION}/{GW_DEB}"] = deb
    flaky_server["files"][f"/v{GW_VERSION}/checksums.txt"] = f"{hashlib.sha256(deb).hexdigest()}  {GW_DEB}\n".encode()
    flaky_server["fail_once"] = f"/v{GW_VERSION}/{failing}"
    shims = tmp_path / "shims"
    _shim(shims, "dpkg", "#!/bin/sh\necho arm64\n")
    _shim(shims, "dpkg-deb", '#!/bin/sh\nmkdir -p "$3/usr/bin" && cd "$3/usr/bin"'
                             ' && touch graywolf graywolf-modem && chmod 755 graywolf graywolf-modem\n')
    dest = tmp_path / "gw"
    r = subprocess.run(["bash", str(asset_path("scripts/graywolf-fetch.sh")), str(dest), GW_VERSION, "--from-upstream"],
                       capture_output=True, text=True, check=False, timeout=60,
                       env={"PATH": f"{shims}:/usr/bin:/bin", "GRAYWOLF_BASE_URL": flaky_server["base"],
                            "TMPDIR": str(tmp_path)})
    assert r.returncode == 0, (r.returncode, r.stderr)
    assert (dest / ".lhpc-graywolf-version").read_text() == f"{GW_VERSION} arm64\n"
    assert flaky_server["hits"][f"/v{GW_VERSION}/{failing}"] == 2


# A curl/wget INVOCATION: the command word at a line start or after `$(`, `|`, `;`, `&`, `&&`, `||`, followed by an
# option. A package name in an apt list or `command -v curl` is not one.
_INVOCATION = re.compile(r"(^|\$\(|[|;&]|&&|\|\|)\s*(curl|wget)\s+-")


def test_every_download_in_the_asset_and_install_scripts_retries_any_error():
    """Guarded: each curl/wget invocation in lhpc/data/scripts/*.sh and the repo-root *.sh in `_INVOCATION`'s forms
    (the command word at a line start or after `$(`, `|`, `;`, `&`, `&&`, `||`, then an option). Other forms
    (`if curl ...`, the URL before every option) are not seen."""
    scripts = sorted(asset_path("scripts").glob("*.sh")) + sorted(repo_paths.REPO.glob("*.sh"))
    lines = [(p.name, n, line) for p in scripts for n, line in enumerate(p.read_text().splitlines(), 1)
             if not line.lstrip().startswith("#") and _INVOCATION.search(line)]
    assert len(lines) >= 3, lines          # the anchor: the scan sees the known downloads
    missing = [f"{name}:{n}: {line.strip()}" for name, n, line in lines if "--retry-all-errors" not in line]
    assert not missing, "a download that gives up on an unusual HTTP status:\n" + "\n".join(missing)
