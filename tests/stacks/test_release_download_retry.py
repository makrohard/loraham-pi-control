"""The box-side downloads of GitHub release files retry any failed answer.

GitHub sometimes answers a release download with a non-standard HTTP status (618); `curl --retry`
alone retries only 408, 429, 500, 502, 503, 504 and timeouts, so one such answer stopped the build. Each fetch
script runs for real, with the real curl, against a loopback server that answers the targeted path
once with 618, or stops in the middle of the file, and then with the file; the sha256 checks stay as they are. A
guard keeps every curl/wget invocation of the asset and install scripts on `--retry-all-errors` and a stall limit.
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
    """A loopback HTTP server: `files` maps a path to its bytes; the path in `fail_once` gets one 618 first,
    the one in `stall_once` half its bytes and then nothing until the server ends.
    a path in `refused` always its HTTP code. The registry's paths (/v2/) want a token, as GitHub's do.
    `hits` counts the requests per path. Bound (and so ready) before the fixture returns."""
    state = {"files": {}, "fail_once": None, "stall_once": None, "refused": {}, "hits": {}}
    ended = threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            state["hits"][self.path] = state["hits"].get(self.path, 0) + 1
            if self.path == state["fail_once"] and state["hits"][self.path] == 1:
                self.send_response(618)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = state["files"].get(self.path)
            code = state["refused"].get(self.path) or (200 if body is not None else 404)
            if self.path.startswith("/v2/") and not self.headers["Authorization"]:
                code = 401
            body = body if code == 200 else None
            self.send_response(code)
            self.send_header("Content-Length", str(len(body or b"")))
            self.end_headers()
            if self.path == state["stall_once"] and state["hits"][self.path] == 1:
                self.wfile.write(body[:len(body) // 2])
                self.wfile.flush()
                ended.wait()
                return
            self.wfile.write(body or b"")

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state["base"] = f"http://127.0.0.1:{server.server_address[1]}"
    yield state
    ended.set()
    server.shutdown()
    server.server_close()
    thread.join()


def _shim(dirpath, name, body):
    dirpath.mkdir(exist_ok=True)
    (dirpath / name).write_text(body)
    (dirpath / name).chmod(0o755)


RELEASE = "/meshtastic/web/releases/download/v2.7.2/build.tar"


COMMIT = "2.7.2.5-gabcdef12"             # LHPC's own package of a commit, by its checksum


def _web_path(version, tar):
    sha = hashlib.sha256(tar).hexdigest()
    return (f"/makrohard/lhpc-binaries/releases/download/binaries/meshtastic-web-{sha}.tar.zst" if version == COMMIT
            else f"/v2/meshtastic/web/blobs/sha256:{sha}")


def _web_archive(version):
    """The page as its place has it: a release's start page alone, a commit's package with LHPC's folder, packed by zstd."""
    member, data = io.BytesIO(), b"<html>ok</html>"
    with tarfile.open(fileobj=member, mode="w") as tf:
        info = tarfile.TarInfo("build/tools/meshtastic-web/web/index.html" if version == COMMIT else "index.html")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    if version != COMMIT:
        return member.getvalue()
    return subprocess.run(["zstd", "-qc"], input=member.getvalue(), capture_output=True, check=True, timeout=60).stdout


def _web_fetch(tmp_path, server, tar, version="2.7.2"):
    """The script's run for a pin of `tar` -> (its result, the pin's path at its place). Its two addresses are fixed: the
    shim hands the real curl the same arguments, both moved to the server and the stall limit's minute cut to a second."""
    shims = tmp_path / "shims"
    _shim(shims, "curl", '#!/bin/bash\na=()\nfor x in "$@"; do x="${x/#https:\\/\\/github.com/$FAKE_GH}"; '
                         'x="${x/#https:\\/\\/ghcr.io/$FAKE_GH}"; [ "$x" = 60 ] && x=1; a+=("$x"); done\n'
                         'exec "$REAL_CURL" "${a[@]}"\n')
    sha = hashlib.sha256(tar).hexdigest()
    r = subprocess.run(["bash", str(asset_path("scripts/meshtastic-web-assets.sh")), str(tmp_path / "web"), version, sha],
                       capture_output=True, text=True, check=False, timeout=60,
                       env={"PATH": f"{shims}:/usr/bin:/bin", "REAL_CURL": REAL_CURL, "FAKE_GH": server["base"],
                            "TMPDIR": str(tmp_path)})
    return r, _web_path(version, tar)


