"""The console's page pollers keep one request in flight: a poll that is still out is never joined by a second one.
On a box whose network calls hang, a timer that asked again on every tick filled the console's workers with the calls
of one page.

Each page's first poll is answered; from then on its route is held (never answered) and the page's clock is moved
30 s, far past several of its ticks. What is asserted is the number of requests that reached the held route.
"""
from __future__ import annotations

import pytest

RUN = "e" * 32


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


@pytest.mark.parametrize("path, api, setup", [
    ("/auto-install", "/api/auto-install", _auto_install),
    ("/stacks/meshcom/hmac/enable", "/api/hmac-apply", _hmac),
    ("/logs/loraham-kiss-tnc?job=rf-kiss.log", "/api/rflog/loraham-kiss-tnc", _rf_log),
    ("/logs/loraham-kiss-tnc", "/api/logs/loraham-kiss-tnc", _process_log),
], ids=["auto-install", "hmac-apply", "rf-log", "process-log"])
def test_a_page_poller_never_asks_again_while_its_request_is_out(flask_page, monkeypatch, tmp_path, path, api, setup):
    first = setup(monkeypatch, tmp_path)
    page, _posts = flask_page(path=path, api={api: first}, clock=True, installed=("kiss",))
    held = []

    def hold(route):                                                        # from now on: never answered
        held.append(route)
    page.route("**" + api + "*", hold)
    page.route("**/__settled__", lambda route: route.fulfill(status=204, body=""))
    page.clock.run_for(30000)
    assert page.evaluate("() => fetch('/__settled__').then(r => r.status)") == 204   # every earlier request arrived
    assert len(held) == 1, f"{len(held)} requests in flight at once"
