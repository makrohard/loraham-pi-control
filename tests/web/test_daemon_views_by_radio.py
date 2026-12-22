"""The daemon's live views and live settings are addressed by radio (CLEANUP-DESIGN-v13 13.3, WEB-LANE-PLAN-v5 W1):
`/api/daemon/<rid>` (+ `/feed`, `/scan`, `/socket`) and `/radio/<rid>/set/<key>`. Two radios of 433 each answer on their own
CONF socket; a band is no radio (404), and a rid that is no enabled radio of the hardware list is a 404 naming why,
never a 500, and nothing is read for it."""
import threading
from collections import Counter

import pytest
import radios_fixture

from lhpc.core import radios
from lhpc.core.probes.backends import FakeSystem

TWO_433 = (radios.Radio("r1", "a", "uputronics", "433", ce="ce0"), radios.Radio("r2", "b", "uputronics", "433", ce="ce1"),
           radios.Radio("r3", "c", "meshstick-1262", "868", usb_serial="MS654321"),
           radios.Radio("r4", "d", "meshstick-1262", "868", enabled=False, usb_serial="MS123456"))


def _status(rid):
    return f"STATUS ID={rid} BOUND=- RADIO=READY TX=0 TXMODE=MANAGED CADWAIT=1500 CADRSSI=-90\n".encode()


@pytest.fixture
def client(web, tmp_path):
    radios_fixture.write(tmp_path, TWO_433)
    fake = FakeSystem(unix_replies={"/fake/state/loraham/loraconf-r1.sock": _status("r1"), "/fake/state/loraham/loraconf-r2.sock": _status("r2")})
    return web(system=fake.system), fake


@pytest.mark.parametrize("rid", ["r1", "r2"])
def test_each_radio_of_a_shared_band_answers_on_its_own_socket(client, rid):
    c, _fake = client
    r = c.get(f"/api/daemon/{rid}")
    assert r.status_code == 200
    j = r.get_json()
    assert (j["rid"], j["band"], j["ready"], j["status"].get("ID")) == (rid, "433", True, rid)
    s = c.get(f"/api/daemon/{rid}/socket").get_json()
    assert s["rid"] == rid and f"ID={rid}" in s["line"]
    assert c.get(f"/api/daemon/{rid}/feed").get_json()["rid"] == rid


@pytest.mark.parametrize("path", ["/api/daemon/433", "/api/daemon/433/feed", "/api/daemon/433/socket"])
def test_a_band_is_no_radio(client, path):
    c, _fake = client
    r = c.get(path)
    assert r.status_code == 404 and "433" in r.get_json()["error"] and "not in the hardware list" in r.get_json()["error"], r.get_json()


@pytest.mark.parametrize("sub", ["", "/feed", "/socket"])
@pytest.mark.parametrize("rid, why", [("r4", "disabled"), ("r9", "not in the hardware list")])
def test_a_rid_that_is_no_enabled_radio_is_a_404_naming_why(client, sub, rid, why):
    c, fake = client
    r = c.get(f"/api/daemon/{rid}{sub}")
    assert r.status_code == 404 and rid in r.get_json()["error"] and why in r.get_json()["error"], r.get_json()


def test_a_scan_of_a_disabled_radio_is_refused(client, csrf):
    c, _fake = client
    r = c.post("/api/daemon/r4/scan", data={"_csrf": csrf(c)})
    assert (r.status_code, r.get_json()) == (404, {"error": "r4 is disabled"})


def test_a_live_setting_applies_on_that_radio_only(client, csrf):
    c, fake = client
    done = c.post("/radio/r2/set/TXMODE", data={"_csrf": csrf(c), "shown_stack": "", "dp_TXMODE": "DIRECT"})
    assert done.status_code == 302 and "radio=r2" in done.headers["Location"]      # W2: the one selector
    sent = [(path, payload) for path, payload in fake.sent if payload.startswith(b"SET ")]
    assert sent and {path for path, _ in sent} == {"/fake/state/loraham/loraconf-r2.sock"}


def test_a_live_setting_of_a_band_or_a_disabled_radio_is_a_404(client, csrf):
    c, fake = client
    token = csrf(c)
    for path, rid, why in (("/radio/433/set/TXMODE", "433", "not in the hardware list"), ("/radio/r4/set/TXMODE", "r4", "disabled")):
        r = c.post(path, data={"_csrf": token, "shown_stack": "", "dp_TXMODE": "DIRECT"})
        assert r.status_code == 404 and rid in r.get_json()["error"] and why in r.get_json()["error"], r.get_json()
    assert not [p for p, payload in fake.sent if payload[:4] == b"SET "]


def test_the_daemon_panel_and_the_dashboard_address_each_radio(client):
    c, _fake = client
    body = c.get("/stacks?cfg=daemon&radio=r2").get_data(as_text=True)            # W2: ?radio=, no dp=&rid=
    # DAEMON-MONITOR-TREE: the r2 Monitor's views are panels of r2 (was its button row's output window liveout-r2)
    assert 'id="stack-settings-daemon--monitor-status"' in body and 'data-rid="r2" data-kind="status"' in body   # F7
    assert 'data-rid="r2"' in body and 'formaction="/radio/r2/set/TXMODE"' in body and "/radio/r1/set/" not in body
    assert "stack-settings-daemon--433-" not in body and 'data-rid="433"' not in body    # no band-keyed view
    dash = c.get("/").get_data(as_text=True)
    assert 'data-scan-rid="r1"' in dash and 'data-scan-rid="r2"' in dash and "data-scan-band" not in dash


# ---- daemon 1.5.0 (plan v17 §13 A6): /api/daemon/<rid> carries that radio's GET RADIO, Guard A --------------------