@pytest.mark.slow                   # timed wait: curl's --retry-delay 2 (2.8 s; 9.6 s with the stall)
@pytest.mark.wallclock("curl --retry-delay waits 2 s in real time before the retry; curl ends a stall after about 7 s")
@pytest.mark.parametrize("trouble", ["fail_once", "stall_once"])
@pytest.mark.parametrize("version", ["2.7.2", pytest.param(COMMIT, marks=pytest.mark.requires_zstd)])
def test_the_web_client_download_survives_one_broken_answer(tmp_path, flaky_server, version, trouble):
    assert REAL_CURL, "curl is needed: every supported install has it"
    tar = _web_archive(version)
    path = _web_path(version, tar)
    flaky_server["files"][path] = tar
    flaky_server[trouble] = path
    r, asked = _web_fetch(tmp_path, flaky_server, tar, version)
    assert r.returncode == 0, (r.returncode, r.stderr)
    assert (tmp_path / "web" / "index.html").read_text() == "<html>ok</html>"
    assert asked == path and flaky_server["hits"] == {path: 2}


@pytest.mark.slow                   # timed wait: curl's --retry-delay 2, three times (6 s)
@pytest.mark.wallclock("curl --retry-delay waits 2 s in real time before each retry")
@pytest.mark.requires_zstd
@pytest.mark.parametrize("code", [404, 503])
def test_a_commits_package_that_is_refused_keeps_the_old_page_and_asks_nobody_else(tmp_path, flaky_server, code):
    """Upstream has no file of a commit: asked there, a fault of our server would be told as a missing page."""
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / "index.html").write_text("PREVIOUS")
    tar = _web_archive(COMMIT)
    flaky_server["refused"][_web_path(COMMIT, tar)] = code
    flaky_server["files"][RELEASE] = tar
    r, asked = _web_fetch(tmp_path, flaky_server, tar, COMMIT)
    assert (r.returncode, flaky_server["hits"]) == (22, {asked: 4}), r.stderr
    assert re.match(rf"curl: \(22\) .*\b{code}\b", r.stderr.splitlines()[-1]), r.stderr
    assert (tmp_path / "web" / "index.html").read_text() == "PREVIOUS"


@pytest.mark.slow                   # timed wait: curl's --retry-delay 2, three times (6 s)
@pytest.mark.wallclock("curl --retry-delay waits 2 s in real time before each retry")
@pytest.mark.parametrize("code, second", [(404, True), (401, False), (403, False), (503, False)])
def test_only_a_pin_that_the_registry_does_not_know_is_fetched_as_the_releases_archive(tmp_path, flaky_server, code, second):
    """A number that a user pinned before has the sha256 of the release's build.tar. Any other refusal says nothing about the
    pin: the older archive in its place would fail the checksum and name the wrong reason."""
    member = io.BytesIO()
    with tarfile.open(fileobj=member, mode="w") as tf:
        info = tarfile.TarInfo("index.html")
        info.size = 2
        tf.addfile(info, io.BytesIO(b"ok"))
    tar = member.getvalue()
    flaky_server["files"][RELEASE] = tar
    flaky_server["refused"][f"/v2/meshtastic/web/blobs/sha256:{hashlib.sha256(tar).hexdigest()}"] = code
    r, asked = _web_fetch(tmp_path, flaky_server, tar)
    assert (r.returncode == 0, (tmp_path / "web" / "index.html").exists()) == (second, second), r.stderr
    assert (RELEASE in flaky_server["hits"], asked in flaky_server["hits"]) == (second, True)
    # curl's own line is the last one: by it the test lab tells an outage from a failure of ours.
    assert second or re.match(rf"curl: \(22\) .*\b{code}\b", r.stderr.splitlines()[-1]), r.stderr


