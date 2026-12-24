"""The trusted-host / DNS-rebinding policy must be enforced in EVERY serving mode — including the
plain interactive loopback-HTTP console (not only productive/HTTPS). A rebinding hostname is rejected
with 400 before any session, CSRF, or mutation, and the client-supplied X-Forwarded-Host is ignored.
"""

from pathlib import Path

import pytest

from read_only_guard import ReadOnlyGuard
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService


def _client(web, tmp_path: Path, guard: bool = False):
    def factory():
        svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
        return ReadOnlyGuard(svc) if guard else svc
    c = web(service_factory=factory)
    c.application.config["SESSION_COOKIE_SECURE"] = False   # interactive plain-HTTP console (the risky mode)
    return c


# --- rebinding rejection in interactive mode ------------------------------------------------------

def test_interactive_console_rejects_rebinding_host(tmp_path, web):
    c = _client(web, tmp_path)
    r = c.get("/", headers={"Host": "evil.example"})
    assert r.status_code == 400
    assert b"evil.example" in r.data           # bounded, text/plain — no HTML reflection
    assert b"<" not in r.data                  # not reflected into markup


def test_post_cannot_mutate_config_through_hostile_host(tmp_path, web, csrf):
    c = _client(web, tmp_path, guard=True)            # a writing entry reached = test failure
    token = csrf(c)                            # obtained via a legitimate (localhost) request
    r = c.post("/action", data={"_csrf": token, "op": "start", "target": "daemon"},
               headers={"Host": "attacker.rebind"})
    assert r.status_code == 400                 # rejected in before_request, before dispatch
    assert b"attacker.rebind" in r.data and b"<" not in r.data   # the host check's own text/plain answer


# --- legitimate loopback forms accepted -----------------------------------------------------------

def test_loopback_forms_are_accepted(tmp_path, web):
    c = _client(web, tmp_path)
    for host in ("localhost", "127.0.0.1", "127.0.0.1:8770", "[::1]", "[::1]:9443"):
        assert c.get("/", headers={"Host": host}).status_code == 200, host


# --- empty / missing Host rejected ----------------------------------------------------------------

def test_empty_host_is_rejected(tmp_path, web):
    c = _client(web, tmp_path)
    assert c.get("/", headers={"Host": ""}).status_code == 400


# --- X-Forwarded-Host is never trusted ------------------------------------------------------------

def test_x_forwarded_host_is_not_trusted(tmp_path, web):
    c = _client(web, tmp_path)
    # A hostile real Host with a spoofed X-Forwarded-Host claiming loopback must STILL be rejected —
    # enforcement keys on the real Host, never the forwarded header.
    r = c.get("/", headers={"Host": "evil.example", "X-Forwarded-Host": "localhost"})
    assert r.status_code == 400


# --- an unreadable local.toml: the names it allows are unknown ------------------------------------

EXPOSED = '[webserver]\nremote_exposed = true\nbind = "0.0.0.0"\n'


@pytest.mark.parametrize("fault, on_the_box", [("[operator\n", 200), ('[network]\nap_cidr = "no-subnet"\n', 409)],
                         ids=["syntax-error", "bad-ap-subnet"])
def test_an_unreadable_config_is_named_as_the_reason_to_a_remote_browser(tmp_path, web, fault, on_the_box):
    local = tmp_path / "config" / "local.toml"
    local.parent.mkdir(parents=True)
    lan = {"Host": "192.0.2.5:8443"}
    local.write_text(EXPOSED)
    assert _client(web, tmp_path).get("/", headers=lan).status_code == 200
    local.write_text(EXPOSED + fault)
    c = _client(web, tmp_path)
    for host in (lan, {"Host": "evil.example"}):               # a name is refused too: only the reason differs
        r = c.get("/", headers=host)
        body = r.get_data(as_text=True)
        assert r.status_code == 409 and r.mimetype == "text/plain", host
        assert "malformed" in body and "dns_sans" not in body
    # On the box itself the check lets the page decide, as before the fault.
    for page in ("/", "/stacks"):
        assert c.get(page, headers={"Host": "localhost"}).status_code == on_the_box, page
