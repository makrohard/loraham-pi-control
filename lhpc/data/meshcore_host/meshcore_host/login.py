"""Automatic login from the LHPC console (docs/openhop-on-lhpc.md, "Automatic login").

The console opens `/lhpc/login#<ticket>`; the page posts the ticket to `/lhpc/login/exchange` and stores openHop's login
token where openHop's dashboard keeps its own. LHPC makes the ticket (lhpc/core/openhop_store.py `login_ticket`).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import threading
import time

PATH = "/lhpc/login"
# openHop logs the start of the client id, so only plain ids pass.
_CLIENT_ID = re.compile(r"[\w.-]{1,64}", re.ASCII)
_MAX_BODY = 1024

_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>openHop login</title></head>
<body><p>Opening openHop ...</p><noscript><a href="/">Open openHop</a></noscript>
<script>
(async () => {
  const ticket = location.hash.slice(1);
  history.replaceState(null, "", location.pathname);
  try {
    let id = localStorage.getItem("pymc_client_id");
    if (!id) {
      id = `${Date.now()}-${Math.random().toString(36).substring(2, 15)}`;
      localStorage.setItem("pymc_client_id", id);
    }
    const answer = await fetch("/lhpc/login/exchange", {method: "POST", body: JSON.stringify({ticket, client_id: id})});
    if (answer.ok) localStorage.setItem("pymc_jwt_token", (await answer.json()).token);
  } finally {
    location.replace("/");
  }
})();
</script></body></html>
"""


class Tickets:
    """Checks the console's tickets `<expiry>.<nonce>.<mac>`; each is good once, until its expiry."""

    def __init__(self, secret: str):
        self._secret = secret.encode()
        self._used: dict[str, int] = {}                    # mac -> expiry
        self._lock = threading.Lock()

    def redeem(self, ticket: str) -> bool:
        signed, _, mac = ticket.rpartition(".")
        want = hmac.new(self._secret, b"lhpc-login\0" + signed.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(mac.encode(), want.encode()):
            return False
        now, expiry = time.time(), int(signed.partition(".")[0])
        with self._lock:
            self._used = {m: e for m, e in self._used.items() if e > now}
            if expiry <= now or mac in self._used:
                return False
            self._used[mac] = expiry
        return True


class LoginPage:
    """The two routes under PATH. CherryPy is imported where it is used: it comes with openHop, in the stack venv."""

    def __init__(self, secret: str):
        self._tickets = Tickets(secret)

    def index(self):
        return _PAGE

    def exchange(self):
        import cherrypy
        if cherrypy.request.method != "POST":
            raise cherrypy.HTTPError(405)
        try:
            body = json.loads(cherrypy.request.body.read(_MAX_BODY))
            ticket, client_id = body["ticket"], body["client_id"]
            good = bool(_CLIENT_ID.fullmatch(client_id)) and self._tickets.redeem(ticket)
        except (ValueError, KeyError, TypeError, AttributeError):
            good = False
        if not good:
            raise cherrypy.HTTPError(403, "The login link is not valid any more")
        # openHop makes the token itself: it ties each one to its current password.
        token = cherrypy.config["jwt_handler"].create_jwt("admin", client_id)
        cherrypy.response.headers["Content-Type"] = "application/json"
        return json.dumps({"token": token}).encode()

    index.exposed = exchange.exposed = True


def mount(secret: str) -> None:
    """Serve the page beside openHop's own, on the web server openHop starts."""
    import cherrypy
    cherrypy.tree.mount(LoginPage(secret), PATH, {"/": {
        "tools.trailing_slash.on": False,                  # its redirect would name the address behind the proxy
        "tools.response_headers.on": True,
        "tools.response_headers.headers": [("Cache-Control", "no-store"), ("Referrer-Policy", "no-referrer"),
                                           ("X-Frame-Options", "DENY")],
    }})