@pytest.mark.slow                   # timed wait: curl's --retry-delay 2 (2.8 s; 9.6 s with the stall)
@pytest.mark.wallclock("curl --retry-delay waits 2 s in real time before the retry; curl ends a stall after about 7 s")
@pytest.mark.parametrize("trouble", ["fail_once", "stall_once"])
@pytest.mark.parametrize("failing", ["checksums.txt", GW_DEB])
def test_the_graywolf_downloads_survive_one_broken_answer(tmp_path, flaky_server, failing, trouble):
    assert REAL_CURL, "curl is needed: every supported install has it"
    deb = b"not a real deb: dpkg-deb is a shim"
    flaky_server["files"][f"/v{GW_VERSION}/{GW_DEB}"] = deb
    flaky_server["files"][f"/v{GW_VERSION}/checksums.txt"] = f"{hashlib.sha256(deb).hexdigest()}  {GW_DEB}\n".encode()
    flaky_server[trouble] = f"/v{GW_VERSION}/{failing}"
    shims = tmp_path / "shims"
    _shim(shims, "curl", '#!/bin/bash\na=()\nfor x in "$@"; do [ "$x" = 60 ] && x=1; a+=("$x"); done\n'
                         'exec "$REAL_CURL" "${a[@]}"\n')
    _shim(shims, "dpkg", "#!/bin/sh\necho arm64\n")
    _shim(shims, "dpkg-deb", '#!/bin/sh\nmkdir -p "$3/usr/bin" && cd "$3/usr/bin"'
                             ' && touch graywolf graywolf-modem && chmod 755 graywolf graywolf-modem\n')
    dest = tmp_path / "gw"
    r = subprocess.run(["bash", str(asset_path("scripts/graywolf-fetch.sh")), str(dest), GW_VERSION, "--from-upstream"],
                       capture_output=True, text=True, check=False, timeout=60,
                       env={"PATH": f"{shims}:/usr/bin:/bin", "GRAYWOLF_BASE_URL": flaky_server["base"], "REAL_CURL": REAL_CURL,
                            "TMPDIR": str(tmp_path)})
    assert r.returncode == 0, (r.returncode, r.stderr)
    assert (dest / ".lhpc-graywolf-version").read_text() == f"{GW_VERSION} arm64\n"
    assert flaky_server["hits"][f"/v{GW_VERSION}/{failing}"] == 2


# A curl/wget INVOCATION: the command word at a line start or after `$(`, `|`, `;`, `&`, `&&`, `||`, followed by an
# option. A package name in an apt list or `command -v curl` is not one.
_INVOCATION = re.compile(r"(^|\$\(|[|;&]|&&|\|\|)\s*(curl|wget)\s+-")


def test_every_download_in_the_asset_and_install_scripts_retries_any_error_and_a_stall():
    """Guarded: each curl/wget invocation in lhpc/data/scripts/*.sh and the repo-root *.sh in `_INVOCATION`'s forms
    (the command word at a line start or after `$(`, `|`, `;`, `&`, `&&`, `||`, then an option). Other forms
    (`if curl ...`, the URL before every option) are not seen."""
    scripts = sorted(asset_path("scripts").glob("*.sh")) + sorted(repo_paths.REPO.glob("*.sh"))
    lines = [(p.name, n, line) for p in scripts for n, line in enumerate(p.read_text().splitlines(), 1)
             if not line.lstrip().startswith("#") and _INVOCATION.search(line)]
    assert len(lines) >= 3, lines          # the anchor: the scan sees the known downloads
    missing = [f"{name}:{n}: {line.strip()}" for name, n, line in lines
               if not all(o in line for o in ("--retry-all-errors", "--connect-timeout", "--speed-limit", "--speed-time"))]
    assert not missing, "a download that gives up on an unusual HTTP status, or hangs:\n" + "\n".join(missing)
