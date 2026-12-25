"""The console's page pollers keep one request in flight: a poll that is still out is never joined by a second one.
On a box whose network calls hang, a timer that asked again on every tick filled the console's workers with the calls
of one page.

A poller's route is held (never answered) once its page is loaded, the page's clock is moved past several of its ticks,
and the tab comes back to the front, which asks at once where no request is out. What is asserted is the number of
requests that reached the held route.
"""
from __future__ import annotations

import pytest

RUN = "e" * 32
FIX = {"source": "gpsd", "state": "3d", "label": "3D fix", "lat": 48.1, "lon": 11.6, "nmea_ok": True}
QUIET = {"/api/gps": FIX, "/api/dash-signature": None, "/api/daemon/r1": {"reachable": False}, "/api/daemon/r3": {"reachable": False}}


def _auto_install(monkeypatch, tmp_path):
    from lhpc.core import auto_install as ai
    from lhpc.core.paths import Paths
    from lhpc.core.services import ControllerService
    m = ai.new_marker(RUN, "install", "pinned", False, False, [{"id": "daemon"}])
    m.update(state="running")
    assert ai.write_marker(Paths(runtime_root=tmp_path), m)
    monkeypatch.setattr(ControllerService, "log_running", lambda self, *a, **k: True)   # the run's job is alive
    return {"run_id": RUN, "running": True, "state": {"state": "running", "stacks": []}, "log": {"offset": 0}}


def _hmac(monkeypatch, tmp_path):
    from lhpc.core.services import ControllerService
    monkeypatch.setattr(ControllerService, "hmac_applies", lambda self, sid: True)
    monkeypatch.setattr(ControllerService, "hmac_apply_status", lambda self: {
        "run_id": RUN, "sid": "meshcom", "action": "enable", "phase": "running", "steps": []})
    return {"run_id": RUN, "state": {"phase": "running", "steps": []}, "log": {"offset": 0}}


def _rf_log(monkeypatch, tmp_path):
    (tmp_path / "logs").mkdir(exist_ok=True)
    (tmp_path / "logs" / "rf-kiss.log").write_text(
        '2026-09-12T16:00:00.000Z RX rssi=-90.00 snr=2.00 len=3 hex=aabbcc ascii="..."\n')
    return {"records": [], "running": True}


def _process_log(monkeypatch, tmp_path):
    return {"lines": ["one"], "running": True}


def _gps(monkeypatch, tmp_path):
    return FIX


def _nmea(monkeypatch, tmp_path):
    return {"lines": ["$GPGGA,1"]}


def _nothing(monkeypatch, tmp_path):
    return {}


def _open_nmea_pane(page):
    page.wait_for_function("() => document.getElementById('gps-mon-state').textContent === '3D fix'", timeout=15000)
    page.click("#gps-nmea-btn")
    page.click("#gps-nmea-close")                                           # opened again while the first one is out
    page.click("#gps-nmea-btn")


def _managed_open(page):
    page.evaluate("() => { for (const id of ['sysbox', 'sys-managed']) document.getElementById(id).open = true; }")


@pytest.mark.parametrize("path, api, setup, then", [
    ("/auto-install", "/api/auto-install", _auto_install, None),
    ("/stacks/meshcom/hmac/enable", "/api/hmac-apply", _hmac, None),
    ("/logs/loraham-kiss-tnc?job=rf-kiss.log", "/api/rflog/loraham-kiss-tnc", _rf_log, None),
    ("/logs/loraham-kiss-tnc", "/api/logs/loraham-kiss-tnc", _process_log, None),
    ("/stacks?open=gps", "/api/gps", _gps, None),
    ("/stacks?open=gps", "/api/gps/nmea", _nmea, _open_nmea_pane),
    ("/stacks/controller/menu/time-row", "/api/gps", _gps, None),
    ("/", "/api/system", _nothing, _managed_open),
    ("/", "/api/gps", _gps, _managed_open),
    ("/", "/api/health", _nothing, None),
    ("/", "/api/tasks", _nothing, None),
], ids=["auto-install", "hmac-apply", "rf-log", "process-log", "gps-monitor", "nmea-pane", "time-gnss", "system", "system-gnss",
        "system-folded", "task-banner"])
def test_a_page_poller_never_asks_again_while_its_request_is_out(flask_page, monkeypatch, tmp_path, path, api, setup, then):
    first = setup(monkeypatch, tmp_path)
    page, _posts = flask_page(path=path, api={**QUIET, api: first}, clock=True, installed=("kiss",))
    held = []

    def hold(route):                                                        # from now on: never answered
        held.append(route)
    page.route("**" + api + "*", hold)
    page.route("**/__settled__", lambda route: route.fulfill(status=204, body=""))
    if then:
        then(page)
    page.clock.run_for(130000)                                              # the folded System box asks once a minute
    page.evaluate("() => document.dispatchEvent(new Event('visibilitychange'))")        # the tab is in front again
    assert page.evaluate("() => fetch('/__settled__').then(r => r.status)") == 204   # every earlier request arrived
    assert len(held) == 1, f"{len(held)} requests in flight at once"
