"""The flagship chain: fake daemon -> REAL kiss TNC -> (REAL graywolf where dpkg-deb
exists) with real frame round-trips both directions, driven end-to-end through the real
executable and the real HTTP console. Slow (network clone + gcc build) — one ordered
module holding the built chain, torn down at the end."""
from __future__ import annotations

import json
import shutil
import socket
import time

import pytest
from lhpc_testlab.release import (
    GRAYWOLF_UI,
    KISS_TCP,
    MESHCORE_COMPANION,
    plugin_manager_pids,
    unmarked_lhpc,
    wait_http,
    wait_tcp,
)
from lhpc_testlab.testing import named, port_of, run_lab, run_lhpc, running


def _kiss_serving() -> bool:
    """True when kiss's KISS/TCP listener accepts a connection RIGHT NOW — a one-shot functional
    liveness probe that does not depend on lhpc's /proc-based status."""
    try:
        socket.create_connection(("127.0.0.1", KISS_TCP), timeout=5).close()  # rule-4: lab-local server
        return True
    except OSError:
        return False


def _foreign_daemons(env) -> list:
    """The loraham_daemon processes on this host that are not this lab's (DEC-W384ap): the product reads every
    loraham_daemon host-wide as the radio's holder, so another lab's daemon makes boot restore refuse ours. A daemon
    is recognised as lhpc does (any argv token named loraham_daemon: a lab's runs as `python3 .../loraham_daemon`), and
    it is this lab's only when its group is an owned record the product itself proves live (Lifecycle.verify_owned,
    under the lab's boot id; DEC-W384au: a reused pid or group never counts)."""
    import os
    import posixpath
    from pathlib import Path
    from unittest import mock

    from lhpc.core.paths import Paths
    from lhpc.core.services import ControllerService
    with mock.patch.dict(os.environ, {"LHPC_BOOT_ID_FILE": env["LHPC_BOOT_ID_FILE"]}):
        life = ControllerService(paths=Paths(runtime_root=Path(env["LHPC_RUNTIME_ROOT"])))._lifecycle()
        valid, _issues, _state = life.owned_inventory()
        own = {rec.get("pgid") for rec in valid if life.verify_owned(rec)[0]}
    out = []
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            with open(f"/proc/{d}/cmdline", "rb") as fh:
                argv = [t.decode(errors="replace") for t in fh.read().split(b"\0") if t]
            if any(posixpath.basename(t) == "loraham_daemon" for t in argv) and os.getpgid(int(d)) not in own:
                out.append(int(d))
        except OSError:
            continue                                       # gone meanwhile
    return out


def _gps_feed_log(root) -> str:
    """The gps feed's own log (its exit reason) for a failed start, its last 2 KB; read only on a failure (DEC-W384au):
    an unreadable or missing log is named as missing evidence, never an error of its own."""
    logs = sorted((root / "logs").glob("start-meshcore-gps-*.log"))
    if not logs:
        return "--- no gps feed log"
    try:
        with open(logs[-1], "rb") as fh:
            fh.seek(max(0, fh.seek(0, 2) - 2048))
            return f"--- {logs[-1].name} (last 2 KB)\n" + fh.read().decode(errors="replace")
    except OSError as exc:
        return f"--- {logs[-1].name} unavailable ({exc})"


@pytest.fixture(scope="module")
def chain(lab):
    """Install+build+start kiss over the fake daemon; stop everything afterwards."""
    run_lhpc(lab.env, "install", "kiss", "--yes", check=True, timeout=600)
    run_lhpc(lab.env, "build", "kiss", "--yes", check=True, timeout=600)
    run_lhpc(lab.env, "stack", "start", named(lab.env, "kiss"), "--yes", check=True, timeout=300)
    yield lab
    # every running instance (testing.running): one named daemon left the other radio's running after the module,
    # and a live lab daemon on this host's /tmp sockets breaks the next lab's reset
    for sid in ("kiss", "daemon"):
        for key in running(lab.env, sid):
            run_lhpc(lab.env, "stack", "stop", key, "--yes", timeout=300)


@pytest.mark.slow
@pytest.mark.wallclock("waits for the real lab's TX log, bounded")
def test_kiss_rx_and_tx_round_trip(chain):
    """Injected APRS frame -> fake daemon framed RX -> real kiss TNC -> valid AX.25/KISS
    on TCP 8001; the same frame written back is a TX the fake daemon captures."""
    s = socket.create_connection(("127.0.0.1", KISS_TCP), timeout=10)  # rule-4: lab-local server
    s.settimeout(15)
    run_lab(chain.env, "inject", "433", "aprs-position", check=True)
    data = s.recv(1024)
    assert data[:2] == b"\xc0\x00" and data.endswith(b"\xc0")     # KISS data frame
    assert bytes(b >> 1 for b in data[2:8]) == b"APDR16"  # AX.25 dest
    assert bytes(b >> 1 for b in data[9:15]) == b"DL0LAB"
    assert b"Test Lab mobile" in data
    tx_log = chain.root / "state" / "testlab" / "tx.jsonl"
    before = tx_log.read_text().count("\n") if tx_log.exists() else 0
    s.sendall(data)                                # loop it back as a transmit
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        lines = tx_log.read_text().splitlines() if tx_log.exists() else []
        if len(lines) > before:
            break
        time.sleep(0.3)
    assert len(lines) > before
    last = json.loads(lines[-1])
    assert last["result"] == "OK" and "DL0LAB-9>APDR16" in last["text"]
    s.close()


