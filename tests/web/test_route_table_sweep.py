"""The console's whole route table, in process: every GET rule without arguments renders, every POST rule
refuses a request without the CSRF token with 400, and the same POST with a valid token gets past that check.

The rules come from the app's own url_map, so a new route is swept too. With a valid token the service stops
the request at its first use after the read-only stack lookups (`_Reached`), so no action runs on the test host.
"""
import pytest

from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService

pytestmark = pytest.mark.contract

# GET rules that answer other than 200, with the reason; every other GET rule without arguments renders (200).
_GET_ANSWER = {
    "/console/restart": 302,             # a GET never restarts: back to Home
    "/firewall/configure": 302,          # a GET never configures: back to the firewall row
    "/self-update/apply": 302,           # a GET never applies
    "/stacks/loraham-pi-control": 302,   # its web server settings are a row of the stacks page
    "/webserver/ca.crt": 404,            # no server CA yet in a fresh runtime root
}
# A value each path argument's route serves; the clock route's two arguments only as a pair.
_ARG = {"<sid>": "meshcom", "<stack_id>": "meshcore", "<target>": "daemon", "<band>": "433", "<rid>": "r1",
        "<label>": "labx", "<action>": "enable", "<op>": "start", "<kind>": "reboot", "<name>": "x",
        "<key>": "TXMODE"}
_WHOLE = {"/clock/<op>/<what>": "/clock/sync/on"}
# The fields a POST needs before it uses the service; without them it answers by itself (a redirect or a 400).
_FORM = {
    "/attention/dismiss": {"set": "attention:" + "0" * 16},
    "/doctor/repair-integration": {"confirmed": "yes"},
    "/stacks/<stack_id>/daemon-params": {"radio": "r1"},
    "/stacks/<stack_id>/daemon-params/apply": {"radio": "r1"},
    "/stacks/<stack_id>/daemon-params/reset": {"radio": "r1"},
    "/hardware/detect": {"kind": "radio", "rid": "r1"},
    "/webserver/cert": {"op": "issue", "label": "x"},
    "/webserver/reset": {"confirm_phrase": "reset"},
}


class _Reached(BaseException):
    """A POST got past the CSRF check to the service. BaseException: no `except Exception` in a view or Flask
    catches it, so the view stops there."""


class _Trip:
    """The real service for GETs (the token's page); during a POST its first use after the read-only stack lookups
    raises `_Reached`."""

    def __init__(self, svc):
        self._svc, self.armed = svc, False

    def __getattr__(self, name):
        if self.armed and name not in ("stack", "stack_of"):   # the read-only lookups before a CSRF check
            raise _Reached(name)
        return getattr(self._svc, name)


def _rules(client, method):
    return sorted(r.rule for r in client.application.url_map.iter_rules()
                  if r.endpoint != "static" and method in (r.methods or ()))


def _post_path(rule):
    path = _WHOLE.get(rule, rule)
    for arg, value in _ARG.items():
        path = path.replace(arg, value)
    assert "<" not in path, f"no value for an argument of {rule}: add one to _ARG"
    return path


@pytest.fixture
def tripped(web, tmp_path):
    trip = _Trip(ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path)))
    client = web(service_factory=lambda: trip)
    from flask import request

    # registered after the app's own before_request hooks, so it runs last, right before the view
    client.application.before_request(lambda: setattr(trip, "armed", request.method == "POST"))
    client.application.teardown_request(lambda exc: setattr(trip, "armed", False))
    return client


def test_every_get_route_without_arguments_renders(web):
    c = web()
    rules = [r for r in _rules(c, "GET") if "<" not in r]
    assert set(_GET_ANSWER) <= set(rules), "an entry of _GET_ANSWER names no GET rule any more"
    got = {r: c.get(r).status_code for r in rules}
    assert {r: s for r, s in got.items() if s != _GET_ANSWER.get(r, 200)} == {}


def test_every_post_route_refuses_a_request_without_the_csrf_token(web):
    # exactly 400 for an empty form: a 404, a redirect or a form refusal other than 400 here shows a CSRF check
    # placed behind the route's own checks (the stack lookups before it use a known id)
    c = web()
    rules = _rules(c, "POST")
    assert set(_FORM) <= set(rules), "an entry of _FORM names no POST rule any more"
    got = {r: c.post(_post_path(r)).status_code for r in rules}
    assert {r: s for r, s in got.items() if s != 400} == {}


def test_every_post_route_with_a_valid_token_gets_past_the_csrf_check(tripped, csrf):
    token = csrf(tripped)
    assert token
    rules = _rules(tripped, "POST")
    assert set(_FORM) <= set(rules), "an entry of _FORM names no POST rule any more"
    answered = {}
    for r in rules:
        try:
            answered[r] = tripped.post(_post_path(r), data={"_csrf": token, **_FORM.get(r, {})}).status_code
        except _Reached:
            pass
    assert answered == {}, "these POSTs answered without using the service"
