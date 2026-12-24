"""The automatic login page (meshcore_host/login.py) on openHop's own token maker and web server library."""
from __future__ import annotations

import hashlib
import hmac
import io
import json
from pathlib import Path
from wsgiref.util import setup_testing_defaults

import pytest
from meshcore_host import login

SECRET = "j" * 64
NOW = 1_800_000_000


def _ticket(expiry=NOW + 30, nonce="ab" * 16, secret=SECRET, label=b"lhpc-login\0"):
    signed = f"{expiry}.{nonce}"
    return f"{signed}.{hmac.new(secret.encode(), label + signed.encode(), hashlib.sha256).hexdigest()}"


@pytest.fixture
def clock(monkeypatch):
    now = [NOW]
    monkeypatch.setattr(login.time, "time", lambda: now[0])
    return now


def test_a_ticket_is_good_once_and_until_its_expiry(clock):
    tickets = login.Tickets(SECRET)
    assert tickets.redeem(_ticket()) is True
    assert tickets.redeem(_ticket()) is False
    clock[0] = NOW + 29
    assert tickets.redeem(_ticket()) is False                # still remembered as used
    assert tickets.redeem(_ticket(nonce="cd" * 16)) is True
    clock[0] = NOW + 30
    assert tickets.redeem(_ticket(nonce="ef" * 16)) is False


@pytest.mark.parametrize("ticket", ["", ".", "..", "1.2.3", _ticket(secret="k" * 64), _ticket(label=b""),
                                    _ticket().replace(str(NOW + 30), str(NOW + 90)), _ticket() + "0"])
def test_a_ticket_lhpc_did_not_sign_is_refused(clock, ticket):
    assert login.Tickets(SECRET).redeem(ticket) is False


@pytest.fixture
def site(clock):
    """`call(method, path, body)` -> (status, headers, body), on the page mounted as the host mounts it."""
    cherrypy = pytest.importorskip("cherrypy")
    jwt_handler = pytest.importorskip("repeater.web.auth.jwt_handler")
    before = dict(cherrypy.tree.apps)
    login.mount(SECRET)
    handler = jwt_handler.JWTHandler(SECRET)
    cherrypy.config["jwt_handler"] = handler

    def call(method, path, body=b""):
        environ, seen = {}, []
        setup_testing_defaults(environ)
        environ.update({"REQUEST_METHOD": method, "PATH_INFO": path, "wsgi.input": io.BytesIO(body),
                        "CONTENT_LENGTH": str(len(body)), "CONTENT_TYPE": "text/plain", "REMOTE_ADDR": "127.0.0.1"})
        out = b"".join(cherrypy.tree(environ, lambda status, headers, exc=None: seen.append((status, headers))))
        return int(seen[0][0].split()[0]), dict(seen[0][1]), out
    call.handler = handler
    yield call
    cherrypy.tree.apps.clear()
    cherrypy.tree.apps.update(before)
    cherrypy.config.pop("jwt_handler", None)


def _post(site, **body):
    return site("POST", "/lhpc/login/exchange", json.dumps(body).encode())


def test_the_exchange_answers_openhops_own_token_once(site, monkeypatch):
    monkeypatch.undo()                                       # openHop's token check reads the real clock
    ticket = _ticket(expiry=int(login.time.time()) + 30)
    status, headers, body = _post(site, ticket=ticket, client_id="1700000000000-abc")
    assert status == 200 and headers["Cache-Control"] == "no-store"
    payload = site.handler.verify_jwt(json.loads(body)["token"])
    assert (payload["sub"], payload["client_id"]) == ("admin", "1700000000000-abc")
    assert _post(site, ticket=ticket, client_id="1700000000000-abc")[0] == 403


@pytest.mark.parametrize("body", [
    b"", b"[]", b"{}", b"\xff", json.dumps({"ticket": 1, "client_id": "a"}).encode(),
    json.dumps({"ticket": _ticket(), "client_id": None}).encode(),
    json.dumps({"ticket": _ticket(), "client_id": "a\nb"}).encode(),
    json.dumps({"ticket": _ticket(), "client_id": ""}).encode(),
    json.dumps({"ticket": _ticket(secret="k" * 64), "client_id": "a"}).encode()])
def test_a_bad_exchange_is_refused_without_a_token(site, body):
    status, _, out = site("POST", "/lhpc/login/exchange", body)
    assert status == 403 and b"token" not in out


def test_a_get_never_exchanges(site):
    assert site("GET", "/lhpc/login/exchange")[0] == 405


def test_the_page_refuses_to_open_in_a_frame(site):
    """Another site that frames the console's link would hold openHop's dashboard, logged in."""
    assert site("GET", "/lhpc/login")[1]["X-Frame-Options"] == "DENY"


def test_the_page_uses_the_names_openhops_dashboard_reads(site):
    """The page stores the token and the client id where the pinned dashboard looks for them."""
    import repeater
    status, headers, page = site("GET", "/lhpc/login")
    assert status == 200 and headers["Cache-Control"] == "no-store" and headers["Content-Type"].startswith("text/html")
    scripts = "".join(p.read_text(encoding="utf-8")
                      for p in (Path(repeater.__file__).parent / "web" / "html" / "assets").glob("*.js"))
    for name in ("pymc_jwt_token", "pymc_client_id"):
        assert f'"{name}"' in page.decode() and name in scripts, name
