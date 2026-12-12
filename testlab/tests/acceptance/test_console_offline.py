"""A console whose binary index is unreachable still answers: the binary Update confirmation of meshtastic (the
page that reads the binary index) and the dashboard each within 15 s. Opt-in (LHPC_OFFLINE_CONSOLE=1): the testlab
job sets it on its acceptance lane, whose reset installed meshtastic from the binary channel. A second console
on the lane's lab runs without the binary mirror and with every proxy variable pointing at a closed loopback
port, so its binary-index fetch (urllib, the console's own environment) is refused at once, as with no network.
Commands run with the runner's own environment (git, curl, pip) do not see the proxy variables and are not covered
here. The second console's start-up check writes the lab's shared update caches; no acceptance test reads them."""
from __future__ import annotations

import os
import time

import pytest
from lhpc_testlab.http_client import Client
from lhpc_testlab.testing import LabServer, free_port

pytestmark = pytest.mark.skipif(os.environ.get("LHPC_OFFLINE_CONSOLE") != "1",
                                reason="offline console check is opt-in: set LHPC_OFFLINE_CONSOLE=1")

_PROXY_VARS = ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")


@pytest.fixture()
def offline_console(lab):
    server = LabServer(lab.root)
    server.env.pop("LHPC_BINARY_MIRROR", None)
    server.env.pop("no_proxy", None)
    server.env.pop("NO_PROXY", None)
    closed = f"http://127.0.0.1:{free_port()}"
    server.env.update(dict.fromkeys(_PROXY_VARS, closed))
    server.start()
    yield Client(server.base)
    server.stop(fakes=False)                # the lane's own console keeps the lab's fakes


def _timed(call):
    started = time.monotonic()                      # wallclock: times a real page request, the claim under test
    result = call()
    return result, time.monotonic() - started       # wallclock: times a real page request, the claim under test


@pytest.mark.slow
@pytest.mark.wallclock("times two real page requests of a real console against the 15 s bound")
def test_with_the_binary_index_unreachable_the_update_confirmation_and_the_dashboard_answer_within_15_s(
        offline_console):
    token = offline_console.csrf("/")
    # timeout=300 > the ~185 s an unbounded index read waits out, so a slow console fails on `took`, not on a timeout
    (status, body), took = _timed(lambda: offline_console.post(
        "/action", {"_csrf": token, "op": "update", "target": "meshtastic", "source": "binary"},
        csrf_from=None, timeout=300))
    assert took < 15, f"the Update confirmation took {took:.0f} s with no network"
    assert status == 200
    assert "could not read" in body, "the confirmation did not try the binary index and say it could not read it"
    (status, _), took = _timed(lambda: offline_console.get("/", timeout=120))
    assert status == 200
    assert took < 15, f"the dashboard took {took:.0f} s with no network"