@pytest.mark.slow
def test_kiss_stop_restart_and_status(chain):
    run_lhpc(chain.env, "stack", "restart", named(chain.env, "kiss"), "--yes", check=True, timeout=300)
    assert wait_tcp(KISS_TCP, 120), "kiss not serving on 8001 after restart"


@pytest.mark.slow
@pytest.mark.wallclock("waits for the real graywolf's packet list, bounded")
def test_graywolf_shows_injected_station(chain):
    """Real graywolf consumes the chain and its REAL web UI shows the injected
    station. Needs dpkg-deb (Debian containers — the devcontainer/CI always has it)."""
    if not shutil.which("dpkg-deb"):
        pytest.skip("dpkg-deb not installed (graywolf fetch unpacks a .deb)")
    import urllib.error
    import urllib.request  # rule-4: lab-local server
    unmarked_lhpc(chain.env, "install:graywolf", "install", "graywolf", "--yes", timeout=900)
    unmarked_lhpc(chain.env, "build:graywolf", "build", "graywolf", "--yes", timeout=900)
    run_lhpc(chain.env, "stack", "start", named(chain.env, "graywolf"), "--yes", check=True, timeout=300)
    try:
        assert wait_http(f"http://127.0.0.1:{GRAYWOLF_UI}/", 120, accept=(200, 401, 403)), \
            "graywolf's UI never answered on 8080"
        # authenticate exactly like the production provision step: the generated admin
        # password lives in the instance's state/<rid>/graywolf (0600, K4b), sessions ride a cookie jar
        import http.cookiejar
        rid = named(chain.env, "graywolf").partition("@")[2]
        pw = (chain.root / "state" / rid / "graywolf" / "graywolf-admin.txt").read_text().strip()
        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))  # rule-4: lab-local server
        login = urllib.request.Request(  # rule-4: lab-local server
            f"http://127.0.0.1:{GRAYWOLF_UI}/api/auth/login",
            data=json.dumps({"username": "admin", "password": pw}).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        opener.open(login, timeout=10).read()
        run_lab(chain.env, "inject", "433", "aprs-position", check=True)
        # The pinned graywolf's packet list. One endpoint, polled until the frame has travelled
        # the chain; a 404 is retried (the API is not up before the UI is), any other HTTP error
        # is graywolf refusing or breaking and must surface, not be retried into a timeout.
        found = False
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline and not found:
            try:
                raw = opener.open(f"http://127.0.0.1:{GRAYWOLF_UI}/api/packets?limit=50",
                                  timeout=5).read()
                found = b"DL0LAB" in raw
            except urllib.error.HTTPError as exc:
                if exc.code != 404:
                    raise
            except OSError:
                pass
            time.sleep(2)
        assert found, "injected station never appeared in graywolf's packet list"
    finally:
        run_lhpc(chain.env, "stack", "stop", named(chain.env, "graywolf"), "--yes", timeout=300)


@pytest.mark.slow
def test_meshcore_real_process_over_fake_868(chain):
    """The real MeshCore host (python venv) starts against the fake 868 daemon and serves its
    companion port, and stops verified — the second real stack family on the chain. The
    release lane proves the same start at release time; this runs on every push."""
    unmarked_lhpc(chain.env, "install:meshcore", "install", "meshcore", "--yes", timeout=900)
    unmarked_lhpc(chain.env, "build:meshcore", "build", "meshcore", "--yes", timeout=900)
    r = run_lhpc(chain.env, "stack", "start", named(chain.env, "meshcore"), "--yes", timeout=300)
    try:
        # DEC-W384aq: a failed start names itself: the whole `stack start` output and the gps feed's own log
        # (its exit reason), never a cut repr
        assert r.returncode == 0, (f"stack start meshcore failed\n--- stdout (last 4000)\n{r.stdout[-4000:]}\n"
                                   f"--- stderr (last 4000)\n{r.stderr[-4000:]}\n{_gps_feed_log(chain.root)}")
        port = port_of(chain.env, "meshcore", MESHCORE_COMPANION)          # meshcore@<rid>'s own (DEC-W348)
        assert wait_tcp(port, 180), f"MeshCore companion never opened TCP {port}"
        # chat mode runs no repeater and therefore no plugin manager (the repeater roles are
        # proven with it in the release lane)
        assert plugin_manager_pids(chain.root) == [], "a plugin manager beside a chat node"
    finally:
        run_lhpc(chain.env, "stack", "stop", named(chain.env, "meshcore"), "--yes", timeout=300)


@pytest.mark.slow
def test_meshcom_starts_on_the_prebuilt_image(chain):
    """meshcom's emulated radio (qemu-system-xtensa) is baked into the lab image; where
    the binary exists the REAL stack builds its firmware and starts. Elsewhere the
    production requirement gate refuses with its own hint — skip with that truth."""
    # Both are baked into the lab image; requiring BOTH keeps a skewed/older image a
    # SKIP (image publishes race the lane on the same push) instead of a red lane.
    import os
    import platform
    if platform.machine() not in ("aarch64", "arm64", "x86_64"):
        pytest.skip("meshcom uses our binary (lhpc-binaries: aarch64, x86_64) — not on "
                    f"{platform.machine()}")
    if os.environ.get("LHPC_CHAIN_HEAVY") != "1":
        pytest.skip("meshcom ESP32 boot is opt-in (LHPC_CHAIN_HEAVY=1) — validate on a "
                    "native lab; reset already installed the binary")
    # reset already installed meshcom via --source binary; just release 433 and start.
    run_lhpc(chain.env, "stack", "stop", named(chain.env, "kiss"), "--yes", timeout=300)
    r = run_lhpc(chain.env, "stack", "start", named(chain.env, "meshcom"), "--yes", timeout=600)
    try:
        assert r.returncode == 0, (r.stdout[-1500:], r.stderr[-500:])
    finally:
        run_lhpc(chain.env, "stack", "stop", named(chain.env, "meshcom"), "--yes", timeout=300)


@pytest.mark.slow
def test_simulated_reboot_restores_running_stacks(chain):
    """With kiss running, a simulated reboot kills it, advances the boot id, and the
    production boot restore brings the previously-running stacks back (its journal says so;
    no operator-stop tombstone)."""
    # Verify kiss by its REAL endpoint (the KISS/TCP listener on 8001), not by lhpc's
    # status string: proof-based /proc ownership is unreliable under nested-qemu (a running
    # stack can read as "stopped"), so a functional probe is the faithful check on every
    # arch. Precondition — bring the chain up operator-style: the fake daemon (provider)
    # FIRST, then kiss (lhpc does not auto-cascade providers; earlier tests here consume the
    # same daemon on 868 and leave it stopped). Only (re)start when kiss is not already
    # serving, so we never spawn a duplicate that collides on port 8001.
    if not _kiss_serving():
        run_lhpc(chain.env, "stack", "start", named(chain.env, "daemon"), "--yes", timeout=200)
        run_lhpc(chain.env, "stack", "start", named(chain.env, "kiss"), "--yes", timeout=300)
    assert wait_tcp(KISS_TCP, 120), "kiss not serving on 127.0.0.1:8001 before reboot"
    before = (chain.root / "state" / "testlab" / "host" / "boot_id").read_text().strip()
    foreign = _foreign_daemons(chain.env)
    assert not foreign, (f"foreign loraham_daemon pid {foreign} present (another lab on this host): boot restore "
                         "would refuse this lab's daemon")
    run_lab(chain.env, "_power", "--kind", "reboot", check=True, timeout=300)
    after = (chain.root / "state" / "testlab" / "host" / "boot_id").read_text().strip()
    assert after != before                                   # boot advanced
    # The PRODUCTION boot restore ran on the new boot and brought kiss back.
    journal = json.loads((chain.root / "state" / "boot-restore.json").read_text())
    assert journal["boot_id"] == after
    key = named(chain.env, "kiss")                            # K4b: journal items and tombstones are per instance
    kiss = [i for i in journal["items"] if i.get("target") == key]
    assert kiss and kiss[0]["state"] == "succeeded", (kiss[0].get("result", kiss[0]) if kiss else journal)
    # reboot must not OPERATOR-stop kiss — a reboot is not an explicit stop, so it writes
    # no per-stack tombstone for kiss (boot-restore may then bring it back). Check kiss
    # specifically: the stop-intent/ dir may hold other stacks' tombstones (e.g. meshcore,
    # operator-stopped by an earlier test in this shared module).
    assert not any((chain.root / "state" / "stop-intent" / f"{k}.json").exists() for k in ("kiss", key)), \
        "reboot wrongly left a kiss operator-stop tombstone"
    assert wait_tcp(KISS_TCP, 90), "kiss not serving on 127.0.0.1:8001 after reboot (restore)"