class _PerCommand:
    """CONF sockets that answer per command: `replies[path][payload]`; every request is recorded as (path, payload)."""

    def __init__(self, replies):
        self.replies, self.asked = replies, []

    def request(self, path, payload, timeout, maxb):
        self.asked.append((path, payload))
        return self.replies.get(path, {}).get(payload, b"ERR UNKNOWN\n")

    def send(self, *a): ...


def test_the_api_carries_each_radios_own_get_radio_and_asks_only_a_1_5_0_daemon(web, tmp_path):
    radios_fixture.write(tmp_path, TWO_433)
    r2_radio = b"RADIO RADIO=READY MODE=LORA FREQ=433.175 SF=10 BW=125.0 CR=6 PREAMBLE=8 SYNC=0x12 CRC=1 LDRO=1 POWER=17\n"
    sys = FakeSystem().system
    sys.unix = _PerCommand({
        "/fake/state/loraham/loraconf-r1.sock": {b"GET STATUS\n": _status("r1")},                         # a 1.4.2 daemon
        "/fake/state/loraham/loraconf-r2.sock": {b"GET STATUS\n": _status("r2").replace(b"\n", b" RADIOERR=retry\n"),
                                  b"GET RADIO\n": r2_radio}})
    c = web(system=sys)
    r1, r2 = c.get("/api/daemon/r1?radio=1").get_json(), c.get("/api/daemon/r2?radio=1").get_json()   # the RADIO view
    assert r1["radio"] == {} and r2["radio"]["FREQ"] == "433.175" and r2["radio"]["SF"] == "10"
    assert ("/fake/state/loraham/loraconf-r1.sock", b"GET RADIO\n") not in sys.unix.asked          # Guard A: 1.4.2 never asked
    assert ("/fake/state/loraham/loraconf-r2.sock", b"GET RADIO\n") in sys.unix.asked


def test_the_api_carries_each_radios_own_last_received_packet_without_asking_the_radio(web, tmp_path):
    radios_fixture.write(tmp_path, TWO_433)
    for rid, rssi in (("r1", -67), ("r2", -90), ("r3", -50)):
        f = tmp_path / "logs" / rid / "rf-daemon.log"
        f.parent.mkdir(parents=True)
        f.write_text(f'2026-09-12T16:03:44.129Z RX rssi={rssi}.00 snr=13.00 len=1 band=433 hex=2e ascii="."\n')
    sys = FakeSystem().system
    sys.unix = _PerCommand({f"/fake/state/loraham/loraconf-{rid}.sock": {
        b"GET STATUS\n": _status(rid), b"GET STATS\n": f"STATS UPTIME=9 RADIO=READY RX={rx} RXDROPS=0\n".encode()}
        for rid, rx in (("r1", 3), ("r2", 1))})
    c = web(system=sys)
    got = {rid: c.get(f"/api/daemon/{rid}").get_json().get("last_rx", "no field") for rid in ("r1", "r2", "r3")}
    assert got == {"r1": {"rssi": -67, "snr": 13}, "r2": {"rssi": -90, "snr": 13}, "r3": None}         # r3: no daemon
    assert Counter(sys.unix.asked) == Counter({(f"/fake/state/loraham/loraconf-{rid}.sock", cmd): 1 for rid in ("r1", "r2")
                                               for cmd in (b"GET STATUS\n", b"GET STATS\n", b"GET CHANNEL NOSCAN\n")}
                                              | {("/fake/state/loraham/loraconf-r3.sock", b"GET STATUS\n"): 1})


class _StalledRadio(_PerCommand):
    """A 1.5.0 daemon whose `GET RADIO` stalls: the request records that it was entered and is held until `release`
    (at most 3 s), as a daemon that answers late or not at all within the read timeout."""

    def __init__(self, replies):
        super().__init__(replies)
        self.entered, self.release = threading.Event(), threading.Event()

    def request(self, path, payload, timeout, maxb):
        if payload == b"GET RADIO\n":
            self.entered.set()
            self.release.wait(3)
        return super().request(path, payload, timeout, maxb)


def test_a_stalled_get_radio_holds_only_the_radio_views_read_never_an_ordinary_poll(web, tmp_path):
    # G2-LHPCRADIO B1: the dashboard's column and the STATUS/STATS views poll /api/daemon/<rid> without ?radio=1; they
    # send no GET RADIO and so never wait on it; only the Monitor's RADIO view (?radio=1) asks it
    radios_fixture.write(tmp_path, TWO_433)
    r2 = "/fake/state/loraham/loraconf-r2.sock"
    sys = FakeSystem().system
    sys.unix = _StalledRadio({r2: {b"GET STATUS\n": _status("r2").replace(b"\n", b" RADIOERR=retry\n"),
                                   b"GET RADIO\n": b"RADIO RADIO=READY MODE=LORA FREQ=433.175 SF=10 BW=125.0 CR=6 "
                                                   b"PREAMBLE=8 SYNC=0x12 CRC=1 LDRO=1 POWER=17\n"}})
    c = web(system=sys)
    for url in ("/api/daemon/r2", "/api/daemon/r2?radio=0"):
        j = c.get(url).get_json()
        assert j["reachable"] and j["status"]["RADIOERR"] == "retry" and j["radio"] == {}, (url, j)
    assert not sys.unix.entered.is_set() and (r2, b"GET RADIO\n") not in sys.unix.asked, sys.unix.asked
    sys.unix.release.set()
    assert c.get("/api/daemon/r2?radio=1").get_json()["radio"]["FREQ"] == "433.175"
    assert sys.unix.entered.is_set()
