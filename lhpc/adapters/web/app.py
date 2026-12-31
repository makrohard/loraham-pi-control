"""Local operator web console (Flask, server-rendered).

The web layer is thin: every route renders fresh state or dispatches an action
through `ControllerService` (the same service layer as the CLI — it never shells
out to the CLI). GET routes are read-only; state-changing actions are POST-only and
CSRF-protected. Lifecycle actions (`/action`), power, Wi-Fi changes and self-update show a plan +
confirmation before applying (a routine Start/Restart runs directly); settings saves and the Apply
buttons of the daemon's radio parameters act on the first POST.

Security posture:
  * loopback bind only (enforced in `run_server`); never 0.0.0.0;
  * GET = read-only; mutations = POST + CSRF token; unknown stack -> 404;
  * local-console security headers on every response (incl. CSP default-src 'self');
  * Jinja autoescaping escapes all untrusted data;
  * each request builds a fresh snapshot (no stale controller process state).
"""

from __future__ import annotations

import base64 as _base64
import dataclasses as _dataclasses
import hashlib as _hashlib
import ipaddress as _ipaddress
import json as _json
import logging as _logging
import os as _os
import re as _re
import secrets as _secrets
import sys
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from functools import wraps
from html.parser import HTMLParser
from pathlib import Path as _Path
from typing import NoReturn
from urllib.parse import parse_qs, unquote, urlsplit

from flask import (
    Flask,
    Response,
    abort,
    flash,
    get_flashed_messages,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from flask import g as _g
from flask.globals import request_ctx
from flask.sessions import SecureCookieSessionInterface
from markupsafe import Markup
from werkzeug.security import safe_join as _safe_join

from lhpc.adapters.web import submenus as _submenus
from lhpc.adapters.web.oneshot import OneShot
from lhpc.core import ap_switch as _ap_switch
from lhpc.core import attention as _attention
from lhpc.core import (
    auto_install_form,
    binary_extras,
    commands,
    jobresult,
    known_bands,
    manual_pin,
    stackupdates,
    update_plan,
    version_pin,
    web_client,
)
from lhpc.core import clock_controls as _clock_controls
from lhpc.core import config as _config
from lhpc.core import daemon_page as _daemon_page
from lhpc.core import firewall_auto as _firewall_auto
from lhpc.core import hotplug as _hotplug
from lhpc.core import instances as _instances
from lhpc.core import kill as _kill
from lhpc.core import meshcore_mode as _meshcore_mode
from lhpc.core import netbudget as _netbudget
from lhpc.core import open_network as _open_network
from lhpc.core import open_ports as _open_ports
from lhpc.core import openhop_store as _openhop_store
from lhpc.core import radios as _radios_mod
from lhpc.core import rflog as _rflog
from lhpc.core import secrets_backup as _sb
from lhpc.core import stack_groups as _groups
from lhpc.core import system_box as _system_box
from lhpc.core import webserver as _webserver
from lhpc.core.ap_network import AP_CIDR_CONFIRM as _AP_CIDR_CONFIRM
from lhpc.core.doctor_findings import GROUPS as _DOCTOR_GROUP_IDS
from lhpc.core.service_base import ActionResult as _ActionResult
from lhpc.core.services import ControllerService
from lhpc.core.status import (
    component_note,
    rollup_states,
    stack_dependencies,
)
from lhpc.version import __version__

_RUNNING = ("running", "degraded")

# The one-click update's (and Restart console's) request marker is written, and nginx restarted for a Webserver Apply,
# this long after the "Restarting" response is closed (time for any remaining output to flush): the marker starts the
# updater, which stops this console (Conflicts=); nginx's restart cuts the browser's connection.
_UPDATE_QUEUE_DELAY_S = 1.0


def _defer(delay: float, fn: Callable[[], None]) -> None:
    """Run `fn` once, `delay` seconds from now, on a daemon thread (tests replace this)."""
    t = threading.Timer(delay, fn)
    t.daemon = True
    t.start()


def _file_and_line(error: str) -> str:
    """The settings file that an error of its reading names, and the line of a syntax error. The rest, which can hold a
    piece of the file, is for the log and the box itself."""
    at = _re.search(r"(?:^|/)(config/(?:stacks/)?[\w@.-]+\.toml): (?:.*\(at (line \d+))?", error)
    return ", ".join(filter(None, at.groups())) if at else ""

_LOOPBACK_HOSTS = {"127.0.0.1", "::1"}


def peer_is_loopback() -> bool:
    """Whether this request comes from the box itself (the loopback half of `p12_allowed`, and local addresses).

    Behind nginx, trusts ONLY the nginx-set `X-LHPC-Peer` header — nginx strips any
    client-supplied copy and sets it from the real `$remote_addr`. When the header is absent the
    app is not behind nginx (bare interactive TCP mode / tests): the socket's own peer address
    decides, so the header's absence alone never reads as loopback. A REMOTE client always
    traverses nginx, which always sets the header to `remote`."""
    from flask import request
    hdr = request.headers.get("X-LHPC-Peer", "")
    return hdr == "loopback" if hdr else request.remote_addr in _LOOPBACK_HOSTS


def p12_allowed() -> bool:
    """Whether this browser may download a client certificate's bundle (it holds a private key): on the box itself, or
    remote with a client certificate nginx verified. nginx sets both headers and drops a client's own; remote clients
    reach the app through it only. Without authentication, and over plain HTTP, a remote browser never may."""
    from flask import request
    return peer_is_loopback() or (request.headers.get("X-LHPC-Peer") == "remote"
                                  and request.headers.get("X-LHPC-Client-Verify") == "SUCCESS")


def served_via_nginx() -> bool:
    """True when THIS request reached the console THROUGH nginx (which sets `X-LHPC-Peer`), False when
    served directly by lhpc-web (the bare :8770 dev server / tests set no such header). Drives the
    console's running pill — a running nginx on another port must not colour a direct-dev session green."""
    from flask import request
    return bool(request.headers.get("X-LHPC-Peer"))


def _console_addr(console_port) -> str:
    """The reached `host:port` for the CONSOLE pill. On the raw dev server `request.host` already carries
    the port (e.g. 127.0.0.1:8770). Behind nginx `proxy_set_header Host $host` forwards a PORTLESS host, so
    reattach the nginx console listener port (the port the browser actually used)."""
    from flask import request
    if served_via_nginx():
        return f"{_url_host(request.host or '')}:{console_port}"
    return request.host or ""

# --- trusted-host helpers (see `_trusted_host`) --------------------------------------------------
_HOST_MAX = 260                          # a Host header can never legitimately exceed this


def _host_only(raw: str) -> str:
    """The bare host from a `Host` header value: port stripped, IPv6 brackets stripped, lowercased.

    `"[::1]:8443"` -> `"::1"`, `"pi.local:8443"` -> `"pi.local"`.  Bounded,
    because the result is echoed back in the 400 body.
    """
    h = (raw or "").strip()[:_HOST_MAX]
    if h.startswith("["):                # bracketed IPv6 literal: [::1] or [::1]:8443
        end = h.find("]")
        if end != -1:
            return h[1:end].lower()
    # A bare IPv6 literal (no brackets) has >1 colon and carries no port; anything else is host[:port].
    return h.split(":")[0].lower() if h.count(":") <= 1 else h.lower()


def _url_host(raw: str) -> str:
    """The host authority from `request.host`, ready to place in a URL — port stripped, and an IPv6
    literal RE-bracketed (`::1` -> `[::1]`). Used to point a proxied web-UI link at the exact host the
    operator reached the console at, rather than a guessed `local_ip()`."""
    host = _host_only(raw)
    if ":" in host and not host.startswith("["):     # bare IPv6 literal
        return f"[{host}]"
    return host


_HOST_ECHO_OK = set("abcdefghijklmnopqrstuvwxyz0123456789.:-_")


def _ws_fetch_commands(host: str, root: str, active_labels=None) -> dict:
    """Copy-paste `scp` commands for the trust material: {"ca": <cmd>, "p12": {label: cmd}}.
    An empty `host` or one the allow-list refuses yields no commands rather than a shell-hostile
    string.

    `active_labels` limits the .p12 commands to active certificates, as the browser Download link
    does. None = no gating."""
    import getpass
    from pathlib import Path as _Path

    from lhpc.core import validators as _validators
    if not host or not set(host.lower()) <= (_HOST_ECHO_OK | {"[", "]"}):
        return {}
    try:
        user = getpass.getuser()
    except (OSError, KeyError):
        # Python <=3.12 raises KeyError when no login env var is set and the uid has no
        # passwd entry; 3.13 turned that into OSError. Either way: no commands, no 500.
        return {}
    out = {"ca": f"scp {user}@{host}:{root}/config/tls/server-ca/ca.crt lhpc-server-ca.crt",
           "p12": {}}
    try:
        exports = sorted(p.name[:-4]
                         for p in _Path(root, "config", "tls", "exports").glob("*.p12"))
    except OSError:
        exports = []
    allow = None if active_labels is None else set(active_labels)
    for label in exports:
        if allow is not None and label not in allow:
            continue                           # revoked/absent cert -> no fetch for its export
        try:
            # The same filename-safety the issuing path enforces — an on-disk name that fails
            # it is not ours and gets no shell-bound echo.
            _validators.path_component(label, field="cert label")
        except _validators.ValidationError:
            continue
        out["p12"][label] = f"scp {user}@{host}:{root}/config/tls/exports/{label}.p12 ."
    return out


def _host_echo(host: str) -> str:
    """The rejected host, reduced to characters a hostname/IP can legally contain, for echoing in the
    400 body. The response is text/plain — so this is belt AND braces: even inert, a reflected
    `<script>` in an error page is a smell nobody should have to reason about."""
    kept = "".join(ch for ch in host[:80] if ch in _HOST_ECHO_OK)
    return kept or "(unprintable)"


def _as_ip(value: str):
    """The parsed IP address, or None when `value` is a name."""
    try:
        return _ipaddress.ip_address(value)
    except ValueError:
        return None


def _host_allowed(host: str, allowed: set, exposed: bool) -> bool:
    """Is `host` acceptable? A NAME must be in `allowed`. An IP is compared by PARSED value (so
    `2001:db8:0:0:0:0:0:1` matches an `ip_sans` entry of `2001:db8::1`), and ANY IP literal is
    accepted while the console is remotely exposed — rebinding needs a name, not an address."""
    if host in allowed:
        return True
    ip = _as_ip(host)
    if ip is None:
        return False                     # a NAME that is not configured -> rejected in every mode
    if exposed:
        return True                      # bare IP: cannot be rebound
    return any(ip == parsed for parsed in (_as_ip(a) for a in allowed) if parsed is not None)


_SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    # Explicit directives so same-origin script + fetch (live polling) are
    # unambiguously allowed while everything else stays locked down.
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; connect-src 'self'; "
        "style-src 'self'; img-src 'self'; form-action 'self'; "
        "base-uri 'none'; frame-ancestors 'none'"
    ),
}


# A versioned static URL (`?v=<key>`) is cached by the browser until the file changes; the key is the first 12 hex
# of the file's sha256, kept per path with the (mtime_ns, size) it was read at, so an update in place gets a new key
# without a restart. Pages and data stay `no-store` (_SECURITY_HEADERS).
_STATIC_IMMUTABLE = "public, max-age=31536000, immutable"
_static_keys: dict[str, tuple[tuple[int, int], str]] = {}


def _static_key(folder: str | None, filename: str) -> str | None:
    """The cache key of a static file, or None when it is missing or unreadable (its URL then carries no `v`)."""
    path = _safe_join(folder, filename) if folder and filename else None
    if path is None:
        return None
    try:
        st = _os.stat(path)
        stamp = (st.st_mtime_ns, st.st_size)
        known = _static_keys.get(path)
        if known is None or known[0] != stamp:
            with open(path, "rb") as fh:
                known = _static_keys[path] = (stamp, _hashlib.sha256(fh.read()).hexdigest()[:12])
    except OSError:
        return None
    return known[1]


def _refuse(text: str, status: int) -> NoReturn:
    """A refusal by name, sent as plain text: its text can hold what the request sent (a radio, a stack), and a
    browser must never read that as markup."""
    abort(Response(text, status=status, mimetype="text/plain"))


ServiceFactory = Callable[[], ControllerService]


def _row_inline(sid: str, jobs, restored_open, args) -> bool:
    """Whether the Stacks page renders `sid`'s settings body inline (open at first paint): a running
    job, the remembered-open cookie (unless another row is named), or `open`/`cfg`/`dp`/`inst`
    naming it. Every other row's body is fetched when it is opened (stacklazy.js)."""
    named = args.get("open") or args.get("cfg") or args.get("dp") or args.get("inst")
    return bool(jobs or (sid in restored_open and (not named or named == sid))
                or sid in (args.get("open"), args.get("cfg"), args.get("dp"), args.get("inst")))


def _row_listed(sid: str, installed: bool, jobs, args) -> bool:
    """Whether the whole Apps page lists `sid`'s row: the stack is installed (radio_start.stack_installed), a job of it
    runs (an install in progress stays listed until it ends), or `open`/`cfg`/`dp`/`inst` names it (a deep link, an
    action's redirect). Auto-install in the controller row installs the others."""
    return bool(installed or jobs or sid in (args.get("open"), args.get("cfg"), args.get("dp"), args.get("inst")))


_DETAILS_TAG = _re.compile(r"<details\b[^>]*>")


def _open_first_details(html: str) -> str:
    """A level on its own page renders opened (` open` on its first <details> tag, if not there)."""
    m = _DETAILS_TAG.search(html)
    if m is None or _re.search(r"\sopen(?=[\s>])", m.group(0)):
        return html
    return html[:m.start()] + m.group(0)[:-1] + " open>" + html[m.end():]


class _FormScan(HTMLParser):
    """The POST forms of a rendered page: (action, {hidden field: [values]}, {submitter (name, value)}). Submitter-
    aware: a submit button inside the form, or outside it naming the form (`form="<id>"`), is one of its submitters. A
    button's `formaction` is one more target: the same hidden fields, that button."""

    def __init__(self):
        super().__init__()
        self.forms: list = []
        self._open = False
        self._by_id: dict = {}
        self._ext_submitters: list = []                # external submitters (form=), joined at close()

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form" and (a.get("method") or "").lower() == "post":
            self.forms.append((a.get("action") or "", {}, set()))
            self._open = True
            if a.get("id"):
                self._by_id[a["id"]] = self.forms[-1]
        elif tag == "input" and self._open and (a.get("type") or "").lower() == "hidden" and a.get("name"):
            self.forms[-1][1].setdefault(a["name"], []).append(a.get("value") or "")
        elif tag in ("button", "input") and (a.get("type") or ("submit" if tag == "button" else "")).lower() == "submit":
            pair = (a.get("name") or "", a.get("value") or "")
            if a.get("form"):
                self._ext_submitters.append((a["form"], pair))
            elif self._open and a.get("formaction"):
                self.forms.insert(-1, (a["formaction"], self.forms[-1][1], {pair}))
            elif self._open:
                self.forms[-1][2].add(pair)

    def handle_endtag(self, tag):
        if tag == "form":
            self._open = False

    def close(self):
        super().close()
        for fid, pair in self._ext_submitters:
            if fid in self._by_id:
                self._by_id[fid][2].add(pair)


def _renders_form(html: str, path: str, args, form) -> bool:
    """Whether `html` renders the form this POST came from: one posting to `path` (with
    the POST's own query) whose every hidden field, but the CSRF token, `return` and what the page showed (`shown_*`), has
    the posted values. The fields a person fills in are not compared. A POST naming its row (`_slot`) came from the
    form whose submitter carries that row. Read on the page as it was before the action (`_menu_block_before`)."""
    scan = _FormScan()
    scan.feed(html)
    scan.close()
    slot = form.get("_slot", "")
    for action, hidden, submitters in scan.forms:
        act = urlsplit(action)
        if act.path != path or parse_qs(act.query) != {k: args.getlist(k) for k in args}:
            continue
        if slot and ("_slot", slot) not in submitters:
            continue
        if all(form.getlist(k) == v for k, v in hidden.items()
               if k not in ("_csrf", "return") and not k.startswith("shown_")):
            return True
    return False


class _ResultNodes(HTMLParser):
    """The ">" offsets of each closed <details> start tag (no `open` yet) around a rendered result banner
    (`div.panel-result`), so the nodes around a result open. A <script> body is data to the parser (never a tag)."""

    def __init__(self, text: str):
        super().__init__(convert_charrefs=False)
        self._lines = [0]                              # line starts, counted by "\n" only, as getpos() counts them
        for line in text.split("\n"):                  # (splitlines also breaks at \r, \x0c, \x85, U+2028, ...)
            self._lines.append(self._lines[-1] + len(line) + 1)
        self._stack: list = []                         # [tag, offset, has_open]
        self.to_open: set = set()

    def _offset(self):
        line, col = self.getpos()
        return self._lines[line - 1] + col

    def handle_starttag(self, tag, attrs):
        if tag in ("input", "br", "img", "meta", "link", "hr", "source", "wbr", "area", "col", "embed", "param", "track"):
            return
        if tag == "div" and "panel-result" in (dict(attrs).get("class") or "").split():
            self.to_open.update(off for t, off, has in self._stack if t == "details" and not has)
        end = self._offset() + len(self.get_starttag_text()) - 1           # the tag's closing ">"
        self._stack.append([tag, end, any(k == "open" for k, _v in attrs)])

    def handle_endtag(self, tag):
        for i in range(len(self._stack) - 1, -1, -1):  # close up to its own start tag; a stray end tag closes nothing
            if self._stack[i][0] == tag:
                del self._stack[i:]
                break


def _open_result_nodes(html: str) -> str:
    """` open` on every <details> start tag that holds a rendered row result (and is not open yet)."""
    scan = _ResultNodes(html)
    scan.feed(html)
    scan.close()
    for end in sorted(scan.to_open, reverse=True):
        html = html[:end] + " open" + html[end:]
    return html


# The Stacks redirect's query keys that only navigate; any other (`pw=` one-time passphrase, `bad=`
# marked fields) carries what the Stacks page shows once, so that redirect is kept.
_NAV_KEYS = frozenset({"open", "cfg", "dp", "inst", "fw", "comp", "wsg", "radio"})


def _row_needs_body(inline: bool, only_sid) -> bool:
    """Whether a Stacks row gets its settings-body fields built: only a row the page renders inline,
    or the one row a lazy body request asks for."""
    return inline or only_sid is not None


_DOCTOR_LABELS = {"system": "System", "certs": "Certificates", "packages": "Packages", "hardware": "Hardware",
                  "stacks": "Stacks", "boot": "Boot", "gps": "GPS", "maint": "Maintenance"}   # one per GROUPS id
_DOCTOR_RANK = {"ok": 0, "info": 0, "warn": 1, "err": 2}
# A doctor link fix's page: the controller level and its name, one per doctor_findings.LINKS id ("hardware-usb" is
# the USB setup on /hardware, not a level).
_DOCTOR_LINKS = {"operator": ("operator-callsign", "Global operator callsign"), "gps": ("gps-row", "Position (GPS)"),
                 "install-stacks": ("controller-install-stacks", "Install › Install Stacks"),
                 "firewall": ("firewall-apply", "Firewall › Apply & commands"), "hardware-usb": ("", "Hardware › USB setup")}


def _doctor_report(findings: list) -> dict:
    """The doctor fragment's layout from the findings' plain data: groups with ERR first, then WARN, then the rest
    (each in doctor's order); per group the WARN/ERR lines, then its OK + INFO lines folded under one count label;
    the severity counts and the names of the ERR lines (the verdict)."""
    groups = []
    for gid in _DOCTOR_GROUP_IDS:
        fs = [f for f in findings if f["group"] == gid]
        if not fs:
            continue
        rest = [f for f in fs if _DOCTOR_RANK[f["severity"]] == 0]
        n_ok = sum(f["severity"] == "ok" for f in rest)
        counts = ([f"{n_ok} OK"] if n_ok else []) + ([f"{len(rest) - n_ok} INFO"] if len(rest) > n_ok else [])
        groups.append({"id": gid, "label": _DOCTOR_LABELS[gid], "worst": max(_DOCTOR_RANK[f["severity"]] for f in fs),
                       "problems": [f for f in fs if _DOCTOR_RANK[f["severity"]]], "rest": rest,
                       "rest_label": " · ".join(counts)})
    groups.sort(key=lambda g: -g["worst"])                  # stable: doctor's group order within each rank
    return {"groups": groups,
            "counts": {s: sum(f["severity"] == s for f in findings) for s in ("err", "warn", "info", "ok")},
            "err_names": [f["text"].split(": ", 1)[0] for f in findings if f["severity"] == "err"]}



# A row's result address, as a button's `_slot` names it (a panel id's characters; bounded)
_SLOT_ID = _re.compile(r"[a-z0-9][a-z0-9@._-]{0,159}")

class _SessionCookie(SecureCookieSessionInterface):
    """The session cookie. Behind nginx it follows the scheme of the request (`secure()`), its name too: a browser lets no
    plain-http page replace a Secure cookie of the same name, and drops a Secure one that came over http."""

    def __init__(self, secure: Callable[[], bool]) -> None:
        self._secure = secure

    def get_cookie_secure(self, app: Flask) -> bool:
        return self._secure()

    def get_cookie_name(self, app: Flask) -> str:
        name = super().get_cookie_name(app)
        return name + "_http" if app.config["LHPC_BEHIND_NGINX"] and not self._secure() else name


def create_app(service_factory: ServiceFactory | None = None) -> Flask:
    """Build the Flask app. `service_factory` is injectable for tests."""
    app = Flask(__name__)
    factory: ServiceFactory = service_factory or ControllerService
    _serve = app.wsgi_app

    def _budgeted(environ, start_response):     # every route: a page never waits out network retries (netbudget)
        with _netbudget.request():
            return _serve(environ, start_response)
    app.wsgi_app = _budgeted
    service = factory()
    # PERSISTENT signed-session/CSRF secret (survives restarts; not reset by "Reset to
    # default"). Fail-safe: if the runtime secret can't be read/created, fall back to a
    # per-process secret so the console still starts (sessions just won't survive restart).
    try:
        app.secret_key = service.web_session_secret()
    except Exception:
        app.secret_key = _secrets.token_bytes(32)
    # Cookie hardening. Secure is OFF here so the bare interactive http mode and the test clients
    # round-trip the session; behind nginx (run_server) `_cookies_secure` decides.
    app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                      SESSION_COOKIE_SECURE=False, LHPC_BEHIND_NGINX=False)

    def _cookies_secure() -> bool:
        """Whether this request's cookies are Secure: behind nginx, when the browser came over https. An Apply changes that
        under this process. nginx sets this header itself: "NONE", "SUCCESS" or "FAILED:…" over https, none over http."""
        if not app.config["LHPC_BEHIND_NGINX"]:
            return app.config["SESSION_COOKIE_SECURE"]
        return bool(request.headers.get("X-LHPC-Client-Verify"))

    app.session_interface = _SessionCookie(_cookies_secure)
    # The p12 passphrase, shown once: never in the session cookie (oneshot.py).
    _passphrases = OneShot()
    _applies = OneShot()                 # an Apply whose result is shown after nginx's restart (`_apply_answer`)
    # The backup restore's plan, digest and password between its two steps (30 min); the staged
    # upload of an earlier console run is removed at start.
    _restores = OneShot(ttl_s=1800.0)
    _sb.drop_upload(_Path(service.runtime_root) / "state")

    def _csrf_token() -> str:
        if "_csrf" not in session:
            session["_csrf"] = _secrets.token_hex(16)
        return session["_csrf"]

    def _csrf_ok() -> bool:
        # The stack web UIs are other ports of this host: the browser sends them this console's
        # (signed, readable) cookie and calls a form from them `same-site`, so the token alone does
        # not prove this console's page sent it. Without the header (the CLI, curl): token only.
        if request.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"):
            return False
        sent = request.form.get("_csrf", "")
        return bool(sent) and _secrets.compare_digest(sent, session.get("_csrf", ""))

    app.jinja_env.globals["csrf_token"] = _csrf_token
    app.jinja_env.tests["ssh_row"] = _open_ports.is_ssh       # one rule: the row is an SSH row
    app.jinja_env.tests["anywhere_row"] = _open_ports.open_to_anywhere    # one rule: the row gets the red mark

    # An action result may name the panel it belongs to, `flash(text, "<severity> @<panel id>")`. The
    # flashes are read once per request into (severity, destination, text); a panel takes its own with
    # panel_results(<id>), and base.html shows every entry that no panel of this page took, so a result
    # whose panel is not on the page still shows (at the top). Without `@` an entry is global.
    def _flash_entries() -> list:
        if "flash_entries" not in _g:
            _g.flash_entries, _g.flash_taken, _g.flash_shown = [], set(), set()
            for cat, msg in get_flashed_messages(with_categories=True):
                words = str(cat).split()
                dest = next((w[1:] for w in words if w.startswith("@")), "")
                _g.flash_entries.append((" ".join(w for w in words if not w.startswith("@")), dest, msg))
        return _g.flash_entries

    def _panel_results(dest: str) -> list:
        """(severity, text) of the results addressed to the panel `dest`, in flash order."""
        entries = _flash_entries()
        _g.flash_taken.add(dest)
        return [] if dest in _g.flash_shown else [(sev, msg) for sev, d, msg in entries if d == dest]

    def _own_results(dest: str) -> list:
        """The results of the panel `dest` for a banner the panel renders INSIDE itself. Call it only where
        that banner renders: from then on `panel_results(dest)` is empty, so its slot and the page do not repeat it."""
        rs = _panel_results(dest)
        _g.flash_shown.add(dest)
        return rs

    def _result_slot(dest: str) -> list:
        """A button row's result slot (Apps pages only: Home and other pages keep their results on top). Marks the
        request so the open pass (`_open_result_nodes`) opens the nodes around the rendered banner."""
        if not request.path.startswith("/stacks"):
            return []
        rs = _own_results(dest)
        if rs:
            _g.row_result_shown = True
        return rs

    def _result_shown() -> bool:
        """Whether this page shows a warn/err action result (read without taking it); the refused-field marks
        need it (_stack_settings.html). Page-wide: ANY warn/err result on this page counts, not only the opened
        stack's."""
        return any(sev.split()[:1] and sev.split()[0] in ("warn", "warning", "err", "error", "bad")
                   for sev, _d, _m in _flash_entries())

    def _slot_key(text) -> str:
        """A row's stable result-slot key from what names it (a connection uuid, an SSID: any characters): its row
        keeps its slot when the list around it changes, never another row's."""
        return _hashlib.sha256(str(text).encode("utf-8", "surrogatepass")).hexdigest()[:16]

    def _page_results() -> list:
        """(severity, text) of the results no panel took: the global ones and any whose panel is absent."""
        entries = _flash_entries()
        return [(sev, msg) for sev, d, msg in entries if not d or d not in _g.flash_taken]

    app.jinja_env.globals.update(panel_results=_panel_results, page_results=_page_results,
                                 own_results=_own_results, result_slot_results=_result_slot,
                                 result_shown=_result_shown, slot_key=_slot_key)

    @app.context_processor
    def _inject_selfupdate():
        # Footer version/head indicator, on EVERY page. Reads the cached state marker ONLY — no git,
        # no network, no subprocess — so it never violates the no-network-GET rule. Fail-safe.
        try:
            return {"selfupdate": service.self_update_status()}
        except Exception:
            return {"selfupdate": {"version": __version__, "head_short": "", "available": False,
                                   "ver_color": "grey", "commit_color": "grey",
                                   "update_available": False}}

    @app.context_processor
    def _inject_box_name():
        # The header's box name, on every page. No catch here: box_name() catches its only failure (OSError) itself.
        return {"box_name": service.box_name()}

    @app.context_processor
    def _inject_settings_notice():
        # While config/local.toml cannot be read, a page may show the defaults: every page says so. An invalid subnet of the
        # access point raises here: a page that needs no settings (404) still renders.
        try:
            unread = _file_and_line(service.config().unreadable)
            return {"settings_unread": unread, "settings_example": _config.compare_with(service.paths) if unread else ""}
        except _config.ConfigError:
            return {}

    @app.context_processor
    def _inject_firewall_pending():
        # A Webserver Apply the firewall gate deferred leaves a durable marker until the watchdog
        # completes it after the firewall is verified. Every page shows a persistent notice with
        # the click path while that marker exists: one `stat`, no network, fail-safe.
        # A self-update whose re-render of the stack proxies has not completed. The two notices are read
        # on their own, so one failing never hides the other; a re-render marker that cannot be read counts as
        # owed ("" = the generic reason).
        from lhpc.core import proxy_rerender
        try:
            apply_pending = bool(service.webserver_apply_pending())
        except Exception:
            apply_pending = False
        try:
            render_pending = proxy_rerender.pending(service.paths)
        except Exception:
            render_pending = ""
        return {"ws_apply_pending": apply_pending, "ws_render_pending": render_pending}

    @app.context_processor
    def _inject_old_radio_config():
        # The old `[radio]` table with no hardware list -> a banner on EVERY page, nothing converted.
        # Tri-state: an unreadable old config is its own notice, never "no old config". Fails closed to a notice.
        from lhpc.core import radio_daemon
        try:
            text = radio_daemon.old_config_text(service.paths)
        except Exception:
            text = radio_daemon.OLD_CONFIG_UNREADABLE
        from lhpc.core import radio_start
        # no list: one line says why the pages are empty
        no_list = "" if text else radio_start.no_list_notice(service.paths)
        return {"old_radio_notice": text[:1].upper() + text[1:] if text else "", "no_list_notice": no_list}

    @app.context_processor
    def _inject_disk_notice():
        # The disk-space warning on EVERY page while the worst filesystem is low or critical: the
        # ONE classifier's level, reason and figure (statvfs only). Fails closed to no notice.
        try:
            from lhpc.core.service_system import disk_figure, worst_disk_row
            worst = worst_disk_row(service.disk_health())
            if worst is None or worst["level"] == "ok":
                return {"disk_notice": None}
            return {"disk_notice": {"level": worst["level"], "figure": disk_figure(worst)}}
        except Exception:
            return {"disk_notice": None}

    @app.url_defaults
    def _static_version(endpoint, values):
        if endpoint == "static" and "v" not in values:
            key = _static_key(app.static_folder, values.get("filename", ""))
            if key:
                values["v"] = key

    @app.after_request
    def _set_headers(response):
        for key, value in _SECURITY_HEADERS.items():
            response.headers[key] = value
        if request.endpoint == "static" and response.status_code in (200, 304):
            # the current version's URL is cached for a year; any other static URL revalidates (ETag -> 304)
            sent = request.args.get("v")
            current = _static_key(app.static_folder, (request.view_args or {}).get("filename", ""))
            response.headers["Cache-Control"] = _STATIC_IMMUTABLE if sent and sent == current else "no-cache"
        return response

    @app.after_request
    def _wake_watch(response):
        if request.method == "POST":
            _POSTED.set()
        return response

    @app.before_request
    def _fresh_snapshot():
        # The status snapshot is memoized WITHIN a request (a page render assesses it ~15×). Drop it
        # at the start of EVERY request so no request ever serves state from a previous one — freshness
        # is guaranteed; the memo only coalesces the repeated reads inside this one render.
        service.invalidate_snapshot()
        # Same boundary for the frozen `auto` GPS verdict: re-probe once per request so a gpsd
        # appearing/leaving is noticed, while every operation keeps ONE verdict internally.
        service.refresh_gps_auto()

    @app.before_request
    def _trusted_host():
        """Explicit trusted-host policy — ENFORCED IN EVERY SERVING MODE, including the plain-loopback
        interactive console (NOT keyed on Secure cookies or productive mode). It runs before any session
        is created, any CSRF token is used, and any mutation, so a rejected Host can never drive state.
        The REAL Host header is compared (Werkzeug `request.host` — the Host header or SERVER_NAME),
        NEVER a client-supplied X-Forwarded-Host (nginx blanks those and no ProxyFix trusts them).

        It defends against DNS REBINDING / Host spoofing, which both require a *name*: the attacker's
        page lives at `evil.example`, its record is flipped to this host's address, and the browser
        then sends `Host: evil.example` — rejected, because names must be configured in `dns_sans`.
        A bare IP literal cannot be rebound (a browser only sends one when the operator typed an IP),
        so while the console is REMOTELY EXPOSED any IP-literal Host is accepted. That is what makes a
        multi-homed Pi (eth0 + wlan0) and IPv6 work without enumerating interfaces. Loopback-only
        deployments keep the strict allowlist (localhost / 127.0.0.1 / [::1], with any port suffix).

        An empty, missing, malformed, or unrelated Host is rejected with 400; while local.toml cannot be read,
        with the 409 of `_malformed_config`: the names it allows are unknown.
        """
        raw = request.host or ""
        host = _host_only(raw)
        allowed = {"localhost", "127.0.0.1", "::1"}
        exposed = False
        fault = None
        try:
            cfg = service.config()
            ws = cfg.webserver
            if cfg.unreadable:              # `ws` holds the defaults
                fault = _config.ConfigError(cfg.unreadable)
            allowed |= {h.lower() for h in ws.dns_sans} | {str(i).lower() for i in ws.ip_sans}
            # `bind` is only a valid Host when it names a REAL address. The wildcards 0.0.0.0 / ::
            # are what an exposed console binds to, and no client ever sends them as a Host.
            if ws.bind and ws.bind not in ("0.0.0.0", "::"):
                allowed.add(ws.bind.lower())
            exposed = bool(ws.remote_exposed)
        except _config.ConfigError as exc:
            fault = exc
        except Exception:
            pass
        # A present, allowed Host passes; empty/missing/malformed/unrelated all fall through to 400.
        if host and _host_allowed(host, allowed, exposed):
            return None
        if fault is not None:
            return _malformed_config(fault)
        # The RAW header never reaches the response: only the normalized host, as bounded text/plain.
        # The full diagnostic goes to the log (logs/lhpc-web.log via the unit's StandardError).
        app.logger.warning(
            "trusted-host: rejected Host %r (normalized %r); allowed=%s remote_exposed=%s",
            raw[:200], host, sorted(allowed), exposed)
        body = (f"400 Bad Request: this console does not answer to the host "
                f"\"{_host_echo(host)}\".\n"
                "Reach it by an address it serves on, or add that name to [webserver] dns_sans "
                "(or the IP to ip_sans) in config/local.toml. Remote exposure additionally accepts "
                "any bare IP address.\n")
        return Response(body, status=400, mimetype="text/plain")

    @app.errorhandler(_config.ConfigError)
    def _malformed_config(exc):
        # A stored config file is present but malformed/unreadable/oversized/wrong-typed. Fail closed:
        # a bounded, operator-repairable 409 — NEVER a traceback, and NEVER the malformed value echoed
        # back: of the parse error only the file's name and the line. The rest goes to the server log. The bad file is
        # preserved.
        if isinstance(exc, _config.ConfigLockBusy):     # the config lock was refused: no file is malformed
            return Response(f"409 Conflict: {exc}\n", status=409, mimetype="text/plain")
        app.logger.warning("malformed stored config (409): %s", str(exc)[:500])
        where = _file_and_line(str(exc))
        body = ("409 Conflict: a stored configuration file is unreadable or malformed"
                + (f" ({where})" if where else "")
                + ". It was left untouched for inspection. Repair it (config/*.toml under the runtime root), then retry. "
                "A removed file means its defaults: without config/local.toml the firewall lets SSH in from every "
                "address.\n")
        if getattr(exc, "reason", "") == _config.AP_CIDR_INVALID:   # the recovery needs no console page
            body += ("The access point subnet (network.ap_cidr) is invalid: reset it on the box with\n"
                     f"  lhpc network --ap-cidr default --confirm-phrase {_AP_CIDR_CONFIRM}\n")
        if where.partition(",")[0] == "config/local.toml":
            body += f"To repair config/local.toml by hand, {_config.compare_with(service.paths)}.\n"
        return Response(body, status=409, mimetype="text/plain")

    def _runtime_root() -> str:
        return str(service.runtime_root)  # display only

    def _attention_banner() -> list:
        """Home's "Needs attention" lines; a fault in the collector shows no banner, never an error page."""
        from lhpc.core import attention
        try:
            return attention.banner(service)
        except Exception:
            return []

    @app.post("/attention/dismiss")
    def attention_dismiss():
        """The banner's one ✕ hides the set it shows until that set changes (+20 dBm stays)."""
        if not _csrf_ok():
            abort(400)
        from lhpc.core import attention
        if not attention.dismiss(service, request.form.get("set", "")):
            flash("The attention list could not be closed right now; try again", "warn")
        return redirect(url_for("dashboard"))

    @app.get("/")
    def dashboard():
        # Radio-centric overview: one card per enabled radio with its own daemon, live monitor, stacks and start
        # control, then a card with Stop per stray daemon (still live on a band with no enabled radio).
        from lhpc.core import radio_start as _radio_start
        # The signature first, on the request's one snapshot: what changes while the cards are read differs from it, and
        # the next poll reloads the page.
        service.build_snapshot()
        restart_required = service.restart_required_stacks()      # read once: box + signature
        dash_sig = service.dash_signature(restart_required=restart_required)
        strays: list = []                                # one pass for the radio and the stray cards
        radios = [{**r, "log": _radio_start.start_log_name(service.DAEMON_ID, r["band"], r["rid"])}   # its daemon log
                  for r in service.radio_overview(strays)] + [{**x, "stray": True, "interactive": []} for x in strays]
        # An interactive app shows on the card of each radio its instance's marker names, with that
        # instance's Stop; a running entry without a rid is no instance lhpc can address (a stop reaches none of it).
        from lhpc.core import interactive_markers as _im
        marked = {e["id"] for r in radios for e in r["interactive"]}
        marked = {sid: [f.stem.partition("@")[2] for f in _im.markers(service, sid) if "@" in f.stem] for sid in marked}
        for r in radios:
            for e in r["interactive"]:
                e["rids"] = marked[e["id"]]
        # An interactive app that's been launched (marked) but isn't detected running yet, or a radio's daemon
        # start/restart job still running -> poll faster so the dash shows the outcome quickly.
        tasks, dsid = service.running_tasks(), service.stack_of(service.DAEMON_ID) or "daemon"
        jobs = {t.get("run_id") for t in tasks if t.get("kind") == "job" and t.get("state") == "running"}
        pending_interactive = (any(not s.get("running") and not s.get("blocker") for r in radios for s in r["interactive"])
                               or any(f"web-{op}-{dsid}-{r['rid']}.log" in jobs
                                      for r in radios if not r.get("stray") for op in ("start", "restart")))
        # Webserver box: LHPC console (always), then the stacks, running and stopped. Resolve the request-scoped
        # reached address + log href here (the service returns structural evidence only).
        webservers, ws_groups = [], None
        # ONE firewall read for the whole Dashboard: the webserver rows and the firewall box.
        try:
            firewall = service.firewall_status()
        except Exception:
            firewall = None
        try:
            for w in service.dashboard_webservers(served_via_nginx=served_via_nginx(),
                                                  fw_status=firewall):
                w_entry = w
                if w["kind"] == "console":
                    addr = _console_addr(w.get("port", ""))
                elif w["kind"] == "port":
                    # No-auth TCP service, from the LIVE listener scope (not the saved policy):
                    # exposed → reached host; loopback → 127.0.0.1; ABSENT → no address (the listener
                    # is DOWN — neither remote nor local-only; the template says 'listener absent').
                    ls = w.get("live_scope")
                    if ls == "exposed":
                        addr = f"{_url_host(request.host or '') or '0.0.0.0'}:{w['port']}"
                    elif ls in ("absent", "unverified"):
                        # DOWN, or running on a port we could not read — either way there is no
                        # address we can honestly hand out (the template says which it is).
                        addr = ""
                    else:                          # loopback (or unset) -> loopback address
                        addr = f"127.0.0.1:{w['port']}"
                elif w.get("enabled") or w.get("live"):
                    # Enabled (or still-live after a saved Disable) proxy: link to the proxy
                    # socket ONLY where it LIVE-listens. Exposed →
                    # reached host; loopback → 127.0.0.1 for a LOCAL viewer only; loopback-remote or
                    # absent → no service address (the template shows an internal Settings/Apply link).
                    ls = w.get("listen_scope")
                    if ls == "exposed":
                        addr = f"{_url_host(request.host or '')}:{w['port']}"
                    elif ls == "loopback" and peer_is_loopback():
                        addr = f"127.0.0.1:{w['port']}"
                    else:
                        addr = ""
                else:
                    addr = ""
                    # A running-but-not-proxied web UI: set direct_addr ONLY where the direct listener
                    # is up for THIS viewer — exposed → reached host; loopback → 127.0.0.1 for a LOCAL
                    # viewer. loopback-remote or ABSENT → no direct_addr (the template links internally,
                    # and never turns a down/absent listener into a clickable dead URL). Another program's
                    # listener gets none either.
                    if w.get("direct_port") and not w.get("foreign"):
                        ds = w.get("direct_scope")
                        if ds == "exposed":
                            w_entry = {**w, "direct_addr": f"{_url_host(request.host or '')}:{w['direct_port']}"}
                        elif ds != "absent" and peer_is_loopback():   # loopback (or unset) + local viewer
                            w_entry = {**w, "direct_addr": f"127.0.0.1:{w['direct_port']}"}
                webservers.append({**w_entry, "addr": addr})
            merged = {w["merge_key"]: w for w in webservers if w.get("merged")}    # one line per listener
            for w in webservers:
                if w.get("raw_key"):
                    w["raw"] = merged[w["raw_key"]]
            ws_groups = _groups.webserver(service, webservers, service.build_snapshot())
        except Exception:
            webservers = []            # fail-safe: never break the dashboard over the box; it reads "unknown"
        try:
            if firewall is None:
                raise RuntimeError("firewall status unavailable")
            firewall["has_log"] = service.firewall_has_log()
            if (firewall["installed"] or firewall.get("operation_pending")) and (
                    not firewall["live_ok"] or firewall["transitional"]):
                firewall["advice"], firewall["apply_cmd"] = _firewall_auto.advice(service, firewall)
                firewall["can_apply"] = _firewall_auto.can_apply(service, firewall)
        except Exception:
            firewall = None
        # The rows were coloured without a firewall that did not read, so a red one stays red.
        try:
            security_pill = service.security_pill(webservers, unread=firewall is None)
        except Exception:
            security_pill = service.security_pill([])          # "unknown"
        try:
            fw_reapply = service.firewall_reapply_notice(firewall) if firewall else None
        except Exception:
            fw_reapply = None
        try:                           # the maintenance tasks whose last pass failed (file read)
            from lhpc.core import maintenance as _maintenance
            maintenance_failing = _maintenance.failing(service.paths)
        except Exception as exc:       # never shown as healthy: the read failure is the row
            maintenance_failing = [("record", "", f"{type(exc).__name__}: {exc}")]
        return render_template(
            "dashboard.html", version=__version__, runtime_root=_runtime_root(),
            radios=radios, pending_interactive=pending_interactive, ws_groups=ws_groups,
            firewall=firewall, security_pill=security_pill, fw_reapply=fw_reapply,
            maintenance_failing=maintenance_failing,
            # The host the browser used to reach the console — a proxied web-UI link points here on
            # the proxy's port, so it is correct however the operator got here (LAN IP / hostname).
            req_host=_url_host(request.host or ""),
            # Is the browser ON the Pi? (nginx-set X-LHPC-Peer; loopback when direct/no proxy.) A
            # loopback-only service is a working link ONLY for a local viewer; for a remote one the
            # pin must go to an internal page, never a dead 127.0.0.1 (which names the CLIENT there).
            peer_loopback=peer_is_loopback(),
            # Durable restart-required flags (file reads only): a yellow "Restart now"
            # action per flagged stack.
            restart_required=restart_required,
            welcome=service.auto_install_welcome(),
            welcome_dismissed=service.welcome_note_dismissed(),
            tasks=tasks,
            hardware_configured=service.hardware_configured(),
            radios_listed=bool((_rl := _radios_mod.load(service.paths)).radios),   # radios listed, maybe none enabled
            # read fine, no radio (no list: none): Home's "No radio configured" card; the no-list and no-hardware
            # banners stay off
            radio_none=_rl.kind != _radios_mod.INVALID and not _rl.radios,
            hardware_changes=_hotplug.banner(service),            # the one hotplug banner
            attention=(_att := _attention_banner()),              # the "Needs attention" banner
            attention_set=_attention.set_key(_att),                         # the ✕ posts the identity of the set shown
            # Each power button renders ONLY when logind authorizes ITS action (cached
            # per-kind verdict — a box may allow reboot but not power-off); an unauthorized
            # box shows nothing, and the dep panel offers the copybox.
            power_ok={"reboot": service.power_supported("reboot"),
                      "poweroff": service.power_supported("poweroff")},
            console_restart_ok=service.console_restart_supported(),
            network_row=_network_row_safe(service),
            new_networks=_new_networks_safe(service),
            open_now=_open_now_safe(service),
            autostart=_autostart_dash_safe(service),
            dash_sig=dash_sig)

    @app.get("/api/dash-signature")
    def dash_signature_api():
        # Cheap structural-state signature; the dashboard reloads only when it changes.
        return jsonify(sig=service.dash_signature())

    @app.get("/api/system")
    def system_api():
        # Host metrics for the System box: RAW procfs/sysfs counters + a monotonic ts; the
        # BROWSER computes rates between its own polls. File reads only — no network, no
        # server-side history — with ONE exception: on a chrony box the Time row reads one
        # `chronyc -n -c tracking`, cached 60 s while the kernel's sync state and the chronyd process stay
        # the same (service_system._chrony_tracking): the source it is synced to (NTP or GNSS), or whether it
        # synced earlier. Polled only while its Health or Managed section is open, and by an open Time panel (time.js)
        # while no source holds the clock.
        return jsonify(service.system_stats())

    @app.get("/api/health")
    def health_api():
        # The closed lines of Home's System box, once a minute: a health problem, and with ?pins=1 the Time and Wi-Fi
        # pins (their one possible chronyc read: see /api/system).
        return jsonify(_system_box.folded(service, pins=request.args.get("pins") == "1"))

    @app.get("/api/tasks")
    def tasks_api():
        # Running-task banner feed (auto-install + HMAC + build/test/install jobs). STRICTLY read-only.
        return jsonify(tasks=service.running_tasks())

    @app.post("/api/tasks/dismiss")
    def tasks_dismiss():
        # Close a FAILED banner, or hide an UNSAFE one (UX: never a running one). CSRF-guarded; durable.
        if not _csrf_ok():
            abort(400)
        ok = service.task_dismiss(request.form.get("kind", ""), request.form.get("run_id", ""),
                                  request.form.get("attempt_id", ""))
        return jsonify(ok=bool(ok)), (200 if ok else 409)

    @app.post("/api/tasks/recover")
    def tasks_recover():
        # Explicit-ack recovery of an UNSAFE build/test/install job → non-blocking failed. CSRF-guarded.
        if not _csrf_ok():
            abort(400)
        ok = service.task_recover(request.form.get("kind", ""), request.form.get("run_id", ""),
                                  request.form.get("attempt_id", ""))
        return jsonify(ok=bool(ok)), (200 if ok else 409)

    _SRC_LABELS = (("binary", "Binary (prebuilt)"), ("pinned", "Known working"),
                   ("dev", "Development"), ("stable", "Latest stable"), ("manual", "Manual"))
    app.jinja_env.globals.update(lane_names=dict(_SRC_LABELS), pin_set=lambda target: manual_pin.is_set(service, target),
                                 lane_list=lambda target, installed=True: manual_pin.lane_list(service, target, installed))

    def _auto_install_ctx() -> dict:
        """The auto-install view's context: ONE builder for the /auto-install page and the Install Stacks level's body
        (GET /auto-install/body), so the two can never differ."""
        st = service.auto_install_status()
        mode = service.auto_install_mode()
        running = service.auto_install_running()
        # A JUST-SPAWNED run: reservation live but the driver hasn't written its marker
        # yet — show a 'starting' card immediately (never a blank page after the POST),
        # also over the previous run's TERMINAL marker, whose outcome is then not the current one.
        from lhpc.core import auto_install as ai_mod
        starting_run = ai_mod.starting_run(service.paths, st)
        starting = bool(starting_run)
        # A spawned run that ended BEFORE claiming (typed preflight refusal): show its
        # actual output instead of silently falling back to the old run's card.
        spawn_failed = ""
        spawn_arg = request.args.get("spawn", "")
        if (spawn_arg and ai_mod.RUN_ID_RE.match(spawn_arg)
                and (st is None or st.get("run_id") != spawn_arg)):
            chunk = service.auto_install_log_chunk(spawn_arg, 0)
            if chunk.get("data"):
                spawn_failed = chunk["data"][-4000:]
        gate = service._auto_install_gate()
        recovery = service.auto_install_recovery_reason()
        needs_ack = bool(recovery)
        orphan_risk = "ORPHAN RISK" in recovery
        # The manual process-inspection checkbox must be reachable for EVERY unsafe case that needs
        # confirm_orphan: escaped-or-output, unknown/malformed scope, or a session-unverified whose
        # identity can't be reconstructed (i.e. NOT safely auto-recoverable).
        from lhpc.core import proctree
        needs_process_confirmation = bool(
            st and not st.get("unsafe") and st.get("state") == "unsafe"
            and (st.get("unsafe_scope") != "session-unverified"
                 or proctree.reconstruct_token(st.get("session_ident")) is None))
        chunk = {"offset": 0, "data": ""}
        complog_seed = ""
        if st and not st.get("unsafe"):
            chunk = service.auto_install_log_chunk(st["run_id"], 0)
            # Historical (collapsed) run: seed the detailed per-component log window server-side,
            # exactly as log_seed seeds the rollup. Same condition the template uses for `collapsed`.
            if (not running and not needs_ack
                    and st.get("state") in ("completed", "completed-with-failures", "aborted")):
                complog_seed = service.auto_install_component_log_seed(st["run_id"])
        rows = service.auto_install_rows()
        return {
            "st": st, "mode": mode, "running": running, "gate": gate, "needs_ack": needs_ack,
            "recovery": recovery, "orphan_risk": orphan_risk,
            "needs_process_confirmation": needs_process_confirmation,
            "starting": starting, "starting_run": starting_run,
            "tests_off": bool(st and not st.get("unsafe") and ai_mod.tests_off(st)),
            "spawn_failed": spawn_failed, "dep_preflight": service.auto_install_dep_preflight(),
            "log_seed": chunk.get("data", ""), "complog_seed": complog_seed, "src_labels": _SRC_LABELS,
            "rows": rows, "ai_form": auto_install_form.view(rows, session.get(auto_install_form.SESSION_KEY))}

    @app.get("/auto-install")
    def auto_install_page():
        return render_template("auto_install.html", version=__version__, **_auto_install_ctx())

    @app.get("/auto-install/body")
    def auto_install_body():
        # The Install Stacks level's body, fetched when the level opens (stacklazy.js); GET-safe, read-only.
        return render_template("_auto_install_body.html", in_tree=True, **_auto_install_ctx())

    def _ai_back():
        """Where an auto-install POST returns: the Install Stacks level on Apps when its form sat there (from=tree,
        stacks_state.js reopens the level), else the /auto-install page."""
        if request.form.get("from") == "tree":
            return redirect(url_for("stacks_overview") + "#controller-install-stacks")
        return redirect(url_for("auto_install_page"))

    _TX_CONFIRM_TTL_S = 300.0
    # Single use of an RF confirmation, held in THIS web process (one process, waitress threads): the
    # session is a signed cookie, so popping the staged record cannot stop the old cookie being sent
    # again. `_tx_nonce` marks what this process staged; a record from before a restart is refused.
    # The used set depends on NO clock (a pruning by expiry would let a stalled replay or a clock step back
    # revive a used token): it keeps the newest _TX_USED_MAX tokens and drops the oldest. THE LIMIT: a
    # used confirmation is remembered until _TX_USED_MAX later ones were consumed, whatever the time;
    # after that its own 300 s by the wall clock are its only guard, so a clock set back can make it
    # usable again.
    _TX_USED_MAX = 256
    _tx_used: dict = {}                                  # token -> None, oldest first
    _tx_used_lock = threading.Lock()
    _tx_nonce = _secrets.token_hex(8)
    app.extensions["lhpc_tx_used"] = _tx_used             # read by the tests only

    def _parse_ai_selection():
        """Build {sid: {install, version, tests, tx}} by iterating the KNOWN stack ids (never split a
        form name — a stray/invalid key is simply ignored). Returns (selection, canonical) where
        canonical is a stable string for RF-confirmation binding."""
        sel = {}
        for row in service.auto_install_rows():
            sid = row["id"]
            sel[sid] = {"install": request.form.get(f"install:{sid}") == "yes",
                        # per-stack default: binary where published, else "pinned"
                        "version": request.form.get(f"version:{sid}", row["default_channel"]),
                        "tests": request.form.get(f"tests:{sid}") == "yes",
                        "tx": request.form.get(f"tx:{sid}") == "yes"}
        canonical = ";".join(f"{sid}:{int(v['install'])}{v['version']}{int(v['tests'])}{int(v['tx'])}"
                             for sid, v in sorted(sel.items()))
        return sel, canonical

    def _stage_tx_confirmation(canonical: str) -> str:
        """An RF confirmation, used once (see THE LIMIT above): a session-bound token tied to the EXACT
        selection (canonical string), the CSRF context, a short expiry and this web process
        (`_tx_nonce`). Consumed by the confirming POST — hidden-field values are never trusted on
        their own."""
        token = _secrets.token_hex(16)
        session["_auto_install_tx_confirm"] = {"token": token, "canonical": canonical,
                                               "csrf": session.get("_csrf", ""),
                                               "exp": time.time() + _TX_CONFIRM_TTL_S,
                                               "nonce": _tx_nonce}
        return token

    def _consume_tx_confirmation(token: str, canonical: str) -> str:
        """Validate + CONSUME the staged confirmation before any spawn. Returns "" when valid, else the
        typed refusal. Single use within this web process: the token is recorded as used in the same
        locked step that finds it unused, so a replayed cookie or two simultaneous requests start once
        (a replay: until 256 later confirmations were consumed, see THE LIMIT above)."""
        now = time.time()
        staged = session.pop("_auto_install_tx_confirm", None)          # gone from THIS session
        if not isinstance(staged, dict):
            return "no valid RF confirmation is staged — start again from the form"
        try:
            if not (isinstance(staged.get("token"), str) and staged["token"]
                    and isinstance(staged.get("exp"), (int, float))):
                return "the staged RF confirmation is malformed — start again"
            if now > staged["exp"]:
                return "the RF confirmation has expired — start again"
            if not (token and _secrets.compare_digest(token, staged["token"])):
                return "the RF confirmation token does not match — start again"
            if not _secrets.compare_digest(session.get("_csrf", ""), staged.get("csrf", "")):
                return "the RF confirmation belongs to a different session — start again"
            if staged.get("canonical") != canonical:
                return ("the selection changed after confirmation — start again")
        except (TypeError, KeyError):
            return "the staged RF confirmation is malformed — start again"
        with _tx_used_lock:
            # Both refusals leave the set unchanged; only a consume that passes records (and drops
            # the oldest entry once the set is full).
            if staged.get("nonce") != _tx_nonce:
                return "the RF confirmation was made before the console restarted — start again"
            if staged["token"] in _tx_used:
                return "this RF confirmation was already used — start again from the form"
            _tx_used[staged["token"]] = None
            while len(_tx_used) > _TX_USED_MAX:
                del _tx_used[next(iter(_tx_used))]
        return ""

    @app.post("/auto-install/start")
    def auto_install_start():
        if not _csrf_ok():
            abort(400)
        selection, canonical = _parse_ai_selection()
        session[auto_install_form.SESSION_KEY] = auto_install_form.to_session(selection)   # the page keeps it
        errs = service.auto_install_check_selection(selection)
        if errs:
            flash(errs[0], "warn")
            return _ai_back()
        if any(v["tx"] for v in selection.values()):
            token = request.form.get("confirm_token", "")
            if not token:
                # FIRST TX-enabled POST: stage the server-side confirmation and render the second
                # page carrying the bound selection + one-time token.
                token = _stage_tx_confirmation(canonical)
                return render_template(
                    "auto_install_confirm.html", version=__version__, selection=selection, canonical=canonical,
                    confirm_token=token, src_labels=_SRC_LABELS, in_tree=request.form.get("from") == "tree")
            why = _consume_tx_confirmation(token, canonical)
            if why:
                flash(f"RF confirmation refused: {why}.", "warn")
                return _ai_back()
        _job, err = service.spawn_auto_install_job(selection)
        if err:
            flash(err, "warn")
        else:
            flash("auto-install run started — this can take several minutes.", "ok")
        return _ai_back()

    @app.post("/auto-install/ack")
    def auto_install_ack():
        if not _csrf_ok():
            abort(400)
        res = service.auto_install_ack(
            confirm_orphan=request.form.get("confirm_orphan") == "yes")
        flash(res.summary, "ok" if res.ok else "warn")
        return _ai_back()

    @app.post("/auto-install/abort")
    def auto_install_abort_route():
        if not _csrf_ok():
            abort(400)
        res = service.auto_install_abort(request.form.get("run_id", ""))
        flash(res.summary, "ok" if res.ok else "warn")
        return _ai_back()

    @app.get("/api/auto-install")
    def auto_install_api():
        st = service.auto_install_status()
        out = {"state": st if st is not None else {"absent": True},
               "running": service.auto_install_running(), "run_id": "", "log": {}}
        try:
            offset = int(request.args.get("offset", "0"))
        except ValueError:
            offset = -1
        # Whether a spawn reservation is LIVE (spawning/spawned/claimed, identity
        # proven): the starting card uses this to detect a child that ended BEFORE
        # writing its marker (e.g. the running-components preflight refusal).
        from lhpc.core import auto_install as ai_mod
        from lhpc.core import procident
        rstate, res = ai_mod.read_reservation(service.paths)
        out["spawn_live"] = bool(
            rstate == "valid"
            and res.get("phase") in ("spawning", "spawned", "claimed")
            and procident.identity_matches(res.get("ident", {}), res.get("pid", -1)))
        if st and not st.get("unsafe"):
            out["run_id"] = st["run_id"]
            out["log"] = service.auto_install_log_chunk(st["run_id"], offset)
            # Second window: the sequential per-component build/test log stream.
            try:
                ci = int(request.args.get("ci", "0"))
                co = int(request.args.get("co", "0"))
            except ValueError:
                ci, co = 0, 0
            out["complog"] = service.auto_install_component_log_chunk(st["run_id"], ci, co)
        return jsonify(**out)

    # ---- MeshCom HMAC password: warn+apply page (its own live progress run) --------------------
    _HMAC_ACTIONS = {
        "enable": ("Enable", "The bridge and firmware will require the shared password afterwards."),
        "disable": ("Disable", "Client authentication will be REMOVED — anyone in range can inject."),
        "renew": ("Renew", "The shared secret is rotated — every client must be re-provisioned."),
    }

    @app.get("/stacks/<sid>/hmac/<action>")
    def hmac_apply_page(sid, action):
        if action not in _HMAC_ACTIONS or not service.hmac_applies(sid):
            abort(404)
        st = service.hmac_apply_status()
        # `active` is computed HERE (not with a Jinja {% set %} inside a block — that would be
        # invisible to the sibling `scripts` block, so the live poller would never load).
        active = bool(st and not st.get("unsafe") and st.get("phase") == "running")
        log_seed = complog_seed = ""
        # Seed the windows ONLY for a TERMINAL run (no live poller then). While RUNNING, the poller fills
        # both from offset 0 — seeding too would double-render the head.
        if st and not st.get("unsafe") and not active:
            log_seed = service.hmac_apply_log_chunk(st["run_id"], 0).get("data", "")
            complog_seed = service.hmac_component_log_seed(st["run_id"])
        label, warning = _HMAC_ACTIONS[action]
        return render_template(
            "hmac_apply.html", version=__version__,
            sid=sid, action=action, action_label=label, warning=warning,
            disable_phrase=service.HMAC_DISABLE_CONFIRM,
            binary_block=service.hmac_binary_block(sid),
            st=st, active=active, log_seed=log_seed, complog_seed=complog_seed)

    @app.post("/stacks/<sid>/hmac/<action>/apply")
    def hmac_apply_run(sid, action):
        if not _csrf_ok():
            abort(400)
        if action not in _HMAC_ACTIONS or not service.hmac_applies(sid):
            abort(404)
        # `disable` additionally requires the typed phrase; the service refuses without it (a CSRF-valid
        # POST alone is not enough to remove client authentication).
        confirm = request.form.get("confirm_phrase", "").strip() == service.HMAC_DISABLE_CONFIRM
        res = service.hmac_apply_start(sid, action, confirm=confirm)
        flash(res.summary, "ok" if res.ok else "warn")
        return redirect(url_for("hmac_apply_page", sid=sid, action=action))

    @app.post("/stacks/<sid>/hmac/<action>/abort")
    def hmac_apply_abort_route(sid, action):
        if not _csrf_ok():
            abort(400)
        if action not in _HMAC_ACTIONS or not service.hmac_applies(sid):
            abort(404)
        res = service.hmac_apply_abort(sid, request.form.get("run_id", ""))
        flash(res.summary, "ok" if res.ok else "warn")
        return redirect(url_for("hmac_apply_page", sid=sid, action=action))

    @app.post("/stacks/<sid>/hmac/<action>/recover")
    def hmac_apply_recover_route(sid, action):
        if not _csrf_ok():
            abort(400)
        if action not in _HMAC_ACTIONS or not service.hmac_applies(sid):
            abort(404)
        res = service.hmac_apply_recover(sid, request.form.get("run_id", ""))
        flash(res.summary, "ok" if res.ok else "warn")
        return redirect(url_for("hmac_apply_page", sid=sid, action=action))

    @app.get("/api/hmac-apply")
    def hmac_apply_api():
        st = service.hmac_apply_status()
        out = {"state": st if st is not None else {"absent": True},
               "running": service.hmac_apply_running(), "run_id": "", "log": {}}
        try:
            offset = int(request.args.get("offset", "0"))
        except ValueError:
            offset = -1
        try:
            ci = int(request.args.get("ci", "0"))
            co = int(request.args.get("co", "0"))
        except ValueError:
            ci, co = 0, 0
        if st and not st.get("unsafe"):
            out["run_id"] = st["run_id"]
            out["log"] = service.hmac_apply_log_chunk(st["run_id"], offset)
            out["complog"] = service.hmac_component_log_chunk(st["run_id"], ci, co)
        return jsonify(**out)

    def _checked_ago(checked_at: int) -> str:
        """'Last checked' as a short human string — Jinja has no time formatter here."""
        if not checked_at:
            return ""
        secs = max(0, int(time.time()) - int(checked_at))
        if secs < 90:
            return "just now"
        if secs < 5400:
            return f"{secs // 60} min ago"
        if secs < 172800:
            return f"{secs // 3600} h ago"
        return f"{secs // 86400} d ago"

    def _render_wide_reads():
        """The evidence a whole Apps/Dashboard render shares — ONE firewall status and ONE
        /proc/net/tcp listener snapshot — passed down the existing `listeners=`/`fw_status=`
        seams instead of being re-read once per stack. Fail-soft."""
        try:
            fw = service.firewall_status()
        except Exception:
            fw = None
        try:
            lis = service._request_memo(("tcp-listeners",), service._system.procfs.tcp_listeners)
        except Exception:
            lis = None
        return fw, lis

    def _unconfirmed_post(stack):
        """A running stack's post-start setting the node never confirmed or never got (MeshCom's TX power: the node may
        still use its own value), and a node with no radio for its power above the panel's ceiling, on the stack's row
        like its other warnings."""
        return [(c.id, ln.removeprefix("post-start: ")) for c in stack.components
                if c.post_steps or "{daemon:power}" in c.run_argv
                for ln in service._post_start_outcomes(c.id)
                if " UNVERIFIED " in ln or " NOT applied " in ln or ln.startswith("radio: NO RADIO: ")]

    def _shown_instance(stack):
        """The instance a stack's Settings view shows without a page radio it can use: one it runs on (its launch
        records), else the first radio able to run it; None without one (no list, the daemon: its global settings)."""
        if service._is_daemon_target(stack.id):
            return None
        running = sorted(_instances.recorded(service, stack.id), key=commands.rid_number)
        return next((c for rid in (*running, *_instances.can_run_on(service, stack)) if (c := _settings_copy(stack.id, rid))),
                    None)

    def _stack_groups(only_sid=None, *, fw_status=None, listeners=None,
                      restored_open=frozenset(), bodies=False):
        """Per-stack overview rows for the Stacks page. A row's body fields (`_row_needs_body`) are built for
        `only_sid`, a row rendered inline (`_row_inline`) and with `bodies` (the tree page lists each row's
        submenus). The Settings views read the stack's instance (the page radio's, else `_shown_instance`);
        `view`'s config read takes the page radio, else that instance's band. `only_sid` builds ONE row (the
        lazy-body partial); the snapshot and conflicts are still computed for all."""
        from lhpc.core import radio_start as _radio_start
        _live_radios = _radio_start.view_radios(service.paths)        # the enabled radios, read once for all rows
        _offline = _radio_start.offline_notes(service)
        snapshot = service.build_snapshot()  # fresh, read-only evidence each load
        rollup = rollup_states(snapshot)
        from lhpc.core import instance_liveness as _liveness
        _inst_rows = _liveness.rows(service, snapshot)     # each instance's own state, one read
        stack_deps = stack_dependencies([ss.stack for ss in snapshot.stacks])
        all_conflicts = service.observed_conflicts(snapshot)
        index = {}
        for ss in snapshot.stacks:
            for comp in ss.stack.components:
                index[comp.id] = (comp, ss.components[comp.id])
        # CACHED source freshness (never the network on a GET). Each cached verdict is
        # resolved against the component's CURRENT head and lane key, so a source updated since the last check
        # reads `unchecked`, not a stale green/yellow.
        _fresh = service.source_check_view()
        _lanes = stackupdates.verdicts(service, snapshot)      # cid -> (verdict, source words, profile words)
        _words = {cid: v[1:] for cid, v in _lanes.items()}
        jobs_by_stack = {}
        for job in service.active_jobs():
            jobs_by_stack.setdefault(job.get("stack"), []).append(job)

        groups = []
        for ss in snapshot.stacks:
            if only_sid is not None and ss.stack.id != only_sid:
                continue                              # lazy-body partial: build only the requested row
            if only_sid is None and not _row_listed(ss.stack.id, _radio_start.stack_installed(service, ss.stack, ss.components),
                                                    jobs_by_stack.get(ss.stack.id), request.args):
                continue                              # the whole page lists only the installed stacks (+ named, + a job)
            stack = ss.stack
            _page_rid = _page_radio()[0]                           # the stack's copy on the page radio, if any
            _inst = _instances.copy_of(service, stack.id, _page_rid)[0] if _page_rid else None
            _view_inst = _inst or _shown_instance(stack)            # the Settings view's instance, never a band
            main = stack.main_component
            own = [(c, ss.components[c.id]) for c in stack.components
                   if not main or c.id != main.id]
            own.sort(key=lambda cs: (cs[0].start_order is None, cs[0].start_order or 0))
            cross_ids, seen = [], {c.id for c in stack.components}
            for c in stack.components:
                for dep in c.depends_on:
                    if dep not in seen and dep in index:
                        seen.add(dep)
                        cross_ids.append(dep)
            cross = [index[d] for d in cross_ids]
            main_status = index.get(main.id, (None, None))[1] if main else None
            has_source = bool(main and main.source)
            # A main component can have a build step WITHOUT a source: a package-managed stack
            # whose artifact is fetched rather than compiled (graywolf). Its Build affordance
            # must not hang off `installed`, which requires a source — otherwise the console
            # offers Run, the start gate refuses "not built", and no button can fix it.
            # SOURCE-LESS ONLY: a sourced stack must be installed (cloned) before Build makes
            # sense, and offering it earlier would just fail.
            buildable = bool(main and not main.source and main.build_steps)
            installed = bool(has_source and main_status and main_status.source_state.value in _radio_start.ON_BOX)
            interactive = bool(main and main.interactive)
            member_ids = {c.id for c in stack.components}
            # Freshness, resolved per component against the head the verdict was computed from.
            # Scoped to the stack's OWN components: a cross-stack dependency (loraham-daemon inside
            # the chat row) belongs to its own stack's row and must not light up this one.
            upd_states = {c.id: _lanes[c.id][0] for c in stack.components}
            # Deep-link target for the row's "Update": the behind component itself. The MAIN
            # (== the stack) links to its Install section; a behind DEPENDENCY links to its own
            # #comp-<id> subsection so the operator lands on the component that actually has the update.
            _behind = [cid for cid, v in upd_states.items() if v == "behind"]
            _main_id = main.id if main else None
            if _main_id is not None and upd_states.get(_main_id) == "behind":
                _upd_comp, _upd_is_main = _main_id, True
            elif _behind:
                _upd_comp, _upd_is_main = _behind[0], False
            else:
                _upd_comp, _upd_is_main = None, False
            _jobs = jobs_by_stack.get(stack.id, [])
            inline = _row_inline(stack.id, _jobs, restored_open, request.args)
            # A running stack's tools; a radio's page lists them only while the stack runs on THAT radio
            _tool_comps = [c for c in stack.components if c.interactive and c.id != stack.main]
            _run_on = sorted(set(_instances.can_run_on(service, stack)) | {k.partition("@")[2] for k in
                             _instances.running_keys(service, stack.id)}, key=commands.rid_number)
            _page_rid = _page_radio()[0]
            _tools_here = bool(_tool_comps and rollup[stack.id] in _RUNNING and (
                not _page_rid or f"{stack.id}@{_page_rid}" in _instances.running_keys(service, stack.id)))
            g = {
                "stack": stack,
                "main": index.get(main.id) if main else None,
                "main_status": main_status,
                "statuses": ss.components,            # dict[comp_id -> ComponentStatus] (evidence etc.)
                "instance_rows": {c.id: _inst_rows[c.id] for c in stack.components if c.id in _inst_rows},
                "source_words": _words,               # comp_id -> (source, profile): the info card's row
                "update_states": upd_states,          # comp_id -> unchecked|unknown|up_to_date|behind|error
                "update_main": upd_states.get(main.id, "unchecked") if main else "unchecked",
                "update_available": any(v == "behind" for v in upd_states.values()),
                "update_component": _upd_comp,            # the behind component to deep-link to
                "update_component_is_main": _upd_is_main,  # main -> Install section; dep -> #comp-<id>
                "update_checked_ago": _checked_ago(_fresh.get("checked_at", 0)),
                # The MeshCore stack's mode pill on the Apps row and its Settings Mode block (the mode lives only
                # in Settings, per radio): the saved mode, the mode the running launch was generated with (the hint
                # shows while the stack runs and they differ), and the Mode row's form field ("" elsewhere).
                "meshcore_mode": (service.meshcore_mode_display(_view_inst)          # the shown radio's
                                  if stack.id == _meshcore_mode.STACK_ID else ""),
                "meshcore_running_mode": (service.meshcore_running_mode(_view_inst)
                                          if stack.id == _meshcore_mode.STACK_ID else ""),
                "meshcore_mode_field": (service._config_field(stack.id, "file", _meshcore_mode.NODE_ID, "mode")
                                        if stack.id == _meshcore_mode.STACK_ID else ""),
                "installed": installed,
                "has_source": has_source,
                "buildable": buildable,
                "web_client": web_client.view(service) if stack.id == web_client.DAEMON else {},
                "fetched_ver": (_fv := (service.fetched_version_state(stack.id)
                                        if buildable else {})),
                # Reuse _fv's installed instead of a second fetched_version_state read.
                "upstream": (service.graywolf_upstream_state(
                    stack.id, _installed=_fv.get("installed", "")) if buildable else {}),
                "deps": own + cross,
                "state": rollup[stack.id],
                "running": rollup[stack.id] in _RUNNING,
                "dep_stacks": [(d, rollup.get(d, "unknown")) for d in stack_deps[stack.id]],
                "bands": sorted({c.band for c in stack.components if c.band}),
                "interactive": interactive,
                "conflicts": [c for c in all_conflicts
                              if any(h in member_ids for h in c.holders)],
                "jobs": _jobs,
                "notes": [(cid, n) for cid, cs in ss.components.items() if (n := component_note(cs))]   # its row
                         + (_unconfirmed_post(stack) if rollup[stack.id] in _RUNNING else []) + _offline.get(stack.id, []),
                # a running stack's tools and their launch lines, only while it runs on the page radio (if any)
                "tools": [(c.id, c.name, service.manual_start_command(c, _inst)) for c in _tool_comps] if _tools_here else [],
                "inline": inline,
            }
            if _row_needs_body(inline or bodies, only_sid):
                g.update({
                    "hardware_block": service.hardware_block(stack.id),  # "" unless no hardware configured
                    # The daemon row's Hardware submenu shows the hardware list inline, the same view as /hardware
                    "hw_list": _hw_list_ctx(_radio_start.hardware_view(service)) if stack.id == "daemon" else None,
                    "radio_block": service.radio_mode_block(stack.id),   # "" unless the mode excludes it
                    # [] for a stack with no web UI -> no Webserver sub-section; else one entry per
                    # proxied PAGE (component with a client http/https endpoint).
                    "stack_webs": service.stack_web_views(stack.id, listeners=listeners,
                                                          fw_status=fw_status),
                    # A Password sub-section per component that declares where its self-generated UI password
                    # lives (MeshCom: + its HMAC row) — independent of web pages.
                    "ui_creds_list": service.ui_credentials_list(stack.id, _inst),   # the page radio's instance, if any
                    "pin_refusal": service.binary_install_refusal(stack.id),
                    # Gated on fetched artifacts ON DISK (fetched_artifacts_present), not on "fully built"
                    "removable": bool(buildable and service.fetched_artifacts_present(stack.id)),
                    # `run_on`: Stop's radios, the runnable and the running ones; `start_on`: instances.eligible
                    "run_on": _run_on,
                    "start_on": list(_instances.eligible(stack, service, _run_on)),
                    # the page radio's instance, if any
                    "command": service.manual_start_command(main, _inst) if interactive else "",
                    # Per-stack Settings section rendered inline on the Apps list (same data the
                    # stack-detail Settings uses): operator, component-scoped params, sources, autostart.
                    "view": (_cv := {**service.config_view(stack.id, _view_inst.band if _view_inst else "", rid=_view_rid(stack.id, "")),
                             **_instances.settings_choice(service, stack.id, "", _view_inst),
                             "live_radios": _live_radios}),   # the daemon's radio links
                    "config_groups": service.config_param_groups(stack.id, inst=_view_inst),
                    # Folded-in detail sections (all read-only / GET-safe):
                    "dep_section": service.dependency_section(stack.id),
                    # What refuses a start ([(cid, reason)]) and what starts but has a rebuild available
                    # A `skippable` part's refusal goes to start_optional (a warning); the other refusals and the
                    # rebuild list are the readiness' own
                    "start_ready": ((_sr := service.start_readiness(stack.id, _view_inst))   # its shown radio's run order;
                                    and ([b for b in _sr[0] if not stack.skippable(b[0])], _sr[1])),   # a 2-tuple: truthy
                    "start_optional": [b for b in _sr[0] if stack.skippable(b[0])],
                    # the unbuilt build providers whose start refusal starts "not built"
                    "needs_build_deps": [c for c in service.unbuilt_build_deps(stack.id)
                                         if dict(_sr[0]).get(c, "").startswith("not built")],
                    # In the daemon's Settings the panel follows the Settings switch: ITS radio
                    "daemon_params": _daemon_page.returned(service, service.daemon_params_view(stack.id, rid=(
                        _cv["radios"][0]["rid"] if _submenus.params_in_settings(stack.id) and _cv.get("radios")
                        else _dp_rid(stack.id, _live_radios, _view_inst))), _daemon_page_left(stack.id)),
                    # None when HMAC does not apply here (no flag/row); else whether it is ENABLED.
                    "hmac_enabled": service.hmac_status(stack.id),
                    # One instance's marker (the first set), with that instance's own button; not twice beside its
                    # settings view
                    "restart_required": (_rr if not (_inst and _rr and _rr.get("stack") == _instances.key(stack.id, _inst))
                                         else None) if (_rr := service.restart_required(stack.id)) else None,
                    # The page radio's copy marker, keyed `<sid>@<rid>`, when that copy exists.
                    "copy_key": _instances.key(stack.id, _inst),
                    "copy_restart_required": service.restart_required(_instances.key(stack.id, _inst)) if _inst else None,
                })
            groups.append(g)
        groups.sort(key=lambda g: (not g["running"], len(g["dep_stacks"]), g["stack"].id))
        return groups, snapshot

    def _firewall_view_safe(svc, fw, snapshot):
        try:
            view = svc.firewall_settings_view(fw)
            return {**view, "groups": _groups.firewall(svc, view, snapshot)} if view["built"] else view
        except Exception:
            return None                    # fail-safe: never break the Apps page over firewall

    def _autostart_dash_safe(svc):
        """Autostart state + last boot-restore result for the System box. Config + journal
        reads only (no privilege, no network), fail-soft: any failure renders the switch as
        unknown rather than breaking the dashboard."""
        import datetime as _dt
        out = {"on": False, "reason": "unavailable", "last": ""}
        try:
            out["on"], out["reason"] = svc.boot_restore_enabled()
        except Exception:
            return out
        try:
            st = svc.boot_restore_status()
        except Exception:
            return out
        if st is None:
            out["last"] = "no boot restore has run yet"
        elif st["state"] == "blocked":
            # LIVE condition, not a stored result — an older result here would hide why
            # nothing was restored this boot.
            out["last"] = "blocked: " + str(st.get("reason", ""))[:160]
        else:
            when = st.get("finished_at")
            ts = (_dt.datetime.fromtimestamp(when).strftime(" @ %Y-%m-%d %H:%M")  # noqa: DTZ006
                  if isinstance(when, (int, float)) else "")
            c = st.get("counts", {})
            out["last"] = (f"last run: {st['state']}{ts} — {c.get('succeeded', 0)} restored, "
                           f"{c.get('failed', 0)} failed, {len(st.get('skipped', ()))} skipped")
        return out

    def _new_networks_safe(svc):
        """Home's questions, one for each new network; none when the network cannot be read."""
        try:
            return _open_network.questions(svc)
        except Exception:
            return []

    def _open_now_safe(svc):
        """Home's red line, one entry for each network the box is in; none when the network cannot be read."""
        try:
            return _open_network.open_now(svc)
        except Exception:
            return []

    def _network_row_safe(svc):
        """The System card's Network row.
        One connection is shown: cable > Wi-Fi > own AP > modem, USB or Bluetooth network > none; one that
        NetworkManager does not manage counts too. `kind` picks the pill: `wifi` is filled with the
        signal by system.js (/api/system `wifi`); `eth` and `ap` are fixed green pills; `none` is a plain one. Fail-safe: never break the
        dashboard over the network."""
        try:
            nv = svc.network_view()
            act, up = nv.get("active") or {}, nv.get("uplink") or {}
            cable = up.get("kind") == "cable"
            joining = [d["network"] for d in nv.get("devices", ()) if d["kind"] == "wifi" and d.get("joining")]
            if nv.get("mode") == "client" and not cable and act.get("name") not in joining:
                return {"kind": "wifi", "pill": "Wi-Fi", "dev": act.get("device", ""),
                        "text": f"{act.get('name', '?')} ({act.get('address', '?')})"}
            if nv.get("mode") == "ap" and not cable:
                return {"kind": "ap", "pill": "AP",
                        "text": f"{nv.get('ap_ssid') or act.get('name', '?')} ({act.get('address', '?')})"}
            wifi = next((d for d in nv.get("devices", ()) if d["kind"] == "wifi" and d["address"]), None)
            if d := up if cable else wifi or up:
                return {"kind": "wifi" if d["kind"] == "wifi" else "eth", "dev": d["device"],
                        "pill": {"cable": "Eth", "wifi": "Wi-Fi", "modem": "Modem", "usb": "USB",
                                 "bluetooth": "Bluetooth"}.get(d["kind"], "Other"),
                        "text": f"{d['network'] or d['device']} ({d['address']})"}
            return {"kind": "none", "pill": "none", "text": f"joining {joining[0]}" if joining else "no active network"}
        except Exception:
            return None

    def _page_radio() -> tuple:
        """The request's cached (rid, band, why) of `?radio=`; `_as_page_radio` replaces it while it builds a page.
        No radio query gives ("", "", ""); an unknown radio carries a reason.
        An empty radio or a band query is a 400 by name."""
        if "lhpc.page_radio" not in request.environ:
            if "band" in request.args:
                _refuse(_BAND_REFUSAL, 400)
            rid = request.args.get("radio")
            if rid == "":
                _refuse("?radio= is empty: name a radio (?radio=rN)", 400)
            request.environ["lhpc.page_radio"] = _radio_of(rid)
        return request.environ["lhpc.page_radio"]

    def _radio_of(rid) -> tuple:
        """(rid, band, why) of a page radio `rid` (see `_page_radio`)."""
        row = next((r for r in _radios_mod.load(service.paths).radios if r.id == rid), None) if rid else None
        return ((rid, row.band, "") if row else
                ("", "", f"{rid} is not in the hardware list") if rid else ("", "", ""))

    def _stacks_context(*, only_sid=None, bodies=False):
        """The FULL Apps-page render context (all globals every per-stack body/include needs). Shared
        by the whole-page render AND the per-stack lazy-body partial, so the partial can never render
        with a missing var.
        `only_sid` (lazy partial) builds just that stack's group — the page-wide ctx below is O(1)."""
        fw_status, listeners = _render_wide_reads()
        # Rows the operator had open on their last visit (mirrored to the `lhpc_open` cookie by
        # stacks_state.js). Rendering them already-open with their body inline — like a ?open= row —
        # means a restored-open row is present at FIRST PAINT, so re-opening it never shifts the page
        # (CLS). One general mechanism: any top-level row id (a stack sid, or "controller-row").
        from urllib.parse import unquote as _unquote
        restored_open = {s for s in _unquote(request.cookies.get("lhpc_open", "")).split(",") if s}
        groups, snapshot = _stack_groups(only_sid, fw_status=fw_status, listeners=listeners,
                                         restored_open=restored_open, bodies=bodies)
        # Controller-owned Webserver component, rendered INLINE in the controller row. Cached
        # evidence only (monitor_view: no probing/mutation) — fail-safe so it never breaks /stacks.
        from lhpc.core.config import WEBSERVER_ACCESS_MODES as _WS_MODES
        try:
            _ws = service.webserver_monitor(served_via_nginx=served_via_nginx(),
                                            listeners=listeners, fw_status=fw_status).data
        except Exception:
            _ws = None
        ctx = {
            "version": __version__, "snapshot": snapshot,
            # The page's radio is preselected in each instance selector that offers it; a rid not in the list is said
            "page_radio": "?" if _page_radio()[2] else _page_radio()[0], "page_radio_why": _page_radio()[2],
            "groups": groups, "auto_install_mode": service.auto_install_mode(),
            "observed_conflicts": service.observed_conflicts(snapshot),   # band-aware
            "controller": service.controller_status(),
            "ws_mon": _ws, "ws_certs": (_ws or {}).get("pki", {}).get("clients", []),
            "ws_modes": list(_WS_MODES), "ws_p12_allowed": p12_allowed(),
            "firewall_view": _firewall_view_safe(service, fw_status, snapshot),
            "st": service.self_update_status(), "jobs": service.active_jobs(),
            "updater": service.updater_integration(),
            "dep_summary": (_dep := service.dependency_overview()),
            "dep_note_dismissed": service.dep_note_dismissed(_dep),
            "req_host": _url_host(request.host or ""),
            # Copy-paste fetch commands for the trust material, addressed at the BOX'S OWN
            # current network address (the monitor's local_ip — 10.42.0.1 in AP mode, the LAN
            # IP otherwise), per operator instruction; the viewer-reached host is only the
            # fallback when the box cannot name its address (e.g. a browser reaching it by
            # hostname would otherwise put that hostname into an scp command that only works
            # where the name resolves). Linux-PC-host assumption by design; the .p12 command
            # is the remote path for a browser that may not download (p12_allowed). These
            # are operator conveniences (SSH user + paths for a box the operator already owns),
            # not secret material, so they render in every serving mode — the scp still needs
            # the operator's own SSH credentials to run, and only ACTIVE certs are listed.
            "ws_fetch": _ws_fetch_commands(str((_ws or {}).get("local_ip") or "")
                                           or _url_host(request.host or ""), _runtime_root(),
                                           active_labels=[c.get("label", "") for c in
                                                          ((_ws or {}).get("pki", {})
                                                           .get("clients", []))
                                                          if c.get("state") == "active"]),
            "ws_console_addr": _console_addr((_ws or {}).get("desired", {}).get("port", "")),
            # 'Stacks Web Proxies' bulk form (read-only overview; ?wsg=1 re-opens it after a POST)
            "ws_stackwebs": service.stack_webs_overview(),
            "wsg_open": bool(request.args.get("wsg")),
            "tasks": service.running_tasks(),
            "operator_callsign": service.config().operator.callsign,
            "operator_callsign_legacy": service.operator_callsign_legacy(),
            "operator_callsign_suggestion": service.operator_callsign_correction(),
            "restored_open": restored_open,
            "confirm": None,
        }
        return ctx, groups, snapshot

    def _controller_extras(ctx):
        """The controller row's own three views, added to a Stacks page context `ctx`."""
        # GPS is a GLOBAL box setting and belongs to NO stack — it is not a daemon setting and
        # not a per-stack one. Rendered as its own card on this page so it is visible without
        # expanding any row; the per-stack Settings carry only their own `use_gps` switch.
        try:
            ctx.setdefault("gps_global", service.gps_view())
        except (OSError, ValueError, AttributeError, KeyError):
            ctx.setdefault("gps_global", None)          # never break the page over a view
        # Network panel (controller-row only): cached view, on every box.
        try:
            ctx.setdefault("network_view", service.network_view())
        except (OSError, ValueError, AttributeError, KeyError):
            ctx.setdefault("network_view", None)        # never break the page over a view
        try:
            ctx.setdefault("clock_view", service.clock_view())
        except (OSError, ValueError, AttributeError, KeyError):
            ctx.setdefault("clock_view", None)          # never break the page over a view

    def _render_stacks(**over):
        # The Apps page — also the home of the controller's embedded Update UI. All controller data is
        # cached-only — no live git/network/identity on a GET.
        ctx, _groups, _snapshot = _stacks_context()
        _controller_extras(ctx)
        ctx.update(over)
        new_passphrase = _passphrases.take(request.args.get("pw", "")) if request.args.get("pw") else None
        if new_passphrase:
            # One more line of the issue's result, under the Issue button (its slot); on top if that slot is absent.
            _flash_entries().append(("ok", "slot-ws-issue", Markup(
                'One-time passphrase (record it now; it is not shown again): <code id="one-time-passphrase">%s</code>'
            ) % new_passphrase))
        resp = make_response(render_template("stacks.html", **ctx))
        if new_passphrase:
            resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.get("/stacks/<sid>/body")
    def stack_body(sid: str):
        # Lazy per-stack body: the Apps page renders only OPEN stacks' bodies inline; a closed stack's
        # body (its settings/source/config forms) is fetched here when the operator expands it. Same
        # context as the whole page (so it can never miss a var), rendered read-only/GET-safe. A direct
        # `?open=<sid>` link still renders the body server-side, so this is a progressive enhancement.
        # only_sid scopes the heavy per-stack build to just this row (unknown sid -> empty -> 404).
        ctx, groups, _snapshot = _stacks_context(only_sid=sid)
        g = next((x for x in groups if x["stack"].id == sid), None)
        if g is None:
            abort(404)
        return render_template("_stack_body.html", g=g, **ctx)

    # ---- Stacks submenu levels on their own pages (the Monitor's views inline only), and a tree of them all ----
    # The descriptors (lhpc/adapters/web/submenus.py) name each level's id, parent, label and the ONE
    # partial the Stacks page includes for it; a page renders that partial with the same context.

    def _owner_menus(owner: str):
        """(Stacks context, descriptor list) of one owner: "controller" or a stack id; (None, []) if
        unknown. A stack builds only its own row (as its lazy body does); the controller none. Once
        per request and page radio."""
        memo = request.environ.setdefault("lhpc.owner_menus", {})
        key = (owner, _page_radio())
        if key not in memo:
            memo[key] = _build_owner_menus(owner)
        return memo[key]

    def _build_owner_menus(owner: str):
        if owner == _submenus.CONTROLLER:
            ctx, _groups, _snapshot = _stacks_context(only_sid=_submenus.CONTROLLER)   # no stack has that id
            _controller_extras(ctx)
            return ctx, _submenus.controller_menus(ctx)
        if service.stack(owner) is None:
            return None, []
        ctx, groups, _snapshot = _stacks_context(only_sid=owner)
        g = next((x for x in groups if x["stack"].id == owner), None)
        return (ctx, _submenus.stack_menus(g)) if g is not None else (None, [])

    def _menu_url(owner: str, mid: str) -> str:
        """A level's page URL; it keeps the page's radio (a radio switch stays on the page)."""
        return url_for("menu_page", owner=owner, mid=mid, radio=request.args.get("radio") or None)

    def _menu_return_field():
        """The hidden `return` field of a form shown on a level's page, or on a confirm page a POST
        from one renders ("" elsewhere, e.g. on the Stacks page)."""
        here = request.environ.get("lhpc.menu_return", "")
        if not here and request.method == "POST":
            here = (_menu_page_of(request.form.get("return", "")) or ("", "", "", ""))[3]
        return Markup('<input type="hidden" name="return" value="%s">') % here if here else ""

    app.jinja_env.globals["menu_return_field"] = _menu_return_field
    def _own_page(owner: str, mid: str, radio=None):
        """(endpoint, arguments) of a level whose page is an existing route, else None. The ONE
        rule for its tree link, its "page ›" and menu_page's redirect: the page's radio goes along only where the
        destination takes it and the stack runs on that radio; an RF log's writer and job come from the registry. An
        RF log without a page radio opens on the stack's lowest launch-recorded radio, a per-radio or per-instance
        file else on the stack's first radio, else r1's (never the band-less file)."""
        d = _submenus.own_page(mid, service.stack(owner) if mid.startswith("log-") else None)
        if d is None:
            return None
        args = dict(d.args)
        if d.build:                          # the newest clone/build/test log; none yet: no own page
            job = service.install_log(args["target"])
            return (d.endpoint, dict(args, job=job)) if job else None
        stack = service.stack(owner) if d.radio else None
        rids = _instances.can_run_on(service, stack) if stack is not None else []
        rid = radio if radio in rids else ""
        if d.rf:
            e = _submenus.rf_entry(d.rf)
            rid = rid or min(_instances.recorded(service, owner), key=commands.rid_number, default="")
            if e.per_radio or e.instanced:   # a stack's RF log is its radio's file too, never the band-less one
                rid = rid or (rids[0] if rids else "")
                job = e.radio_job(rid or "r1") if e.per_radio else f"{rid or 'r1'}/{e.job()}"
            else:
                job = e.job()
            args.update(target=e.writer, job=job)
        if rid:
            args["radio"] = rid
        return d.endpoint, args

    def _own_page_url(owner: str, mid: str, radio=None) -> str:
        dest = _own_page(owner, mid, radio)
        return url_for(dest[0], **dest[1]) if dest else ""

    def _level_url(owner: str, mid: str, radio=None) -> str:
        """A level's link: its own route (_own_page), else its menu page (both keep the page's radio)."""
        return _own_page_url(owner, mid, radio) or url_for("menu_page", owner=owner, mid=mid, radio=radio or None)

    def _log_preview_url(owner: str, mid: str, radio=None, source: str = "") -> str:
        """What a log panel fetches: a fixed preview source (the controller's, the webserver's, the
        firewall's), else its own page's data: a program's /api/logs/<target>, an RF log's /api/rflog/<target>."""
        if source:
            return url_for("log_preview_api", source=source)
        dest = _own_page(owner, mid, radio)
        if dest is None:
            return ""                        # a build-log entry with no log yet
        _endpoint, args = dest
        if mid.startswith("rflog-"):
            return url_for("rflog_records_api", target=args["target"], job=args["job"])
        return url_for("logs_api", **args)

    app.jinja_env.globals["level_url"] = _level_url

    def _level_url_if(owner: str, mid: str, radio=None) -> str:
        """A level's link only when that level exists for this console (e.g. the Firewall levels register only with
        a firewall view), else "": never a dead link. Builds the owner's menus once per request (memoised)."""
        try:
            return _level_url(owner, mid, radio) if _submenus.chain(_owner_menus(owner)[1], mid) else ""
        except Exception:                                  # never break the card; a menus defect is logged, not hidden
            _logging.getLogger(__name__).warning("level link %s/%s unavailable", owner, mid, exc_info=True)
            return ""

    app.jinja_env.globals["level_url_if"] = _level_url_if
    app.jinja_env.globals["log_preview_url"] = _log_preview_url
    app.jinja_env.globals["stack_logs"] = _submenus.stack_logs
    app.jinja_env.globals["log_groups"] = _submenus.log_groups
    app.jinja_env.globals["stack_build_logs"] = _submenus.stack_build_logs
    app.jinja_env.globals["daemon_views"] = _submenus.daemon_views
    app.jinja_env.globals["daemon_label"] = _submenus.daemon_label
    app.jinja_env.globals["params_in_settings"] = _submenus.params_in_settings
    app.jinja_env.globals["log_panels"] = _submenus.LOG_PANELS
    # A page outside the Stacks page names a stack's row as the Stacks crumbs do (its stack's name)
    app.jinja_env.globals["stack_label"] = lambda sid: s.name if (s := service.stack(sid)) is not None else sid

    @app.get("/stacks/<owner>/menu/<mid>")
    def menu_page(owner: str, mid: str):
        """One level opened on its own page: the breadcrumb, a bar back to the Stacks page, then the
        level's own partial (the same markup as on the Stacks page), opened. Unknown owner, unknown
        id or an id that is not this owner's (e.g. another stack's component) -> 404."""
        rid = _page_radio()[0]                                             # an empty ?radio= is a 400
        if mid == f"stack-settings-{owner}--repository":       # a Repositories URL under Settings, forwarded
            new = f"stack-install-{owner}--repositories"
            return redirect(url_for("menu_page", owner=owner, mid=new, radio=rid or None) + "#" + new)
        ctx, menus = _owner_menus(owner)
        path = _submenus.chain(menus, mid)
        if not path or path[-1].page_less:          # the Monitor's views show inline only, no page
            abort(404)
        here = path[-1]
        own = _own_page_url(owner, mid, request.args.get("radio"))
        if own:
            return redirect(own)
        request.environ["lhpc.menu_return"] = _menu_url(owner, mid)
        # The Monitor's page shows ONE view (?view=, else STATUS) on its radio (the Settings radio: the page's
        # ?radio= when it is one of the daemon's, else the first)
        kinds = [k for k, _n in _submenus.DAEMON_VIEWS]
        monitor_view = (request.args.get("view") if request.args.get("view") in kinds else kinds[0]) \
            if mid == _submenus.monitor_id(owner) else ""
        body = _level_html(owner, here, {**ctx, "monitor_view": monitor_view, "doctor_fix": request.args.get("fix", "")})
        # `body` is the output of Jinja's own autoescaped render of the level's partial, not request text
        return render_template("menu_page.html", body=Markup(_open_first_details(body)), here=here,  # noqa: S704
                               monitor_view=monitor_view,          # the Monitor's full page
                               crumbs=[(m.label, _level_url(owner, m.id, request.args.get("radio"))) for m in path],
                               show_url=_stacks_place(owner, mid), **ctx)

    def _show_url(owner: str, mid: str) -> str:
        """A log page's "‹ show in Stacks" link: its level's place (_stacks_place) when `mid` is a level of
        `owner` (the menus its crumbs build anyway), else "" (a job or build log, a program the tree does not list)."""
        return _stacks_place(owner, mid) if mid and _submenus.chain(_owner_menus(owner)[1], mid) else ""

    def _stacks_place(owner: str, mid: str) -> str:
        """The "‹ show in Stacks" link of the tree level `mid` (a menu page, /hardware, a log page): its place on the
        Stacks page, keeping the page's radio."""
        if owner == _submenus.CONTROLLER:
            return url_for("stacks_overview") + "#" + mid
        return url_for("stacks_overview", open=owner, radio=request.args.get("radio") or None) + "#" + mid

    def _log_crumbs(owner: str, mid: str, fallback: tuple = ()):
        """A log page's crumbs below Apps, from the tree: the chain down to its level `mid`, the last crumb its one
        heading. A page that is no tree entry: the chain down to the anchor level (else the owner's row), then a
        synthetic last crumb, `fallback` = (anchor level id, last crumb text)."""
        _ctx, menus = _owner_menus(owner)
        radio = request.args.get("radio")
        path = _submenus.chain(menus, mid)
        last = None
        if not path and fallback:
            top = "controller-row" if owner == _submenus.CONTROLLER else f"stackrow-{owner}"
            path, last = _submenus.chain(menus, fallback[0]) or _submenus.chain(menus, top), fallback[1]
        crumbs = [(m.label, _level_url(owner, m.id, radio)) for m in path]
        if last:
            crumbs.append((last, ""))
        return crumbs

    @app.get("/stacks/menus")
    def menu_tree():
        """Every Stacks level as one tree (native <details>, no JS); each entry opens its page."""
        ctx, groups, _snapshot = _stacks_context(bodies=True)
        _controller_extras(ctx)
        owners = [(_submenus.CONTROLLER, _submenus.controller_menus(ctx))]
        owners += [(g["stack"].id, _submenus.stack_menus(g)) for g in groups]
        return render_template("menu_tree.html", owners=[(o, _submenus.children(m)) for o, m in owners], **ctx)

    def _level_html(owner: str, level, ctx: dict) -> str:
        """One level's partial rendered as on the Stacks page (its page shows this, opened)."""
        return render_template(level.template, **{**ctx, **level.vars, "menu_owner": owner, "menu_id": level.id})

    @app.before_request
    def _menu_block_before():
        """Before the view acts, which level holds the posted form, as
        the sent `return` page showed it; the action may remove or change the form."""
        ret = request.form.get("return", "") if request.method == "POST" else ""
        if ret:
            try:
                request.environ["lhpc.menu_block"] = _menu_block_of(ret)
            except Exception:                                              # never break the POST
                request.environ["lhpc.menu_block"] = None
        if request.method == "POST":
            request.environ["lhpc.flash_n"] = len(session.get("_flashes", []))

    def _acted_level() -> str:
        """The level a POST acted on: on a level page the level that holds the form (menu_block);
        from the Apps page the `_level` field stacks_state.js adds ("<owner>/<level id>"), checked against that
        owner's levels. "" when unknown (the result shows on top)."""
        block = request.environ.get("lhpc.menu_block")
        if block:
            return block[1]
        owner, _sep, mid = request.form.get("_level", "").partition("/")
        if not owner or not mid:
            return ""
        with _flashes_untouched():
            return mid if _submenus.chain(_owner_menus(owner)[1], mid) else ""

    def _result_place() -> str:
        """The clicked row of a POST (`_slot`), more precise than its level, else the acted level; a bad `_slot` is
        ignored."""
        slot = request.form.get("_slot", "")
        try:
            return slot if _SLOT_ID.fullmatch(slot) else _acted_level()
        except Exception:                                                  # never break the POST's answer
            return ""

    @app.after_request
    def _address_results(response):
        """Every result a POST flashed WITHOUT an address (`@<panel>`) is addressed to the clicked row (`_slot`),
        else to the acted level, so it shows under that node (page_actions' slot) when the next page renders it; else on
        top. An addressed result keeps its address."""
        if request.method != "POST" or "lhpc.flash_n" not in request.environ:
            return response
        flashes = session.get("_flashes") or []
        new = flashes[request.environ["lhpc.flash_n"]:]
        if not any("@" not in str(cat) for cat, _msg in new):
            return response
        level = _result_place()
        if level:
            n = request.environ["lhpc.flash_n"]
            session["_flashes"] = flashes[:n] + [(cat if "@" in str(cat) else f"{cat} @{level}", msg)
                                                 for cat, msg in new]
        return response

    @app.after_request
    def _open_result_nodes_hook(response):
        """An Apps page that rendered a row result opens every node around that banner, so a result
        never arrives hidden in a closed node. Only when a row result rendered (no-op elsewhere)."""
        if (getattr(_g, "row_result_shown", False) and request.method == "GET" and response.mimetype == "text/html"
                and not response.direct_passthrough):
            response.set_data(_open_result_nodes(response.get_data(as_text=True)))
        return response

    @app.after_request
    def _menu_return(response):
        """A POST sent from a level's page returns to the
        page of the level that holds its form (or that level's nearest ancestor on the way up from
        the sent page), with the action's owner and radio. Only when the view redirects to the Stacks
        page with navigation keys only (`_NAV_KEYS`). Otherwise the view's redirect stays, subject to
        `_stacks_fallback` for a Stacks redirect without a named stack."""
        ret = request.form.get("return", "") if request.method == "POST" else ""
        if not ret or response.status_code not in (301, 302, 303, 307, 308):
            return response
        loc = urlsplit(response.headers.get("Location", ""))
        query = parse_qs(loc.query)
        if (loc.path != url_for("stacks_overview") or (loc.netloc and loc.netloc != request.host)
                or set(query) - _NAV_KEYS):
            return response
        try:
            block = request.environ.get("lhpc.menu_block")
            target = (_menu_return_target(block, query, loc.fragment) if block else "") \
                or _stacks_fallback(query, loc.fragment)
        except Exception:                                                  # never break the POST's answer
            target = ""
        if target:
            response.headers["Location"] = target
        return response

    @contextmanager
    def _as_page_radio(radio: str):
        """Build and render as the page of `radio` would (a POST has no page radio of its own: the
        levels of a per-radio Settings exist on that radio's page only)."""
        saved = request.environ.get("lhpc.page_radio")
        request.environ["lhpc.page_radio"] = _radio_of(radio)
        try:
            yield
        finally:
            if saved is None:
                request.environ.pop("lhpc.page_radio", None)
            else:
                request.environ["lhpc.page_radio"] = saved

    def _internal_url(url: str):
        """The internal-URL parse: the urlsplit parts of a path on this app, or None (a scheme, a
        host, `//`, a backslash, or a URL urlsplit refuses, e.g. `//[`)."""
        try:
            parts = urlsplit(url)
        except ValueError:                                                 # a malformed authority
            return None
        return None if parts.scheme or parts.netloc or "//" in url or "\\" in url else parts

    def _menu_page_of(ret: str):
        """(owner, id, radio, URL) of the level page `ret` names, or None: an internal path only
        (_internal_url, no fragment), `/stacks/<owner>/menu/<id>` of an id that owner has, and at
        most a `radio` query."""
        parts = _internal_url(ret)
        if parts is None or parts.fragment:
            return None
        segs = parts.path.split("/")
        if len(segs) != 5 or segs[:2] != ["", "stacks"] or segs[3] != "menu":
            return None
        query = parse_qs(parts.query, keep_blank_values=True)
        if set(query) - {"radio"} or any(len(v) != 1 or not v[0] for v in query.values()):
            return None
        owner, mid, radio = unquote(segs[2]), unquote(segs[4]), query.get("radio", [""])[0]
        with _as_page_radio(radio):
            if not _submenus.chain(_owner_menus(owner)[1], mid):
                return None
        return owner, mid, radio, url_for("menu_page", owner=owner, mid=mid, radio=radio or None)

    def _menu_block_of(ret: str):
        """(owner, level id, radio) of the level whose page holds the posted form: the first of the
        sent page's level and its ancestors whose partial renders a form with this POST's action,
        query and hidden fields (but the CSRF token and `return`); None if there is none."""
        page = _menu_page_of(ret)
        if page is None:
            return None
        owner, mid, radio, _url = page
        with _as_page_radio(radio), _flashes_untouched():
            ctx, menus = _owner_menus(owner)
            for level in reversed(_submenus.chain(menus, mid)):
                if _renders_form(_level_html(owner, level, ctx), request.path, request.args, request.form):
                    return owner, level.id, radio
        return None

    @contextmanager
    def _flashes_untouched():
        """The pre-action render reads no flash for good: a panel slot in it (panel_results) pops the
        pending flashes from the cookie store; they are put back, and the request's flash caches are
        reset, so the page after the POST still shows them."""
        saved = session.get("_flashes")
        try:
            yield
        finally:
            if saved is not None:
                session["_flashes"] = list(saved)
            request_ctx.flashes = None
            for name in ("flash_entries", "flash_taken"):
                _g.pop(name, None)

    def _action_owner(query: dict) -> str | None:
        """The stack the action's Stacks redirect opens (`open`/`cfg`/`dp`/`inst`), if any."""
        named = [v[0] for k in ("open", "cfg", "dp", "inst") for v in [query.get(k)] if v]
        return next((n for n in named if service.stack(n) is not None), None)

    def _menu_return_target(block, action_query: dict, dest: str) -> str:
        """The page URL (with its #id) of the level `block` = (owner, id, radio), if the action may
        return there, else "". The action's owner is the stack its redirect opens, else the owner one
        of whose levels its #anchor `dest` is; the level's owner must be it. The action's radio, when
        it names one, is the page's (a page without a radio gets it: it showed that radio's
        instance)."""
        owner, level_id, radio = block
        stack_owner = _action_owner(action_query)
        if stack_owner is not None and stack_owner != owner:
            return ""
        want = (action_query.get("radio") or [""])[0]
        if want and radio and want != radio:
            return ""                                                      # another radio's page
        with _as_page_radio(radio):
            menus = _owner_menus(owner)[1]
        if stack_owner is None and not _submenus.chain(menus, dest):
            return ""                                                      # not this owner's action
        return url_for("menu_page", owner=owner, mid=level_id, radio=radio or want or None) + "#" + level_id

    def _stacks_fallback(query: dict, dest: str) -> str:
        """A POST from a level page that does not return there lands on the Stacks
        page with the action's stack open and its radio. A view redirect that names no stack gets
        `open=<the stack whose level the #anchor is>` and, when it names no radio, the anchor's
        instance radio (`…@rN`); "" (the view's redirect stays) for a controller or unknown anchor."""
        owner = _action_owner(query)
        if owner is not None and query.get("radio"):
            return ""
        if owner is None:
            owner = next((s.id for s in service.stacks() if s.id in dest
                          and _submenus.chain(_owner_menus(s.id)[1], dest)), None)
        if owner is None:
            return ""
        args = {k: v[0] for k, v in query.items()}
        args.setdefault("open", owner)
        if "@" in dest and "radio" not in args:
            args["radio"] = dest.rsplit("@", 1)[1].split("--")[0]
        return url_for("stacks_overview", **args) + ("#" + dest if dest else "")

    @app.get("/stacks")
    def stacks_overview():
        _page_radio()                                                      # an empty ?radio= is a 400
        # Redirect a nonempty `rid` to `radio` when `radio` is absent.
        if request.args.get("rid") and "radio" not in request.args:
            args = {k: v for k, v in request.args.items() if k != "rid"}
            return redirect(url_for("stacks_overview", **args, radio=request.args["rid"]))
        return _render_stacks()

    @app.post("/self-update/check")
    def self_update_check():
        if not _csrf_ok():
            abort(400)
        res = service.self_update_check()          # NETWORK (explicit): git fetch, refresh cache
        flash(res.summary, "ok" if res.ok else "warn")
        return redirect(url_for("stacks_overview") + "#controller-update")

    @app.post("/self-update/recover")
    def self_update_recover():
        # "Clear stuck update": the shell's `--recover-request`, but a request still waiting to start is left alone
        if not _csrf_ok():
            abort(400)
        res = service.self_update_recover_request(keep_pending=True)
        one_cleared = "cleared" in res.data or res.data.get("guard") == "cleared"
        if res.ok and not one_cleared:
            text = "Nothing was stuck."
        elif res.ok:
            # "again" only when the panel below offers its update button, and the update can run from here
            updater = service.updater_integration()
            offered = (updater["managed"] and (updater["status"] == "ok" or updater["fixable"])
                       and service.self_update_status().get("update_available") and not service.active_jobs())
            text = "Cleared. You can update again." if offered else "Cleared."
        elif one_cleared:
            text = res.summary                                    # one half cleared, the other not: it names both
        elif res.data.get("state") == "running" and "guard" not in res.data:
            text = "Not cleared: that update is still running."
        else:
            text = " ".join(("Not cleared:", res.summary, *(d.strip() for d in res.details)))
        flash(text, "ok" if res.ok else "warn")
        return redirect(url_for("stacks_overview") + "#controller-update")

    @app.post("/source-check/<target>")
    def source_check(target: str):
        # DEDICATED route, deliberately NOT an /action op: probing remote freshness is non-mutating
        # and needs no confirm stage, so it must not inherit the lifecycle dispatch that
        # install/build/start/stop share. `target` is a stack id or a component id.
        if not _csrf_ok():
            abort(400)
        sid = service.stack_of(target)
        if sid is None:
            abort(404)                             # unknown target -> 404, and no network
        res = service.source_check(target)         # NETWORK (explicit): git ls-remote, refresh cache
        flash(f"{res.summary} {' '.join(res.details[:6])}", "ok" if res.ok else "warn")
        # A shared component's check (e.g. the daemon shown under Chat) returns to the stack whose page sent it,
        # where its row (and the result under it) is; else the target's own stack
        page = _menu_page_of(request.form.get("return", "")) if request.form.get("return") else None
        st = service.stack(page[0]) if page else None
        if st is not None and (st.component(target) is not None or page[1].startswith(f"comp-{target}")):
            sid = st.id                            # its own component, or a provider shown as this stack's level
        return _install_back(sid)                  # land on the stack's Install section

    @app.post("/network/<op>")
    def network_action(op: str):
        # Wi-Fi Network panel: its networks and its access point. POST + CSRF; 404 for an action this box does not
        # have (`ap_switch.actions`), unless NetworkManager is silent: then it is not known which it has. The connect flow is
        # two-stage (dedicated confirm page — the AP drops with the session) and
        # respond-first: the detached finalize helper does the activation.
        if not _csrf_ok():
            abort(400)
        back = redirect(url_for("stacks_overview", open="network")
                        + "#controller-network")
        silent = service.network_view()["silent"]      # first: it also reads anew which access point the box has
        if op not in _ap_switch.actions(service):
            if not silent:
                abort(404)
            flash(_ap_switch.SILENT, "warn")
            return back
        confirmed = request.form.get("confirmed") == "yes"
        ticked = op in ("connect", "ap", "ap-on") and request.form.get("allow_console") == "1"
        tick = _open_network.tick(service, op != "connect") if ticked else {}
        if ticked and _changed_since("shown_opens", tick["opens"], "What the tick opens", "the button"):
            return back
        if op == "scan":
            res = service.network_scan()
            flash(res.summary, "ok" if res.ok else "warn")
            return back
        if op in ("autojoin", "forget"):
            uuid = request.form.get("uuid", "")
            res = (service.network_autojoin(uuid, request.form.get("on") == "1", ask=not confirmed) if op == "autojoin" else
                   service.network_forget(uuid, ask=not confirmed, warned=request.form.get("shown_warning", "") if confirmed else None))
            if res.data.get("ask"):
                return render_template("network_confirm.html", op_target=op, uuid=uuid, question=res.summary, details=res.details,
                                       warning=_ap_switch.warnings(res.details))
            flash(res.summary, "ok" if res.ok else "warn")
            return back
        if op == "password":
            uuid = request.form.get("uuid", "")
            view = service.network_view()
            name = next((c["name"] for c in view["stored"] if c["uuid"] == uuid), "")
            res = service.network_password(uuid, request.form.get("psk", "")) if confirmed or not name else None
            if not view["read"] and not (res and res.ok):               # the question would leave its warning out
                res = res or _ap_switch.ap_network.unread_refusal(f"change the password of '{name}'")
            elif res is None or (name and not res.ok):
                gone = _ap_switch.no_way_in(view, name)
                return render_template("network_confirm.html", op_target=op, uuid=uuid, refused=res, question=f"Change the password of '{name}'?",
                                       details=[*([f"[warn] A wrong password shows only when the box joins '{name}' again. {gone}."] if gone else []),
                                                "It replaces the stored one in the system's own settings. The stored password is never shown.",
                                                "What is connected stays connected. The box uses the new password at the next join."])
            flash(res.summary, "ok" if res.ok else "warn")
            return back
        if op == "ap-cidr":
            # NA: the AP subnet setting through the one apply (phrase first, then the value; never stripped).
            res = service.network_set_ap_cidr(request.form.get("ap_cidr", ""),
                                              request.form.get("confirm_phrase", "").strip())
            flash(res.summary, "ok" if res.ok else "warn")
            return back
        if op == "look":
            res = service.network_look_now(ask=not confirmed)
            if res.data.get("ask"):
                return render_template("network_confirm.html", op_target=op, uuid="", question=res.summary, details=res.details)
            flash(res.summary, "ok" if res.ok else "warn")
            return back
        if op in ("ap", "ap-on"):
            # A start asks first, like connect: the session dies with it. On cuts nothing, so it asks only for the name and
            # password of a first access point, and leaves the console's settings as they are.
            # `without_login`, here and below: the ids of what the question named beside the tick.
            switch = service.network_ap_now if op == "ap" else service.network_ap_on
            plan = None if confirmed else switch(apply=False)
            confirmed = confirmed or (op == "ap-on" and not plan.data.get("make"))
            form = {"ssid": request.form.get("ssid", "").strip(), "allow_console": request.form.get("allow_console") == "1",
                    "without_login": request.form.get("without_login", "").split(), "card": request.form.get("card", ""),
                    "pages": tick.get("ids")}
            res = switch(apply=True, psk=request.form.get("psk", ""), **form) if confirmed else None
            if op == "ap" and not (res and res.ok) and not service.network_view()["read"]:   # the question would leave its warnings out
                flash((res or _ap_switch.ap_network.unread_refusal()).summary, "warn")
                return back
            if res is None or (not res.ok and not service.network_supported()):
                # Asked first; a refused start of the panel's own access point asks again, with what stood in the way
                # and the password empty.
                plan = plan or switch(apply=False)
                # The tick is on at first also beside the names of what has no login: this access point is a way to the box.
                shown = {**plan.data, "allow_console": (form["allow_console"] or not res) and not plan.data.get("why_not"), "picked": form["card"]}
                if res and shown.get("make"):
                    shown["ssid"] = form["ssid"]
                return render_template("network_confirm.html", op_target=op, uuid="", refused=res, plan=shown,
                                       restart=plan.data.get("restart"), question=plan.summary, details=plan.details)
            flash(res.summary, "ok" if res.ok else "warn")
            return back
        if op in ("ap-off", "ap-remove"):
            # The yes counts for the warning that the page showed: with a new one the question comes again.
            res = service.network_ap_off(remove=op == "ap-remove", apply=confirmed, warned=request.form.get("shown_warning", ""))
            if res.ok and not confirmed and op == "ap-off" and res.data.get("runs") is False and not res.data.get("warns"):
                res, confirmed = service.network_ap_off(apply=True, warned=""), True
            if res.ok and not res.data.get("done") and (not confirmed or res.data.get("warns")):
                return render_template("network_confirm.html", op_target=op, uuid="", question=res.summary, details=res.details,
                                       warning=res.data.get("warns"))
            flash(res.summary, "ok" if res.ok else "warn")
            return back
        # connect: the PASSWORD and the tick that opens LHPC to the network are on the confirm page (stage 1 never sees the
        # password, stage 2 reads it once and it is never echoed into any response).
        ssid = request.form.get("ssid", "")
        uuid = request.form.get("uuid", "")
        psk = request.form.get("psk", "")
        card = request.form.get("card", "")
        hidden = request.form.get("hidden") == "1"
        if not confirmed:
            plan = service.network_connect(ssid=ssid, uuid=uuid, card=card, apply=False)
            if not plan.ok:
                flash(plan.summary, "warn")
                return back
            return render_template("network_confirm.html", op_target="connect",
                                   ssid=ssid, uuid=uuid, hidden=hidden, **plan.data,
                                   question=plan.summary, details=plan.details)
        res = service.network_connect(ssid=ssid, uuid=uuid, psk=psk, card=card, hidden=hidden,
                                      allow_console=request.form.get("allow_console") == "1",
                                      without_login=request.form.get("without_login", "").split(), pages=tick.get("ids"), apply=True)
        flash(res.summary, "ok" if res.ok else "warn")
        return back

    @app.post("/power/<kind>")
    def power(kind: str):
        # Dashboard Reboot / Shut down. POST-only + CSRF; 404 for an unknown kind AND while the
        # polkit-rule dependency is unsatisfied (the hidden feature stays hidden — the buttons
        # only render when `power_supported()`). Stage 1 renders the dedicated confirm page
        # ("do you really want to…"); stage 2 applies via the service (handshake + pending
        # marker + bounded respond-first trigger) and redirects with the typed result.
        if not _csrf_ok():
            abort(400)
        if kind not in ("reboot", "poweroff") or not service.power_supported(kind):
            abort(404)
        # The yes counts for the red warnings that the page showed: with a new one the question comes again.
        plan, shown = service.power_action(kind, apply=False), request.form.get("shown_warning", "")
        if request.form.get("confirmed") != "yes" or _ap_switch.warns_anew(plan.details, shown):
            return render_template("power_confirm.html", kind=kind, warning=_ap_switch.warnings(plan.details),
                                   question=plan.summary, details=plan.details)
        # The record names the client only by a certificate nginx verified (it sets both headers)
        _dn = request.headers.get("X-LHPC-Client-DN", "") if request.headers.get("X-LHPC-Client-Verify") == "SUCCESS" else ""
        res = service.power_action(kind, apply=True, client=_dn)
        flash(res.summary + ((" " + "; ".join(d.strip() for d in res.details))
                            if res.details else ""),
              "ok" if res.ok else "warn")
        return redirect(url_for("dashboard"))

    @app.post("/clock/<op>/<what>")
    def clock_action(op: str, what: str):
        # The Time page: `sync` on/off at once, `use` a row after the confirm page. POST + CSRF; 404 for anything else and
        # while the polkit rule is missing (the buttons are hidden then). `shown_value` is the browser's time or what the
        # confirm page asked about; the hand row posts a date and a time.
        if not _csrf_ok():
            abort(400)
        if not (what in {"sync": ("on", "off"), "use": _clock_controls.ROWS}.get(op, ()) and service.clock_supported()):
            abort(404)
        if op == "sync":
            res = service.clock_sync(what == "on")
        else:
            form = request.form
            value = form.get("shown_value") or f"{form.get('date', '')} {form.get('time', '')}".strip()
            apply = form.get("confirmed") == "yes"
            res = service.clock_use(what, value=value, apply=apply)
            if res.ok and not apply:
                return render_template("clock_confirm.html", row=what, question=res.summary, details=res.details,
                                       plan=res.data)
        time_row = url_for("stacks_overview", open="time") + "#time-row"
        crl = res.data.get("crl") if op == "use" else ""            # "" = no set was tried: the clock did not move
        if crl and (not res.ok or crl != "current"):
            # A set was tried and did not end ok (a timed-out one may still set the clock later, after the CRL check),
            # or the CRL check acted (nginx's reload may end after this answer) or left the CRL out of date or
            # unreadable: a redirect's new connection could meet the old list and be refused, so this connection
            # carries the result; the Time page follows a moment later.
            resp = Response(render_template("clock_set.html", summary=res.summary, time_row=time_row))
            resp.headers["Refresh"] = f"5; url={time_row}"
            return resp
        flash(res.summary, "ok" if res.ok else "warn")
        return redirect(time_row)

    @app.route("/console/restart", methods=["GET", "POST"])
    def console_restart():
        # Home's Restart console: a routine restart, so it runs directly (no confirm page). Every gate
        # runs now (a refusal flashes on Home); the "Restarting" page is answered first and the request
        # marker, which makes the update helper unit stop and start this console, is written only after
        # the response was closed — the same deferred call as the one-click update.
        if request.method != "POST":                    # GET and its automatic HEAD never restart
            return redirect(url_for("dashboard"))          # reload / Back through the outage
        if not _csrf_ok():
            abort(400)
        res = service.self_update_trigger(restart=True, queue=False)
        if not res.ok:
            flash(res.summary, "warn")
            return redirect(url_for("dashboard"))

        def _queue_restart() -> None:
            late = service.self_update_trigger(restart=True)
            if not late.ok:
                print(f"WARN console restart not queued after the Restarting page: {late.summary}",
                      file=sys.stderr, flush=True)

        resp = Response(render_template("updating.html", version=__version__, restart=True))
        resp.call_on_close(lambda: _defer(_UPDATE_QUEUE_DELAY_S, _queue_restart))
        return resp

    @app.post("/graywolf/upstream-check/<target>")
    def graywolf_upstream_check(target: str):
        # Fetched-package upstream check (GitHub releases API) — like source-check: non-mutating,
        # network, POST-only, its own route (never a GET, never the lifecycle dispatch).
        if not _csrf_ok():
            abort(400)
        sid = service.stack_of(target)
        if sid is None or not (service.graywolf_upstream_state(sid)):
            abort(404)
        res = service.graywolf_upstream_check(sid)
        flash(res.summary, "ok" if res.ok else "warn")
        return _install_back(sid)

    @app.post("/graywolf/upstream-update/<target>")
    def graywolf_upstream_update(target: str):
        # One-click update to the latest upstream release (checksums.txt verified). MUTATING,
        # so CSRF-protected; a normal POST applies (no separate confirm — the operator clicked
        # the Update button that only appears when upstream is genuinely ahead).
        if not _csrf_ok():
            abort(400)
        sid = service.stack_of(target)
        if sid is None or not (service.graywolf_upstream_state(sid)):
            abort(404)
        res = service.graywolf_upstream_update(sid, apply=True)
        flash(res.summary + (" " + "; ".join(res.details) if res.details else ""),
              "ok" if res.ok else "warn")
        return _install_back(sid)

    @app.route("/self-update/apply", methods=["GET", "POST"])
    def self_update_apply():
        # One-click self-update. The running console cannot apply in-process (it holds the
        # controller-runtime lock SHARED so its own code is never mutated underneath it);
        # a confirmed request starts the PARAMETER-FREE updater unit, which stops this
        # service, applies (all gates), syncs the venv and starts the console again.
        if request.method != "POST":                    # GET and its automatic HEAD never apply
            # Both stages render INLINE at this URL, so the browser tab stays on /self-update/apply.
            # A stray GET (reload, Back button, or the browser re-requesting through the restart
            # outage) must NOT 405 — send it to the controller row instead.
            return redirect(url_for("stacks_overview") + "#controller-update")
        if not _csrf_ok():
            abort(400)
        st = service.self_update_status()
        if request.form.get("confirmed") != "yes":
            # Stage 1 — confirm: warn about the automatic stop/update/restart. The dirty AND
            # diverged states are checked FRESH here (local git only, POST-time) — if either holds,
            # a normal update is refused and the discard-consent checkbox is the operator's explicit
            # agreement to force (reset --hard + clean). SHOW the evidence: the exact paths that a
            # force would discard, and how far the history diverged. Consent to a discard you cannot
            # see is not consent.
            _dirty = service.self_update_local_dirty()
            _diverged = service.self_update_ff_blocked()
            if st.get("have_upstream") and not st.get("update_available") and not (_dirty or _diverged):
                # Nothing to update (the panel says "Up to date."): no confirm to stop the console.
                flash("Already up to date.", "ok")
                return redirect(url_for("stacks_overview") + "#controller-update")
            _ahead, _behind = service.self_update_divergence() if _diverged else (0, 0)
            return _render_stacks(confirm={"dirty": _dirty,
                                           "diverged": _diverged,
                                           "changes": service.self_update_local_changes() if _dirty else (),
                                           "ahead": _ahead, "behind": _behind,
                                           "branch": service.self_update_branch(),
                                           "update_available": st.get("update_available")})
        # Stage 2 — trigger. Consent only sets the request marker's payload bit
        # (normal|overwrite); a stale overwrite tick with a meanwhile-clean, fast-forwardable tree
        # drops to normal. repair_and_trigger delegates straight to the marker trigger when the units
        # are already canonical, and otherwise migrates a non-canonical same-root deployment (old/%h units,
        # no .path) to the canonical set first — all in this one click — except compatible units
        # (another release's): those it refuses, naming `lhpc self-update --repair-integration`.
        overwrite = (request.form.get("overwrite") == "yes"
                     and (service.self_update_local_dirty() or service.self_update_ff_blocked()))
        # Every gate runs NOW (a refusal stays on /stacks); the marker itself is written only
        # after the response was closed, with a 1 s delay for any remaining flush — see
        # _UPDATE_QUEUE_DELAY_S.
        res = service.self_update_repair_and_trigger(overwrite=overwrite, queue=False)
        if not res.ok:
            flash(res.summary, "warn")
            return _render_stacks()

        def _queue_update() -> None:
            late = service.self_update_trigger(overwrite=overwrite)
            if not late.ok:
                print(f"WARN one-click update not queued after the Restarting page: {late.summary}",
                      file=sys.stderr, flush=True)

        resp = Response(render_template("updating.html", version=__version__))
        resp.call_on_close(lambda: _defer(_UPDATE_QUEUE_DELAY_S, _queue_update))
        return resp

    @app.get("/stacks/openhop-login/<page_id>")
    def openhop_login(page_id: str):
        """Opens an openHop dashboard logged in; 404 for any other page and while it is not proxied."""
        address, ticket = _openhop_store.login_address(service, page_id, _url_host(request.host or ""))
        if not address:
            abort(404)
        if not ticket:
            secret = _openhop_store.login_secret_path(service, page_id)
            return render_template("error.html", code=503, message="No automatic login: the login-signing secret of this "
                                   "openHop is missing or unusable. Log in with the password. For a new secret remove "
                                   f"the file {secret} if it is there, then restart MeshCore."), 503
        return redirect(f"{address}#{ticket}", 303)

    @app.get("/stacks/<stack_id>")
    def stack_detail(stack_id: str):
        # Redirects to the stack's row on the /stacks overview. Unknown stack -> 404.
        if service.build_snapshot().stack(stack_id) is None:
            abort(404)
        return redirect(url_for("stacks_overview", open=stack_id) + "#stackrow-" + stack_id)

    @app.post("/interactive/<stack_id>/dismiss")
    def interactive_dismiss(stack_id: str):
        if service.stack(stack_id) is None:
            abort(404)
        if not _csrf_ok():
            abort(400)
        service.dismiss_interactive(stack_id)
        return redirect(url_for("dashboard"))

    @app.post("/hardware/changes/dismiss")
    def hardware_changes_dismiss():
        """The hotplug banner's ✕ deletes exactly the lines it showed."""
        if not _csrf_ok():
            abort(400)
        if not _hotplug.dismiss(service, request.form.getlist("id")):
            flash("The hardware changes could not be closed right now (busy); try again", "warn")
        return redirect(url_for("dashboard"))

    @app.post("/welcome/dismiss")
    def welcome_dismiss():
        if not _csrf_ok():
            abort(400)
        service.dismiss_welcome_note()
        return redirect(request.referrer or url_for("dashboard"))

    @app.post("/dependencies/dismiss")
    def dep_note_dismiss():
        # Only the OPTIONAL/GUI note is dismissable — the mandatory-missing and restart-pending
        # banners are a different branch of the same if/elif and stay permanent.
        if not _csrf_ok():
            abort(400)
        service.dismiss_dep_note(service.dependency_overview())
        return redirect(request.referrer or url_for("stacks_overview"))

    def _api_radio(rid: str) -> str:
        """The band of radio `rid` (the radio row's) for a per-radio daemon view or setting;
        a rid that is no enabled radio of the hardware list is a 404 with its reason (JSON), never a 500."""
        from lhpc.core import radio_start
        _inst, band, why = radio_start.daemon_radio(service, rid)
        if why:
            abort(make_response(jsonify(error=why), 404))
        return band

    def _dp_rid(stack_id: str, radios: list, inst=None) -> str:
        """The radio a stack's daemon panel shows and saves. The daemon's own: the page radio, else its first enabled
        radio of `radios` (view_radios). A client stack's: the radio of `inst`, the instance its Settings show, when the
        stack can run there, else its first radio able to run it. Never a band's."""
        if service._is_daemon_target(stack_id):
            return _view_rid(stack_id, "") or (radios[0][0] if radios else "")
        able = _instances.radios_able(service, stack_id)
        return inst.rid if inst is not None and inst.rid in able else next(iter(able), "")

    def _view_rid(stack_id: str, band: str) -> str:
        """The page radio (`?radio=rN`) as a stack's views take it: "" without one, or for a rid that is no
        enabled radio (of `band` when one is given)."""
        from lhpc.core import radio_start
        rid = _page_radio()[0]
        if not rid:
            return ""
        _inst, rband, why = radio_start.daemon_radio(service, rid)
        return "" if why or (band and rband != band) else rid

    @app.get("/api/daemon/<rid>")
    def daemon_api(rid: str):
        # The dashboard's per-radio column polls this every 3 s. It is a GET, so by this app's
        # contract it must be READ-ONLY: the channel fields come from the PASSIVE read, which never
        # puts the radio into CAD (a CAD scan can destroy a frame in flight).
        band = _api_radio(rid)
        view = service.daemon_view(band, rid)
        channel = service.daemon_channel(band, rid) if view.reachable else {}
        from lhpc.core import radio_start
        # GET RADIO (only a daemon that has it, 1.5.0 on) only on `?radio=1`: the Monitor's RADIO view and Home's
        # RX-TX Monitor (its FREQ/PWR/BW/SF line) ask it; every other poll never waits on it
        radio = radio_start.read_daemon_radio(service, band, rid, view) if request.args.get("radio") == "1" else {}
        return jsonify(rid=rid, band=band, reachable=view.reachable, ready=view.ready,
                       radio_state=view.radio_state,
                       label=_submenus.daemon_label(view.ready, view.reachable, view.radio_state),
                       status=view.status,
                       stats=view.stats, channel=channel, radio=radio,
                       last_rx=_rflog.last_rx(service, rid, view.stats),
                       feed=service.daemon_feed(band, 40, rid))

    @app.get("/api/daemon/<rid>/feed")
    def daemon_feed_api(rid: str):
        # The "RX/TX activity" window polls ONLY this: the feed from the daemon's log, without the
        # daemon view's reads. Nothing here touches the radio.
        band = _api_radio(rid)
        return jsonify(rid=rid, band=band, feed=service.daemon_feed(band, 40, rid))

    @app.post("/api/daemon/<rid>/scan")
    def daemon_scan_api(rid: str):
        # A real CAD measurement, on explicit operator request only.
        #
        # POST + CSRF, NOT a GET: this is state-changing by this app's contract — it takes the
        # radio mutex, puts the chip into CAD and can destroy a frame that is arriving. Encoding
        # it as a nominally-safe GET would let a refresh, prefetch or retry fire it. No confirm
        # page: the button click is sufficient operator intent.
        if not _csrf_ok():
            abort(400)
        band = _api_radio(rid)
        view = service.daemon_view(band, rid)
        channel = service.daemon_channel_scan(band, rid) if view.reachable else {}
        return jsonify(rid=rid, band=band, reachable=view.reachable, channel=channel)

    @app.get("/api/daemon/<rid>/socket")
    def daemon_socket_api(rid: str):
        # READ-ONLY live poll of the CONF socket for the "View Socket" monitor: one bounded,
        # sanitised status line per request (the radio validated -> never an arbitrary socket path;
        # fail-closed to '' when unreachable). The window/polling live entirely in the browser.
        band = _api_radio(rid)
        line = service.daemon_socket_line(band, rid)
        return jsonify(rid=rid, band=band, line=line, reachable=bool(line))

    @app.post("/radio/<rid>/set/<key>")
    def radio_set(rid: str, key: str):
        # The Apply beside one row of the daemon's page: the row's value goes to the radio at once, nothing is
        # saved. The service checks the key and the value; the SET itself transmits nothing.
        if not _csrf_ok():
            abort(400)
        _api_radio(rid)
        value, shown = request.form.get("dp_" + key, ""), _daemon_page_form(service.DAEMON_STACK_ID)
        result = _daemon_page.apply_one(service, rid, key, value, shown)
        # a SET the daemon does not report back is a warning, not a success
        _flash_lines(result, "ok" if result.ok and result.data.get("confirmed") else "warn")
        return _daemon_page_back(rid, shown, result, {key: value} if result.ok else {})

    def _redirect_for(target: str, rid: str = ""):
        # Actions launched from the dashboard return to the dashboard; otherwise land on the
        # target's stack row on the /stacks overview, on its instance's radio (`radio=`, never a band).
        if request.form.get("from") == "dash":
            return redirect(url_for("dashboard"))
        sid = service.stack_of(target)
        return (redirect(url_for("stacks_overview", open=sid, radio=rid or None) + "#stackrow-" + sid)
                if sid else redirect(url_for("dashboard")))

    def _install_back(stack_id: str):
        # TARGET-SPECIFIC: reopen ONLY this stack's row + its Install panel and scroll there, so a
        # refused start lands on the Install/Build buttons instead of wherever the page last was.
        # Always /stacks — even for a dashboard-launched start, since the buttons only exist here.
        return redirect(url_for("stacks_overview", open=stack_id, inst=stack_id)
                        + "#stack-install-" + stack_id + "--actions")

    def _settings_back(target: str, refusal, rid: str = ""):
        """A start/restart refused over the SAVED identity: flash the refusal, with a link to the first refused
        field, and send the operator to the stack's Settings with the offending row(s) marked (`?cfg=`
        force-opens the section, `?bad=` names the `c_`/`f_` fields `_stack_settings.html` highlights).
        Nothing is persisted about the refusal — an ordinary refusal is an ordinary flash (settled decision)."""
        sid = service.stack_of(target) or target
        fields = [str(f) for f in (refusal.data.get("enforce_fields") or ())]
        link = Markup(' <a href="#bad-%s">Go to the field</a>') % fields[0] if fields else ""
        flash(Markup("%s%s") % (refusal.summary, link), "warn")
        bad = ",".join(fields)
        # The refused instance's own settings (`radio=`), where the saved value the refusal judged lives
        return redirect(url_for("stacks_overview", cfg=sid, bad=bad or None, radio=rid or None)
                        + "#stack-settings-" + sid)

    def _warned_heads() -> dict:
        """The HEADs the confirmed update's warnings named; {} when none (or unreadable)."""
        try:
            heads = _json.loads(request.form.get("warned_heads") or "{}")
        except ValueError:
            return {}
        return {str(k): str(v) for k, v in heads.items()} if isinstance(heads, dict) else {}

    def _render_confirm(op: str, target: str, source: str, frm: str, plan=None, inst=None, rid="", band=""):
        """The confirmation page. For start/restart it is rendered ONLY for a consequential choice
        (a resource conflict that stops another stack's owner, dependents a restart takes down, a Connect) —
        a routine Start/Restart runs directly (Start means start). Install/update/clean
        keep their confirmation (source selector, typed clean). `band`: the stray band daemon's Stop only (an
        instance op names its instance, a stack-wide op none; never a band)."""
        if plan is None:
            plan = service.run_action(op, target, apply=False, source=source, band=band, inst=inst)
        # Split the install/build system-dep gate: MANDATORY missing deps hard-block (missing_deps,
        # suppresses the Apply form); OPTIONAL missing deps only warn (optional_deps, form stays).
        # BUILD dependencies gate the SOURCE channel only — a download needs no toolchain
        # (the same channel-before-deps rule the CLI and the auto-install driver follow).
        _gate = (service.install_dep_gate(target, source=source if op == "install" else "")
                 if (op == "build" or (op == "install" and source != service.BINARY_CHANNEL))
                 else None)
        sid = service.stack_of(target)
        cancel_href = (url_for("dashboard") if (frm == "dash" or not sid)
                       else url_for("stacks_overview", open=sid) + "#stackrow-" + sid)
        return render_template(
            "confirm.html", version=__version__,
            op=op, target=target, plan=plan, tx=("tx" in op),
            source=source, band=band, rid=rid,
            shown_band=band or (getattr(inst, "band", "") if service._is_daemon_target(sid or target) else ""),
            plan_hash=(_instances.plan_hash(service, op, target, inst, band, plan) if op in ("start", "restart") else ""),
            blockers=(plan.data.get("blockers") if op in ("start", "restart") else None),
            stop_labels=([lbl for lbl, _ in service.owner_stops(plan.data.get("blockers") or [])]
                         if op in ("start", "restart") else None),
            stop_deps=(plan.data.get("dependents") if op in ("stop", "restart") else None),
            other_bands=(plan.data.get("other_bands") if op in ("stop", "restart") else None),
            commands=(plan.data.get("commands") if op in ("start", "stop") else None),
            missing_deps=(_gate["block"] if _gate else None),
            optional_deps=(_gate["warn"] if _gate else None),
            frm=frm, cancel_href=cancel_href,
            source_choices=(web_client.SELECTORS if target == web_client.COMPONENT and op == "update" else
                            service.allowed_channels(service.stack_of(target) or target)
                            if op in ("install", "update") else None),
            # A refused binary install offers the source channel right on this page.
            offer_source=bool(plan.data.get("offer_source")),
            # No published binary this LHPC can install: the typed refusal.
            pin_refusal=op in ("install", "update") and _pin_refusal(plan))

    def _pin_refusal(plan) -> bool:
        """The confirm page's view of a `none_compatible` refusal, read from its typed data only
        (never its text)."""
        return jobresult.refusal_from(plan) is not None

    @app.post("/action")
    def action():
        if not _csrf_ok():
            abort(400)
        op = request.form.get("op", "")
        target = request.form.get("target", "")
        if op not in service.WEB_ACTIONS:
            abort(400)
        confirmed, rid, inst, band = request.form.get("confirmed") == "yes", "", None, ""   # band: the stray Stop's
        if op in ("start", "stop", "restart", "join"):
            # An instance, `<stack>@<rid>`, through instances.parse_target; a `band` or `rid` field is a second
            # selector (a bad request). A refusal says why and runs nothing; a disabled radio's running instance
            # still stops. One exception, the stray card: a band daemon no radio names is stopped by its band.
            stray = op == "stop" and target == "daemon" and "rid" not in request.form and \
                request.form.get("band") in set(known_bands.ALL) - set(service.radio_bands()) and \
                any(r["band"] == request.form["band"] for r in service.stray_daemons())   # the card's rule
            if (("band" in request.form or "rid" in request.form) and not stray) or target.endswith("@"):
                abort(400)                                              # `kiss@` names no radio
            sid, inst, band, why = (target, None, request.form["band"], "") if stray else \
                _instances.parse_target(service, target, "start" if op == "join" else op)
            # The instance names its band (instances.radio_band, the daemon's too); `band` is kept only for the
            # stray Stop
            band = band if stray else ""
            # The parser hands an instance WITH a why where a stop may still reach it (instances.copy_of: a RUNNING
            # instance whose radio left the list, whose row moved band — "stop it first" — or whose band the stack
            # cannot use; a radio the stack is refused on or that is disabled; a radio that is a node member's);
            # every other refusal comes without one and is refused for a stop too.
            if why and not (inst is not None and op == "stop"):
                flash(f"Cannot {op} {target}: {why}.", "warn")
                return _redirect_for(sid or target)
            target, rid = sid, (inst.rid if inst is not None else "")
            if op == "join":                        # Connect = the intent, then the ordinary start joins the node:
                # a detached start like Start's (`_stack-start --join` saves the intent, drops it on a failed start)
                job, _admission, reason = service.spawn_start_job("start", target, rid=rid, join=True)
                if job is None:                     # an admitted one shows in the task banner
                    flash(reason or "Connect could not start.", "warn")
                return redirect(url_for("dashboard"))
        elif "rid" in request.form:                 # install, update, build, clean are stack-wide: no radio
            abort(400)
        elif "band" in request.form:                # a stack-wide op names no band either (refused by name)
            _refuse(_BAND_REFUSAL, 400)
        # Source version selector (only meaningful for install/update). A MISSING selector defaults
        # to the CLI's `default_channel` — binary wherever it is published (a fresh Pi must not
        # silently start a four-hour compile because nobody touched the selector), "pinned"
        # everywhere else. An INVALID selector is rejected by run_action (never silently
        # rewritten). A binary plan does fetch the index, so an offline box renders a typed refusal
        # that offers the source channel — the honest outcome, not a source build nobody asked for.
        # An UPDATE follows the installed lane instead (`stack_lane`), as the CLI.
        _sid = service.stack_of(target) or target
        if op == "update":
            _dflt = service.stack_lane(target)
        else:
            _dflt = manual_pin.start_lane(service, _sid) if _sid else "pinned"
        source = request.form.get("source") or _dflt
        if op == "update" and source == "manual" and binary_extras.switches(service, target):
            op, target = "install", _sid        # from the binary to a build: the install's switch, a background job
        elif op == "update" and target != _sid and request.form.get("source", "manual") != "manual" and \
                service.on_binary_channel(_sid) and target in manual_pin.in_binary(service, _sid):
            flash(f"Nothing was changed: '{target}' is part of the binary of '{_sid}'. Alone it can only go to Manual, "
                  "another version is chosen for the whole app.", "warn")
            return _redirect_for(target)
        stop_owners = request.form.get("stop_owners") == "yes"
        cascade = request.form.get("cascade") == "yes"
        frm = request.form.get("from", "")     # origin page (e.g. "dash") for redirect
        # Refuse to start an app that isn't installed or built yet — send the operator to THIS
        # stack's Install section (which has the Install/Build buttons, and repeats the reason in a
        # banner) with a warning and the CLI command, rather than spawning a doomed start.
        # `open=` forces the row, `inst=` forces + scrolls to the Install panel (cf. `_dp_back`).
        if op == "start" and service.stack(target) is not None:
            if not service.is_installed(target):
                flash(f"'{target}' is not installed yet — install it on this page "
                      f"(or run: lhpc install {target}).", "warn")
                return _install_back(target)
            # The start readiness names each refusal with its own remedy (a build, the binary
            # reinstall, an unsafe install to resolve); changed build inputs alone start.
            blocked, _rebuild = service.start_readiness(target, inst)     # the radio it starts on
            # an optional part that may not start is skipped
            blocked = [b for b in blocked if not service.stack(target).skippable(b[0])]
            if blocked:
                flash(f"'{target}' cannot start yet — "
                      + "; ".join(f"{cid}: {why}" for cid, why in blocked) + ".", "warn")
                return _install_back(target)
        if op in ("start", "restart") and not confirmed:
            # START MEANS START: plan the SAVED configuration (identity included — the plan and
            # the apply take every decision alike). A refusal flashes where the operator came
            # from; an identity refusal lands on the Settings row to fix; only a CONSEQUENTIAL
            # choice — another stack's owner to stop, dependents a restart takes down, joining a running node
            # (Connect) — asks for confirmation. Everything else runs now.
            plan = service.run_action(op, target, apply=False, band=band, inst=inst)   # band: always "" here
            if not plan.ok and plan.data.get("connect"):          # another radio of the running node: Connect?
                from dataclasses import replace as _replace
                return _render_confirm("join", target, source, frm, inst=inst, rid=rid, plan=_replace(
                    plan, ok=True, details=["  this radio is attached to the running node; nothing restarts"]))
            if not plan.ok:
                if plan.data.get("enforce_fields"):
                    return _settings_back(target, plan, rid)
                flash(f"{plan.summary} {' '.join(plan.details[:6])}", "warn")
                return _redirect_for(target, rid)
            if plan.data.get("blockers") or plan.data.get("dependents"):
                return _render_confirm(op, target, source, frm, plan=plan, inst=inst, rid=rid)
        elif not confirmed:
            # Stage 1: show the dry-run plan, options and a confirmation form.
            return _render_confirm(op, target, source, frm, inst=inst, rid=rid, band=band)
        # Stage 2: apply.
        # DESTRUCTIVE clean: additionally requires the operator to TYPE the stack id —
        # a mismatch re-renders the confirm with ZERO mutation.
        purge = False
        if op == "clean":
            typed = (request.form.get("confirm_text") or "").strip()
            if typed != target:
                flash(f"Clean not applied: type the stack id '{target}' exactly to confirm "
                      "the destructive purge.", "warn")
                return _render_confirm(op, target, source, frm)
            purge = True
        # install/build/test run as detached jobs streaming to a log -> show it live.
        if op in ("install", "build", "test"):
            # Gate install/build on MANDATORY system dependencies: never proceed while a required
            # dev package / header / device node of a non-optional component is missing. Optional
            # deps only warn (surfaced on the confirm page), so they never block here.
            missing = (service.install_dep_gate(target, source=source if op == "install" else "")["block"]
                       if (op == "build" or (op == "install" and source != service.BINARY_CHANNEL))
                       else [])                     # a binary download needs no build toolchain
            if missing:
                flash("System dependencies missing — install them first: "
                      + "; ".join(d["install"] for d in missing if d["install"]), "warn")
                return _redirect_for(target, rid)
            on_pins = op == "install" and (source == "manual" or version_pin.app_parts(service, target))     # to the pins or back
            pins = request.form.get("pins", "") if on_pins else None
            if on_pins and pins != (service.run_action(
                    op, target, source=source).data or {}).get("pins", ""):
                flash("Nothing was changed yet: this is the plan as it is now.", "warn")
                return _render_confirm(op, target, source, frm)
            job, admission, reason = service.spawn_web_job(op, target, source=source, **({"pins": pins} if pins is not None else {}))
            if admission == "blocked":
                flash(reason or f"{op} could not start.", "warn")
                return _redirect_for(target, rid)
            if admission == "pending":
                flash(f"{op} starting — not confirmed running yet; watch the live output below.", "warn")
            elif reason:                                # admitted, with a note (e.g. build-dep-first)
                flash(reason, "warn")
            else:                                       # admitted
                flash(f"{op} started — watch the live output below (it shows when it ends).", "ok")
            return redirect(url_for("logs_view", target=target, job=job))
        if op in ("start", "restart"):
            # DETACHED: the start/restart runs as a tracked job (the hidden `_stack-start` verb); the
            # page returns at once and the task banner follows it — a stack row shows "starting"
            # while the job runs and the page reloads once when it ends. Blocked = typed refusal; a
            # started job flashes nothing: the banner says it all, also that it is not confirmed yet.
            job, _admission, reason = service.spawn_start_job(op, target, stop_owners=stop_owners,
                                                             cascade=cascade, rid=rid,
                                                             plan_hash=request.form.get("plan_hash", "") if confirmed else None)
            if job is None:                             # blocked, or admission_blocked (typed)
                flash(reason or f"{op} could not start.", "warn")
            return _redirect_for(target, rid)
        with _netbudget.patient():                  # the confirmed operation keeps its retries (only reads fail fast)
            result = service.run_action(op, target, apply=True, source=source,
                                        cascade=cascade, band=band, purge=purge, inst=inst,
                                        **({"expect_heads": _warned_heads(), "expect_pins": request.form.get("pins", "")}
                                           if op == "update" else {}))
        if op == "update" and result.data.get("pins_changed"):
            flash(result.summary, "warn")
            return _render_confirm(op, target, source, frm)
        if op == "update" and not result.ok and _pin_refusal(result):
            # The inline Update's pin refusal is shown on the confirm page itself, with the same
            # ways out (self-update first) as the dry run's — not flattened into a flash.
            return _render_confirm(op, target, source, frm, plan=result)
        if op == "update" and (result.ok or result.data.get("parts_failed")) and result.data.get("needs_build"):
            # The updated sources need their build before the stack can start: the CLI's update
            # runs it inline, the console as its detached build job (the live output below). A
            # build that cannot start ends the update as the CLI's does when its build fails:
            # the failed outcome `needs-rebuild`, never a warning on a success.
            sid, *rest = result.data["needs_build"]
            job, admission, reason = service.spawn_web_job("build", sid)
            if admission == "blocked":
                res = update_plan.needs_rebuild(
                    target, [sid, *rest], f"could not start its build ({reason or 'refused'})")
                flash(f"{res.summary} {' '.join(res.details[:6])}".strip(), "err")
                return _redirect_for(target, rid)
            # The other parts of the same stack get their jobs too, as in a build of the stack; another stack waits.
            started = sid
            while rest and service.stack_of(rest[0]) == service.stack_of(sid) and service.spawn_web_job("build", rest[0])[1] != "blocked":
                started += f"', '{rest.pop(0)}"
            why = "".join(f"{ln.strip()} " for ln in result.details if not result.ok and ln.startswith("  [failed] "))
            flash(f"{result.summary} {why}Building '{started}' — watch the live output below.", "ok" if result.ok else "warn")
            if rest:
                flash(update_plan.needs_rebuild(
                    target, rest, "is not built yet (one build job runs at a time)").summary, "warn")
            return redirect(url_for("logs_view", target=sid, job=job))
        # On a stop, MANUAL_REQUIRED means "a foreign process is still running, kill it yourself"
        # — a WARNING (`stop` already returns ok=False). Start notes travel in the start job's
        # marker detail (banner hint) since the start became detached.
        flash(f"{result.summary.replace('`', '') if op == 'stop' else result.summary} {' '.join(result.details[:6])}",
              "ok" if result.ok else "warn")       # a stop's command hint (`lhpc kill ...`) reads as plain text
        if op == "stop" and not result.ok and service.stack(target) is not None:
            # A failed stop reaches _render_kill with the instance's radio when available.
            return _render_kill(target, "", failed=result, rid=rid)
        return _redirect_for(target, rid)

    def _render_kill(sid: str, component: str, failed=None, rid: str = ""):
        # The kill confirm: one click, with the processes the kill would signal named first; an instance's kill keeps
        # its radio through the preview and the POST.
        plan = _kill.kill(service, f"{sid}@{rid}" if rid else sid, component)
        actionable = plan.ok and bool((plan.data or {}).get("pids"))       # a process the kill would signal
        if failed is not None and not actionable and not (plan.data or {}).get("unresolved"):
            flash(plan.summary, "warn")       # nothing a kill could signal: the stop's flash and why (a member: its way)
            return _redirect_for(sid, rid)
        return render_template("kill_confirm.html", version=__version__, sid=sid, rid=rid,
                               component=component, plan=plan, failed=failed, actionable=actionable)

    @app.get("/kill/<sid>")
    def kill_page(sid: str):
        if service.stack(sid) is None:
            abort(404)
        return _render_kill(sid, request.args.get("component", ""), rid=request.args.get("radio", ""))

    @app.post("/kill/<sid>")
    def kill_action(sid: str):
        if not _csrf_ok():
            abort(400)
        if service.stack(sid) is None:
            abort(404)
        rid = request.form.get("radio", "")
        res = _kill.kill(service, f"{sid}@{rid}" if rid else sid, request.form.get("component", ""), apply=True)
        flash(f"{res.summary} {' '.join(res.details[:6])}", "ok" if res.ok else "warn")
        return _redirect_for(sid, rid)

    def _safe_job(value):
        # a name with no `/` and no `..`, or exactly a per-radio RF log `<rid>/rf-<writer>.log`
        # (rflog.RADIO_JOB); nothing else
        if not isinstance(value, str) or not value:
            return None
        if _rflog.RADIO_JOB.fullmatch(value):
            return value
        return value if "/" not in value and ".." not in value else None

    def _log_radio() -> str:
        """The radio a log view or an RF log form is addressed to (`radio`), "" without one; an empty
        value is a 400 and a rid that is no radio of the hardware list a 404, both by name; a `band` is a 400 by name.
        A mutating route reads it BEFORE it changes anything."""
        if "band" in request.values:
            _refuse(_BAND_REFUSAL, 400)
        rid = request.values.get("radio")
        if rid is None:
            return ""
        if not any(r.id == rid for r in _radios_mod.load(service.paths).radios):
            _refuse(f"radio={rid!r} is not in the hardware list", 404 if rid else 400)
        return rid

    @app.get("/logs/<target>")
    def logs_view(target: str):
        if service.stack_of(target) is None:
            abort(404)
        job, rid = _safe_job(request.args.get("job")), _log_radio()
        path, lines = service.log_tail(target, 300, job=job, rid=rid)
        rf = service.rflog_job(target, job)
        # An RF log (registry-authorized, never by name): the writer's run state is the badge,
        # the header carries the radio row and the stack row, the bottom the switches and Clear.
        switcher = service.rflog_switcher(job, rid) if rf else None
        owner, mid, fallback = _logs_view_level(target, job, rf)
        return render_template("logs.html", version=__version__, target=target, job=job,
                               log_crumbs=_log_crumbs(owner, mid, fallback),
                               show_url=_show_url(owner, mid),          # a job / build log has no level: none
                               radio=switcher["radio"] if rf else rid,
                               stack_id=service.stack_of(target), path=path, lines=lines,
                               running=_log_running(target, job, rid, rf),
                               rflog=rf, switcher=switcher,
                               switch=service.rflog_switch(rf["surface"]) if rf else None,
                               logging=service.rflog_logging_state() if rf else "")

    def _logs_view_level(target, job, rf):
        """/logs/<target>'s tree place (owner, level id, fallback crumb) for its crumbs: an RF log's entry, a program's
        (a stack's own name: its main program's), else a run's job log below the stack's Install, a program
        the tree does not list below its Dependencies row (each with a synthetic last crumb)."""
        if rf:
            return rf["owner"], f"rflog-{rf['owner']}", ()
        owner = service.stack_of(target)
        st = service.stack(owner)
        if job:
            return owner, "", (f"stack-install-{owner}--actions", "Job log")
        comp = st.main_component.id if st is not None and target == st.id and st.main_component else target
        return owner, f"log-{comp}", (f"comp-{comp}", "Log")

    def _log_running(target, job, rid, rf) -> bool:
        """The log page's badge: an RF log's writer; a radio's process log, that instance's verified launch record
        (never another radio's instance); else the job's or the component's run state."""
        if rf:
            return service.rflog_running(job)
        if rid and not job:
            return rid in _instances.recorded(service, service.stack_of(target))
        return service.log_running(target, job)

    def _rflog_back(job, rid):
        # Back to the RF log page a bottom form came from — same job, same radio (a registered
        # job, else the dashboard). `rid`: _log_radio(), read before the form's change.
        job = _safe_job(job)
        rf = _rflog.by_job(job or "")
        return redirect(url_for("logs_view", target=rf[0].writer, job=job, radio=rid or None) if rf
                        else url_for("dashboard"))

    @app.post("/rflog/all")
    def rflog_all():
        # Every stack's switch at once, through the same per-owner path as one switch.
        if not _csrf_ok():
            abort(400)
        rid = _log_radio()
        result = service.set_rflog_all(request.form.get("value", ""))
        flash(result.summary, "ok" if result.ok else "warn")
        return _rflog_back(request.form.get("job"), rid)

    @app.post("/rflog/clear-all")
    def rflog_clear_all():
        if not _csrf_ok():
            abort(400)
        rid = _log_radio()
        result = service.rflog_clear_all()
        flash(result.summary, "ok" if result.ok else "warn")
        return _rflog_back(request.form.get("job"), rid)

    @app.get("/api/rflog/<target>")
    def rflog_records_api(target: str):
        # The viewer's records: registry-authorized like everything RF.
        if service.stack_of(target) is None:
            abort(404)
        job = _safe_job(request.args.get("job"))
        rf = service.rflog_job(target, job)
        if rf is None:
            abort(404)
        path, records = service.rflog_records(target, job)
        return jsonify(target=target, job=job, path=path, records=records,
                       running=service.rflog_running(job))

    @app.get("/api/rflog/<target>/decoded")
    def rflog_decoded_api(target: str):
        # Decrypted in memory with the keys on this box; the response is never cached anywhere.
        if service.stack_of(target) is None:
            abort(404)
        job = _safe_job(request.args.get("job"))
        rf = service.rflog_job(target, job)
        if rf is None or not rf.get("decoder"):
            abort(404)
        path, records = service.rflog_records(target, job)
        res = service.rflog_decode(target, job, records)
        resp = jsonify(target=target, job=job, path=path, records=res["records"],
                       error=res["error"], running=service.rflog_running(job))
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.post("/logs/<target>/clear")
    def logs_clear(target: str):
        if service.stack_of(target) is None:
            abort(404)
        if not _csrf_ok():
            abort(400)
        job, rid = _safe_job(request.form.get("job")), _log_radio()
        if service.rflog_job(target, job) is None:
            abort(404)                      # not a registered RF log of this writer
        result = service.rflog_clear(target, job)
        flash(result.summary, "ok" if result.ok else "warn")
        return redirect(url_for("logs_view", target=target, job=job, radio=rid or None))

    @app.get("/api/logs/<target>")
    def logs_api(target: str):
        if service.stack_of(target) is None:
            abort(404)
        job, rid = _safe_job(request.args.get("job")), _log_radio()
        path, lines = service.log_tail(target, 300, job=job, rid=rid)
        return jsonify(target=target, path=path, lines=lines,
                       running=_log_running(target, job, rid, service.rflog_job(target, job)))

    @app.post("/stacks/<stack_id>/config")
    def stack_config_save(stack_id: str):
        if service.stack(stack_id) is None:
            abort(404)
        if not _csrf_ok():
            abort(400)
        inst = _settings_form_inst(stack_id)
        band = inst.band if inst else ""
        view = service.config_view(stack_id, band, rid=commands.own_rid(inst))       # the radio's, else the stack's
        # Fold each submitted Config-page field (`c_`/`f_`, component-qualified when the name
        # collides) into the canonical API key (`name` or `component.name`; file keys carry the
        # `file_` prefix) BEFORE save — so duplicate names never flatten and unqualified duplicates
        # are rejected by the canonical bundle path.
        values = {}
        for f in service.config_param_fields(stack_id, inst):
            if f["flag"]:
                v = "1" if request.form.get(f["field"]) else ""
            else:
                v = request.form.get(f["field"], f["default"])
            values[f"file_{f['key']}" if f["kind"] == "file" else f["key"]] = v
        # Auto-start toggles for the stack's optional components.
        for opt in view["optional"]:                         # the radio's own ticks, else the stack's
            if not opt.get("startable", True):
                continue                       # listed as run-on-demand: no auto-start key
            values[f"autostart_{opt['id']}"] = (
                "on" if request.form.get("c_autostart_" + opt["id"]) else "")
        # PLAIN CONFIG EDITING may leave a stack without an identity — the operator is allowed to
        # clear a field, and a stopped stack may hold incomplete configuration. The protection is
        # at the LAUNCH boundary, which refuses to start without a resolvable identity; the row
        # here carries the problem note, and the next Start sends the operator back to this row.
        result = service.save_config_bundle(
            stack_id, values=values, inst=inst,                # the instance names its band
            confirm_ssh_port=request.form.get("confirm_ssh_port") in ("on", "yes", "1"))
        # Addressed to its own button row (under Save configuration), never the Settings level the node's other
        # rows share
        text = result.summary + (" " + "; ".join(result.details) if result.details else "")
        if (result.data or {}).get("reason") == "no-radio":
            text = Markup('%s. <a href="%s">Add Hardware</a>') % (text, url_for("hardware_add_page"))
        flash(text, ("ok" if result.ok else "warn") + f" @stack-cfgacts-{stack_id}")
        # A missing repeater name marks both node-name fields; the template requires a
        # page-wide warning or error to show the marks.
        named = (not result.ok and stack_id == _meshcore_mode.STACK_ID
                 and (result.data or {}).get("reason") == _meshcore_mode.REASON_REPEATER_NAME_REQUIRED)
        return redirect(url_for("stacks_overview", radio=inst.rid if inst else None, cfg=stack_id,
                                **({"bad": _meshcore_name_fields()} if named else {}))
                        + "#stack-settings-" + stack_id)

    @app.post("/stacks/<stack_id>/remotes")
    def stack_remotes_save(stack_id: str):
        """Install › Repositories saves the source remotes and pins ONLY (the config save would clear absent flag
        fields and auto-start ticks). A COMPLETE map (blank: the default, no pin), one transaction."""
        if service.stack(stack_id) is None:
            abort(404)
        if not _csrf_ok():
            abort(400)
        remotes, pins = {}, {}
        for src in service.config_view(stack_id, "")["sources"]:
            # Only what was changed, or to be one again: an address counts for the whole repository, and another app may have its own from earlier.
            if (remote := request.form.get("remote_" + src["id"], src["remote"]).strip()) != src["remote"] or src["others"]:
                remotes[src["id"]] = "" if remote == src["default"] else remote
            if (pin := request.form.get("pin_" + src["id"], src["pin"]).strip()) != src["pin"]:
                pins[src["id"]] = pin
        result = service.save_config_bundle(stack_id, remotes=remotes, pins=pins)
        flash(result.summary + (" " + "; ".join(result.details) if result.details else ""),
              "ok" if result.ok else "warn")
        rep = f"stack-install-{stack_id}--repositories"
        return redirect(url_for("stacks_overview", open=stack_id) + "#" + rep)

    def _settings_copy(stack_id, rid, refuse=False):
        """The instance `<stack>@<rid>` a Settings page or form names (instances.copy_of: its band is its radio's), None
        without a rid; a form naming a radio without an instance, or a disabled one, is a 404, a page shows its default."""
        copy, why = _instances.copy_of(service, stack_id, rid) if rid else (None, "")
        if why and refuse:
            _refuse(why, 404)
        return None if why else copy

    _BAND_REFUSAL = "band is a radio's attribute: use radio=<rid>"

    def _settings_form_inst(stack_id):
        """The instance a Settings Save or Reset writes: its `radio`, required when the stack has one (None with no enabled
        radio of its bands, where the save refuses, and for the daemon); a `band` (form or query) is a 400 by name, never a
        radio's."""
        if "band" in request.values:
            _refuse(_BAND_REFUSAL, 400)
        rid = request.form.get("radio", "")
        if not rid and _instances.settings_choice(service, stack_id, "")["radio"]:
            _refuse(f"{stack_id}'s settings are per radio: name the radio (radio=rN)", 400)
        return _settings_copy(stack_id, rid, refuse=True)

    def _daemon_param_form(stack_id):  # (rid, {PARAM: value}) from the submitted panel
        """`radio` names the radio, required for every panel (each is one radio's, a client stack's too); unknown or
        disabled: a 404 by name. A `rid` or a `band` (form or query) is a 400 by name."""
        rid = request.form.get("radio", "")
        if "rid" in request.values:
            abort(make_response(jsonify(error="rid is no field here: name the radio (radio=<rid>)"), 400))
        if "band" in request.values:
            abort(make_response(jsonify(error=_BAND_REFUSAL), 400))
        if not rid:
            abort(make_response(jsonify(error="the daemon's radio parameters are per radio: name it (radio=<rid>)"), 400))
        _api_radio(rid)                                  # a rid that is no enabled radio: a 404 by name
        return rid, _shown_params("dp_")

    def _shown_params(prefix: str = "shown_") -> dict:
        """{PARAM: value} of the form's `<prefix><PARAM>` fields: what the panel showed when it was made, or (`dp_`) what is
        typed in it. A field the form does not carry is left out; an empty one clears."""
        from lhpc.core import daemon_params as _dp
        return {n: v for n in _dp.ALL_PARAMS if (v := request.form.get(prefix + n)) is not None}

    def _daemon_page_form(stack_id: str) -> dict | None:
        """What the daemon's page showed when its form was made (core/daemon_page.py); None for a client stack's card."""
        if not service._is_daemon_target(stack_id) and "shown_stack" not in request.form:
            return None
        return {"stack": request.form.get("shown_stack"), "values": _shown_params(), "applied": _shown_params("applied_")}

    def _daemon_page_back(rid: str, shown: dict, result, sent: dict | None = None, reset: str = ""):
        """Back to the daemon's page. It gets the values applied on it so far (with `sent`, an Apply's) to mark, none once a
        Save or a Reset is done or the page is out of date; after a Reset it opens with the defaults of `reset`, the
        daemon or the stack."""
        over = result.data.get("reason") == _daemon_page.STALE or (sent is None and result.ok)
        session["_dp_left"] = _daemon_page.hand_on(shown, rid, {} if over else {**shown["applied"], **(sent or {})},
                                                   reset=reset if result.ok else "")
        return _dp_back(service.DAEMON_STACK_ID, rid)

    def _daemon_page_left(stack_id: str) -> str:
        """What the last action of the daemon's page left for the page it returns to. Read once, by the next GET that builds
        the daemon's card: the address opened again (a reload, the browser's Back) finds nothing."""
        shows = request.method == "GET" and service._is_daemon_target(stack_id)     # a POST only looks up where it returns to
        return session.pop("_dp_left", "") if shows else ""

    def _flash_lines(result, category: str, prefix: str = ""):
        """One result of several lines: its summary, then a line per detail that says more (the banner's list)."""
        for line in (prefix + result.summary, *(d for d in result.details if d != result.summary)):
            flash(line, category)

    def _dp_back(stack_id: str, rid: str):
        # TARGET-SPECIFIC: reopen ONLY this stack's row + its daemon-params panel (never every
        # daemon panel on the page). `dp=<stack_id>` opens just the matching per-stack panel; the
        # `open=<stack_id>` forces the row and the anchor scrolls to it.
        return redirect(url_for("stacks_overview", radio=rid, open=stack_id, dp=stack_id)   # always its radio
                        + "#stack-daemon-params-" + stack_id)

    @app.get("/api/gps")
    def gps_monitor_api():
        # The GPS Monitor pane polls this only while open. READ-ONLY and it logs nothing: the
        # response carries coordinates by design (docs/gps.md, "Monitor"); no log line may.
        return jsonify(service.gps_monitor())

    @app.get("/api/gps/state")
    def gps_state_api():
        # The GNSS pin of the System box while its section is closed, once a minute; never opens a serial device.
        return jsonify(_system_box.gnss(service))

    @app.get("/api/gps/nmea")
    def gps_nmea_api():
        # gpsd sources only; for a direct receiver the sample's own tail rides in /api/gps and this
        # answers [] — it never opens a serial device (one reader, one sample).
        return jsonify(lines=service.gps_nmea())

    # ---- doctor on the web: the same checks as `lhpc doctor`, one run per request -------------------------------
    def _doctor_view() -> dict:
        """One doctor run as plain data: {ok, summary, ran_at, findings, install_cmds}. Read-only: doctor writes
        nothing, so both routes are GET."""
        r = service.doctor()
        return {"ok": r.ok, "summary": r.summary, "ran_at": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()),
                **r.data}

    @app.get("/api/doctor")
    def doctor_api():
        return jsonify(_doctor_view())

    def _doctor_link(link_id: str) -> tuple:
        """(url, name) of a doctor link fix; url "" when that level does not exist on this console."""
        mid, name = _DOCTOR_LINKS[link_id]
        return (_level_url_if("controller", mid) if mid else url_for("hardware_view") + "#usb-setup"), name

    @app.get("/doctor/result")
    def doctor_result():
        # The Doctor level fetches this fragment; the Apps page never runs doctor itself.
        view = _doctor_view()
        return render_template("_doctor_result.html", dv=view, doctor_link=_doctor_link,
                               **_doctor_report(view["findings"]))

    @app.post("/doctor/repair-integration")
    def doctor_repair_integration():
        """Doctor's boot-restore fix: the same repair as `lhpc self-update --repair-integration` (its success clears
        units-stale) without restarting this console, which still has to answer; a console that cannot reach the user
        bus (the canonical web unit) is refused before any write with the shell command. A foreground `lhpc web` with
        bus access may run it (the same as the shell repair). The result (summary + every detail line) goes to the
        Doctor page's fix block."""
        if not _csrf_ok():
            abort(400)
        if request.form.get("confirmed") != "yes":
            flash("Confirm the unit rewrite first; nothing was changed.", "err @doctor-fix")
        else:
            r = service.self_update_repair_integration(restart=False, bus_check=True)
            for line in (r.summary, *r.details):
                flash(line, ("ok" if r.ok else "err") + " @doctor-fix")
        return redirect(url_for("menu_page", owner="controller", mid="controller-doctor", fix="repair-integration"))

    @app.post("/gps")
    def gps_set():
        """Set the GLOBAL position source. Same single entry point the CLI uses, so the two
        surfaces cannot drift: everything (validation, the running-consumer refusal, the
        gpsd-ownership warning) lives in `set_gps`, not here."""
        if not _csrf_ok():
            abort(400)
        fields = {}
        for form_key, api_key in (("gps_source", "source"), ("gps_host", "host"),
                                  ("gps_port", "port"), ("gps_device", "device"),
                                  ("gps_baud", "nmea_baud"), ("gps_lat", "fixed_lat"),
                                  ("gps_lon", "fixed_lon"), ("gps_alt", "fixed_alt")):
            raw = request.form.get(form_key)
            if raw is None:
                continue
            raw = raw.strip()
            if api_key in ("port", "nmea_baud"):
                if not raw:
                    continue
                try:
                    fields[api_key] = int(raw)
                except ValueError:
                    flash(f"{form_key.replace('gps_', '')} must be a number", "warn")
                    return redirect(url_for("stacks_overview") + "#gps-settings")
            elif api_key.startswith("fixed_") and not raw:
                # Blank means UNCHANGED, not cleared: the form never renders the current
                # coordinates back, so an empty box carries no intent to erase them. Switching
                # the source away from `fixed` is what clears a stored position.
                continue
            else:
                fields[api_key] = raw
        result = service.set_gps(**fields)
        flash(result.summary, "ok" if result.ok else "warn")
        return redirect(url_for("stacks_overview") + "#gps-settings")

    def _hw_list_ctx(view: dict) -> dict:
        """What `_hw_list.html` reads: the list `view`, the models, and each row's +20 dBm state (its radio's
        own). /hardware and the daemon row's Hardware submenu share it."""
        from lhpc.core import radio_models
        return {"view": view, "models": radio_models.load(),
                "hp": {r["rid"]: service.high_power_state(r["band"], rid=r["rid"]) for r in view["rows"]}}

    @app.get("/hardware")
    def hardware_view():
        """The Hardware section — each radio of the hardware list, its daemon on its own socket, the ids of removed
        radios that left data, the USB sticks a USB radio can be bound to, and the USB setup's copybox. No command and
        no network; with a USB row while the USB host setup is not set, it writes the setup file the copybox line
        checks (state/usb-setup/usb-setup.sh, atomic) only when it is missing or differs."""
        from lhpc.core import radio_start
        old_ids, old_why = radio_start.old_data(service)
        return render_template("hardware.html", **_hw_list_ctx(radio_start.hardware_view(service)),
                               old_ids=old_ids, old_why=old_why,
                               show_url=_stacks_place("daemon", "stack-hardware-daemon"))   # always a level

    @app.get("/hardware/radio/<rid>")
    def hardware_radio(rid: str):
        """One radio's detail: its facts and problems, Re-bind (a USB radio), Detect and Remove."""
        from lhpc.core import radio_models, radio_start
        r = radio_start.radio_detail(service, rid)
        if r is None:
            abort(404)
        from lhpc.core import rflog
        dstat = next((ss.components.get(service.DAEMON_ID) for ss in service.build_snapshot().stacks
                      if service.DAEMON_ID in ss.components), None)     # no RF-log link without an installed daemon
        rf = ([x for x in radio_start.daemon_rf_links(service, rflog.entry("daemon"), r["band"])
               if x.get("error") or x["job"].startswith(r["rid"] + "/")] if service._daemon_installed(dstat) else [])
        return render_template("hardware_radio.html", r=r, models=radio_models.load(), rflogs=rf,
                               hp=service.high_power_state(r["band"], rid=r["rid"]), detect=session.pop("hw_detect", None))

    @app.get("/hardware/add")
    def hardware_add_page():
        """Add Hardware: the sticks `hardware_view` lists as addable while the list is valid or may take its first
        stick (`usb_first_list_ok`), each with its models; the HAT boards; the board setup."""
        from lhpc.core import radio_models, radio_start
        models, sticks, view = radio_models.load(), {}, radio_start.hardware_view(service)
        # the first stick is added here (it writes the list); an unreadable list or an old [radio] offers nothing
        valid = view["kind"] == "valid" or radio_start.usb_first_list_ok(service.paths)
        for mid, c in view["addable"] if valid else ():
            sticks.setdefault(c.port, {"port": c.port, "label": c.label, "models": []})["models"].append(models[mid])
        boards = []                     # (model:variant, label): a variant is named only where the band does not pick it
        for m in (m for m in models.values() if m.transport == "spi"):
            keyed = [v for v in m.variants if not v.band] if len(m.variants) > 1 else []
            boards += [(f"{m.id}:{v.key}", f"{m.label} ({v.key})") for v in keyed] or [(f"{m.id}:", m.label)]
        return render_template("hardware_add.html", sticks=list(sticks.values()), boards=boards, bands=known_bands.ALL, valid=valid,
                               list_state=view, detect=session.pop("hw_detect", None),
                               setups=service.hw_setups(), setup=service.hardware_setup())     # the board setup

    @app.post("/hardware/add-hat")
    def hardware_add_hat():
        """Add one HAT (SPI) radio to the list (radio_start.add_hat: its own checks and lock)."""
        if not _csrf_ok():
            abort(400)
        from lhpc.core import radio_start
        model, _, variant = request.form.get("board", "").partition(":")
        ok, msg = radio_start.add_hat(service, model, request.form.get("band", ""), variant)
        flash(msg, "ok" if ok else "warn")
        return redirect(url_for("hardware_view") if ok else url_for("hardware_add_page"))

    @app.post("/hardware/enabled")
    def hardware_enabled():
        """The list row's one button, Disable or Enable (radio_start.set_enabled: its own checks)."""
        if not _csrf_ok():
            abort(400)
        from lhpc.core import proxy_rerender, radio_start
        ok, msg = radio_start.set_enabled(service, request.form.get("rid", ""), request.form.get("enabled") == "on")
        if ok and (note := proxy_rerender.follow(service)):
            msg = f"{msg}. {note}"
        flash(msg, "ok" if ok else "warn")
        return redirect(_hardware_back(request.form.get("back", "")) or url_for("hardware_view"))

    def _hardware_back(back: str) -> str:
        """The page a Hardware form returns to (its `back`), rebuilt, or "" (the caller's default):
        `_internal_url`'s parse, then one of /hardware, /hardware/add, /hardware/radio/<rid> of a listed radio
        (no query, no fragment), or the daemon row's Stacks page `/stacks?open=daemon[&radio=<listed rid>]
        #stack-hardware-daemon`."""
        from lhpc.core import radios
        parts = _internal_url(back)
        if parts is None:
            return ""
        listed = {r.id for r in radios.load(service.paths).radios}
        if not parts.query and not parts.fragment:
            pages = {url_for("hardware_view"), url_for("hardware_add_page")}
            pages |= {url_for("hardware_radio", rid=rid) for rid in listed}
            return parts.path if parts.path in pages else ""
        query = parse_qs(parts.query, keep_blank_values=True)
        radio = query.pop("radio", [""])
        if (parts.path != url_for("stacks_overview") or query != {"open": ["daemon"]} or len(radio) != 1
                or (radio[0] and radio[0] not in listed) or parts.fragment != "stack-hardware-daemon"):
            return ""
        return url_for("stacks_overview", open="daemon", radio=radio[0] or None) + "#stack-hardware-daemon"

    @app.post("/hardware/detect")
    def hardware_detect():
        """Detect a chip without its daemon (radio_detect.run, whose refusals are the only guard); the
        result line shows once, next to the button it was pressed on (kept for one render, with the probed choice)."""
        if not _csrf_ok():
            abort(400)
        from lhpc.core.radio_detect import run
        f, kind = request.form, request.form.get("kind", "")
        if kind == "radio":
            key, res = f.get("rid", ""), run.detect_radio(service, f.get("rid", ""))
        elif kind == "stick":
            key, res = "port-" + f.get("port", ""), run.detect_stick(service, f.get("model", ""), f.get("port", ""))
        elif kind == "board":
            model, _, variant = f.get("board", "").partition(":")
            key, res = "board", run.detect_board(service, model, variant, f.get("band", ""))
        else:
            abort(400)
        session["hw_detect"] = {"key": key, "outcome": res.outcome, "line": res.line,      # the probed choice
                                "picked": {k: f.get(k, "") for k in ("model", "board", "band")}}  # stays shown
        back = _hardware_back(f.get("back", ""))         # back to the page Detect was pressed on
        return redirect((back.partition("#")[0] or url_for("hardware_view")) + "#detect-" + key)

    @app.post("/hardware/bind")
    def hardware_bind():
        """Bind a USB radio to the stick the operator chose; the hardware list's own save checks."""
        if not _csrf_ok():
            abort(400)
        from lhpc.core import radio_start
        rid = request.form.get("rid", "")
        ok, msg, box = radio_start.bind_usb(service, rid, request.form.get("port", ""))
        flash(msg + (" — run the USB setup on the Hardware page to give this account access" if box else ""),
              "ok" if ok else "warn")
        from lhpc.core import radios
        # Only redirect to a listed radio's detail page.
        known = rid in {r.id for r in radios.load(service.paths).radios}
        return redirect(url_for("hardware_view") + "#usb-setup" if box
                        else url_for("hardware_radio", rid=rid) if known else url_for("hardware_view"))

    @app.post("/hardware/add")
    def hardware_add():
        """Add a listed USB stick as a new radio of the hardware list (its own save checks)."""
        if not _csrf_ok():
            abort(400)
        from lhpc.core import radio_start
        ok, msg, box = radio_start.add_usb(service, request.form.get("model", ""), request.form.get("port", ""))
        flash(msg + (" — run the USB setup below to give this account access" if box else ""), "ok" if ok else "warn")
        if not ok:
            return redirect(url_for("hardware_add_page"))
        return redirect(url_for("hardware_view") + ("#usb-setup" if box else ""))

    @app.get("/hardware/remove/<rid>")
    def hardware_remove_confirm(rid: str):
        """The confirm step of Remove radio: its state, binding and kept folders; the refusal instead while it runs or
        when there is no such radio to remove."""
        from lhpc.core import radio_start
        return render_template("hardware_remove.html", plan=radio_start.remove_plan(service, rid),
                               stop_first=radio_start.stop_first)

    @app.post("/hardware/remove")
    def hardware_remove():
        """Remove one radio and all its data; only with its confirm phrase, else nothing changes."""
        if not _csrf_ok():
            abort(400)
        from lhpc.core import radio_start
        rid = request.form.get("rid", "")
        res = radio_start.remove_radio(service, rid, request.form.get("confirm_phrase", ""), request.form.get("revision", ""),
                                       serve=True)
        flash(res.summary, "ok" if res.ok else "warn")
        if res.data.get("reason") == "stale":
            return redirect(url_for("hardware_remove_confirm", rid=rid))
        return redirect(url_for("hardware_view"))

    @app.post("/hardware")
    def hardware_set():
        if not _csrf_ok():
            abort(400)
        result = service.set_hardware_setup(request.form.get("hardware", ""))
        flash(result.summary, "ok" if result.ok else "warn")
        return redirect(url_for("hardware_add_page") + "#hw-setup")          # the form is Add Hardware's

    @app.post("/hardware/high-power")
    def hardware_high_power():
        """A radio's +20 dBm permission (daemon 1.2.0 `--high-power`) in its row of the hardware list; saves,
        restarts nothing."""
        if not _csrf_ok():
            abort(400)
        rid = request.form.get("rid", "")
        result = service.set_high_power(rid, request.form.get("value", ""))
        flash(result.summary, "ok" if result.ok else "warn")
        return redirect(url_for("stacks_overview", open="daemon", cfg="daemon", radio=_radio_of(rid)[0] or None)
                        + "#stack-settings-daemon")

    @app.post("/stacks/<stack_id>/rflog")
    def stack_rflog_save(stack_id: str):
        # ONE key on the config OWNER through the merging bundle path (never the whole Settings
        # form, whose parser fills every missing field with its default). Band-less by design.
        if service.stack(stack_id) is None:
            abort(404)
        if not _csrf_ok():
            abort(400)
        rid = _log_radio() if request.form.get("from") == "logs" else ""      # read before the save
        result = service.set_rflog(stack_id, request.form.get("value", ""))
        flash(result.summary, "ok" if result.ok else "warn")
        if request.form.get("from") == "logs":       # the log page's bottom form
            return _rflog_back(request.form.get("job"), rid)
        return redirect(url_for("stacks_overview", open=stack_id) + "#stack-settings-" + stack_id)

    @app.post("/stacks/<stack_id>/daemon-params")
    def daemon_params_save(stack_id: str):
        if service.stack(stack_id) is None:
            abort(404)
        if not _csrf_ok():
            abort(400)
        rid, values = _daemon_param_form(stack_id)
        shown = _daemon_page_form(stack_id)
        result = (_daemon_page.save(service, stack_id, rid, values, shown) if shown
                  else service.save_daemon_params(stack_id, values, rid=rid, shown=_shown_params()))
        flash(result.summary, "ok" if result.ok else "warn")
        return _daemon_page_back(rid, shown, result) if shown else _dp_back(stack_id, rid)

    @app.post("/stacks/<stack_id>/daemon-params/apply")
    def daemon_params_apply(stack_id: str):
        if service.stack(stack_id) is None:
            abort(404)
        if not _csrf_ok():
            abort(400)
        rid, values = _daemon_param_form(stack_id)
        if shown := _daemon_page_form(stack_id):                        # the daemon's page: nothing is saved
            result = service.apply_daemon_params(stack_id, rid=rid, values=values, shown=shown)
            _flash_lines(result, "ok" if result.ok and not result.data.get("at_start") else "warn", "Apply live: ")
            return _daemon_page_back(rid, shown, result, {n: values[n] for n in result.data.get("applied", ())})
        save = service.save_daemon_params(stack_id, values, rid=rid, shown=_shown_params())   # persist first
        if not save.ok:
            flash(save.summary, "warn")
            return _dp_back(stack_id, rid)
        result = service.apply_daemon_params(stack_id, rid=rid)         # then push live
        # Truthful: partial/total apply failure flashes as a warning (never green), and the
        # timing override stays saved regardless.
        flash("Saved. Apply live: " + result.summary
              + (" — " + "; ".join(result.details) if result.details else ""),
              "ok" if result.ok else "warn")
        return _dp_back(stack_id, rid)

    @app.post("/stacks/<stack_id>/daemon-params/reset")
    def daemon_params_reset(stack_id: str):
        if service.stack(stack_id) is None:
            abort(404)
        if not _csrf_ok():
            abort(400)
        rid, _values = _daemon_param_form(stack_id)
        shown = _daemon_page_form(stack_id)
        result = (_daemon_page.reset(service, stack_id, rid, shown) if shown
                  else service.reset_daemon_params(stack_id, rid=rid))
        if shown:
            _flash_lines(result, "ok" if result.ok else "warn")
            return _daemon_page_back(rid, shown, result, reset=stack_id)
        flash(result.summary, "ok" if result.ok else "warn")
        return _dp_back(stack_id, rid)

    def _meshcore_name_fields() -> str:
        """The Settings form fields of the chat node name and the repeater node name, comma-joined (`?bad=`)."""
        return ",".join(service._config_field(_meshcore_mode.STACK_ID, "file", _meshcore_mode.NODE_ID, n)
                        for n in ("node_name", "repeater_name"))

    @app.post("/stacks/<stack_id>/config/reset")
    def stack_config_reset(stack_id: str):
        if service.stack(stack_id) is None:
            abort(404)
        if not _csrf_ok():
            abort(400)
        inst = _settings_form_inst(stack_id)
        result = service.reset_config(stack_id, inst.band if inst else "", inst)
        flash(result.summary, ("ok" if result.ok else "warn") + f" @stack-cfgacts-{stack_id}")   # under its row
        return redirect(url_for("stacks_overview", radio=inst.rid if inst else None, cfg=stack_id)
                        + "#stack-settings-" + stack_id)

    @app.get("/healthz")
    def healthz():
        # Cheap liveness: manifest parses; does NOT run the full probe sweep.
        stacks = service.stacks()
        return jsonify(status="ok", stacks=len(stacks), version=__version__)

    @app.errorhandler(404)
    def _not_found(_err):
        return render_template("error.html", code=404, message="Not found"), 404

    @app.errorhandler(405)
    def _method_not_allowed(_err):
        # A GET can only 405 on a POST-only ACTION URL — a browser stranded on the form target
        # (see /self-update/apply's stray-GET note). Never dead-end that reload; a non-GET 405
        # (a stray POST to a page URL) stays a real error page.
        if request.method == "GET":
            return redirect(url_for("stacks_overview"))
        return render_template("error.html", code=405, message="Method not allowed"), 405

    @app.errorhandler(Exception)
    def _unexpected(err):
        # HTTP errors (404/405/400 …) keep their own status/handling.
        from werkzeug.exceptions import HTTPException
        if isinstance(err, HTTPException):
            return err
        # Last-resort boundary: an UNEXPECTED escape (e.g. a runtime-root FS/containment
        # error not already typed at the service layer) renders a clean, typed message —
        # never a traceback (debug/reloader are off). Expected failures are still typed
        # ActionResults upstream; this only stops a stray exception leaking a stack trace.
        app.logger.exception("unexpected error handling %s", request.path)
        return render_template("error.html", code=500,
                               message="Internal error — see the server log."), 500

    # ---- Webserver: controller-owned component, rendered INLINE in the controller row on
    # /stacks (no separate page). This route redirects to that anchor.
    @app.route("/stacks/loraham-pi-control")
    def controller_webserver():
        return redirect(url_for("stacks_overview") + "#webserver-row")

    @app.get("/webserver/logs")
    def webserver_logs():
        # The LHPC-managed nginx front-end's on-disk access/error logs. Read-only, cached-only:
        # a bounded no-follow tail (no service probe). `src` is whitelisted to error|access.
        src = "access" if request.args.get("src") == "access" else "error"
        path, lines = service.webserver_log_tail(src, 300)
        return render_template("webserver_logs.html", version=__version__, src=src, path=path, lines=lines,
                               log_source="webserver-" + src,
                               log_crumbs=_log_crumbs(_submenus.CONTROLLER, "webserver-row--logs",
                                                      ("webserver-row", "Logs")),
                               show_url=_show_url(_submenus.CONTROLLER, "webserver-row--logs"))

    @app.get("/firewall/logs")
    def firewall_logs():
        # The managed firewall's per-check diagnostic log (/run/lhpc-firewall/firewall.log),
        # written by the root helper and read GET-safe (bounded no-follow). tmpfs — per boot.
        path, lines = service.firewall_log_tail(300)
        return render_template("firewall_logs.html", version=__version__, path=path, lines=lines, log_source="firewall",
                               log_crumbs=_log_crumbs(_submenus.CONTROLLER, "firewall-row--log", ("firewall-row", "Log")),
                               show_url=_show_url(_submenus.CONTROLLER, "firewall-row--log"))

    @app.get("/controller/logs")
    def controller_logs():
        # The controller's OWN process logs — on-disk files under logs/ (StandardOutput=append:).
        # Read-only, non-network, bounded no-follow file tail; `src` is an EXPLICIT whitelist —
        # an unknown value normalizes to "web" here AND is rejected by the service map, so it can
        # never alias to the wrong log.
        _SRC_UNITS = {"web": "lhpc-web.service", "selfupdate": "lhpc-selfupdate.service",
                      "boot-restore": "lhpc-boot-restore.service"}
        src = request.args.get("src", "web")
        if src not in _SRC_UNITS:
            src = "web"
        unit = _SRC_UNITS[src]
        path, lines = service.controller_log_tail(src, 300)
        return render_template("controller_logs.html", version=__version__, src=src, unit=unit,
                               path=path, lines=lines, log_source="controller-" + src,
                               log_crumbs=_log_crumbs(_submenus.CONTROLLER, "controller-logs", ("controller-row", "Logs")),
                               show_url=_show_url(_submenus.CONTROLLER, "controller-logs"))

    # The Apps page's preview of the controller's, the webserver's and the firewall's logs.
    # A fixed whitelist, each source the bounded tail reader its full page uses; any other value is 404.
    # Return the source and its bounded tail without a file path: 30 lines by default,
    # or `?lines=N` (1..300) for full-page refreshes. Responses use no-store.
    _PREVIEW = {"controller-web": lambda n: service.controller_log_tail("web", n),
                "controller-selfupdate": lambda n: service.controller_log_tail("selfupdate", n),
                "controller-boot-restore": lambda n: service.controller_log_tail("boot-restore", n),
                "webserver-error": lambda n: service.webserver_log_tail("error", n),
                "webserver-access": lambda n: service.webserver_log_tail("access", n),
                "firewall": lambda n: service.firewall_log_tail(lines=n)}
    _PREVIEW_LINES, _PAGE_LINES = 30, 300

    @app.get("/api/logpreview/<source>")
    def log_preview_api(source: str):
        read = _PREVIEW.get(source)
        if read is None:
            abort(404)
        n = max(1, min(request.args.get("lines", _PREVIEW_LINES, type=int), _PAGE_LINES))
        _path, lines = read(n)
        return jsonify(source=source, lines=list(lines)[-n:])

    def _ws_back():
        return redirect(url_for("stacks_overview") + "#webserver-row")

    def _apply_opts() -> dict:
        """The options of a Webserver Apply from this browser, read right before it: when nginx carries the request, the
        restart waits for the answer (`_apply_answer`). Notes the console listener nginx has now."""
        if not served_via_nginx():
            return {}
        _g.console_before = _webserver.read_applied(service.paths).get("console") or {}
        return {"restart_later": True}

    def _moved_console() -> str:
        """The console's new address (`scheme://host:port`) when the Apply just done takes it from the one this browser
        uses, else "". Without a record of the address before, it is always named: it may have moved."""
        was = _g.get("console_before")
        if was is None:
            return ""
        now = service.config().webserver
        if not now.remote_exposed and not peer_is_loopback():          # closed to this browser
            return _webserver.console_urls(now)[0].rstrip("/")
        if (was.get("scheme"), was.get("port")) == (now.scheme, now.port):
            return ""
        return f"{now.scheme}://{_url_host(request.host or '')}:{now.port}"

    def _port_in_use_banner(r, own) -> Markup:
        """The text and the button of an Apply's refusal for a port that another program holds. `own`: the page id of the
        refused form ("" for the console's), None for a form without a port."""
        page = service.web_page(r.data["page"]) if r.data["page"] else None
        return Markup(render_template("_port_in_use.html", summary=r.summary, hit=r.data, own=r.data["page"] == own,  # noqa: S704
                                      stack_id=page.stack_id if page else ""))

    def _apply_answer(r, back: str, dest: str = "", refused: str = "warn", own=None):
        """The answer to a Webserver Apply: its result on the page `back`. When nginx still has to restart, or the console
        moved away from this browser's address, a redirect would meet no listener: the "Restarting" page is answered, the
        restart runs after the response was closed (as in `console_restart`), and the page's button leads to
        `webserver_applied`, which shows the final result. `own`: see `_port_in_use_banner`."""
        def show(res) -> None:
            if res.data.get("reason") == "port-in-use":
                *notes, _whose, _search, _advice = res.details            # the banner has its own three lines
                for i, text in enumerate([_port_in_use_banner(res, own), *notes]):
                    flash(text, ("warn" if i else "err whole") + dest)
                return
            flash(res.summary, ("ok" if res.ok else "err") + dest)
            for d in res.details:
                flash(d, ("warn" if res.ok else refused) + dest)

        run = r.data.get("restart")
        moved = _moved_console() if r.ok else ""
        if not (run or moved):
            show(r)
            return redirect(back)
        # The result is shown by a later GET: settle here where this POST's form is (`_address_results`, `_menu_return`).
        dest = dest or (f" @{place}" if (place := _result_place()) else "")
        back = _menu_return(redirect(back)).headers["Location"]
        # The same address with http opens the console whether the restart works or not: nginx sends http on to https while it
        # still has that (`webserver._HTTP_TO_HTTPS`). The port is the last Apply's: nginx passes the Host without one.
        port = (_g.get("console_before") or {}).get("port")
        entry = {"result": None if run else r, "show": show, "back": back, "moved": moved,
                 "same_with_http": moved == f"http://{_url_host(request.host or '')}:{port}"}
        token = _applies.put(entry)
        resp = Response(_apply_wait_page(token, entry, pending=run is not None))

        def _restart() -> None:
            try:
                entry["result"] = run()
            except Exception as exc:
                entry["result"] = _ActionResult(False, f"the restart of nginx failed: {exc}")
            if not entry["result"].ok:                # the browser may never come back to read it
                print(f"WARN web server settings not in force after the Restarting page: {entry['result'].summary}",
                      file=sys.stderr, flush=True)

        if run:
            resp.call_on_close(lambda: _defer(_UPDATE_QUEUE_DELAY_S, _restart))
        return resp

    def _apply_wait_page(token: str, entry: dict, pending: bool) -> str:
        # While the restart is still to run (`pending`), this address is the one that can tell that it failed. The caller
        # says so: the worker may set the result at any moment.
        here = url_for("webserver_applied", token=token)
        return render_template("updating.html", version=__version__, moved=entry["moved"], pending=pending,
                               stay=pending and not entry["same_with_http"], here=here, nginx_back=entry["moved"] + here)

    @app.post("/new-network")
    def new_network():
        """The answer to one of Home's questions."""
        if not _csrf_ok():
            abort(400)
        cidr, back = request.form.get("cidr", ""), url_for("dashboard")
        if (net := _open_network.here(service, cidr)) and _changed_since("shown_name", net["name"], "The box's network", "the button"):
            return redirect(back)
        if request.form.get("answer") == "open":
            tick = _open_network.tick(service)
            if _changed_since("shown_opens", tick["opens"], "What opens there", "Open"):
                return redirect(back)
            return _apply_answer(_open_network.open_to(service, cidr, request.form.get("without_login", "").split(), only=tick["ids"], **_apply_opts()), back)
        res = _open_network.not_now(service, cidr)
        flash(res.summary, "ok" if res.ok else "warn")
        return redirect(back)

    @app.get("/webserver/applied/<token>")
    def webserver_applied(token: str):
        """The button of an Apply's "Restarting" page: the result on the page of the form, or the page once more while the
        restart still runs. An unknown token (shown already, or the console restarted) opens the Webserver panel."""
        entry = _applies.peek(token)
        if entry is None:
            return _ws_back()
        if entry["result"] is None:
            return _apply_wait_page(token, entry, pending=True)
        if _applies.take(token) is None:            # another request showed it just now
            return _ws_back()
        entry["show"](entry["result"])
        return redirect(entry["back"])

    @app.post("/boot-restore")
    def boot_restore_set():
        if not _csrf_ok():
            abort(400)
        res = service.set_boot_restore(request.form.get("restore") == "on")
        flash(res.summary, "ok" if res.ok else "warn")
        return redirect(url_for("dashboard"))          # the switch lives on the dashboard's System box

    def _changed_since(field: str, now: str, what: str = "The Allowed CIDRs", button: str = "Apply") -> bool:
        """The form was opened before a join, the access point or another window changed `what`: its old values (`field`:
        what it showed) would take that back, so nothing is saved."""
        if request.form.get(field, now) == now:
            return False
        service.config().strict()                       # `now` is a default then, not a change
        flash(f"{what} changed after this page was opened. Nothing was saved: check the settings, then press {button} again.", "err")
        return True

    @app.route("/webserver/configure", methods=["POST"])
    def webserver_configure():
        if not _csrf_ok():
            abort(400)
        f = request.form
        saved = service.config().webserver
        if (_changed_since("shown_cidrs", ",".join(saved.allowed_cidrs))
                or _changed_since("shown_bind", f"{saved.bind} {saved.port} {saved.scheme} {saved.access_mode}",
                                  "The address, scheme or access mode")
                or _changed_since("shown_names", ",".join((*saved.dns_sans, *saved.ip_sans)), "The certificate's names")):
            return _ws_back()
        fields = {}
        if f.get("bind"):
            fields["bind"] = f["bind"]
        if f.get("port"):
            fields["port"] = f["port"]
        if f.get("access_mode"):
            fields["access_mode"] = f["access_mode"]
        if f.get("scheme"):
            fields["scheme"] = f["scheme"]
        if "dns_sans" in f:
            fields["dns_sans"] = [x.strip() for x in f.get("dns_sans", "").split(",") if x.strip()]
        if "ip_sans" in f:
            fields["ip_sans"] = [x.strip() for x in f.get("ip_sans", "").split(",") if x.strip()]
        if "cidrs" in f:
            fields["allowed_cidrs"] = [x.strip() for x in f.get("cidrs", "").split(",") if x.strip()]
        # Single "Apply": save-and-apply. remote_exposed is derived from bind in the service; a remote/
        # public/no-auth/http config needs the typed confirmation (same contract as the per-stack proxy).
        phrase = f.get("confirm_phrase", "").strip()
        r = service.webserver_configure_apply(
            **fields, confirm=phrase in ("enable-remote", "enable-remote-danger"),
            confirm_public=(phrase == "enable-remote-danger"),
            accept_unverified=(f.get("accept_unverified_clock") == "1"),
            replace_digest=(f.get("replacement_digest") or None), **_apply_opts())
        if r.data.get("reason") == "certificate-replacement":
            # The confirm page sends the Apply again with this replacement's digest (the digest covers the
            # installed certificate and its old and new names).
            echo = [(k, f[k]) for k in ("bind", "port", "scheme", "access_mode", "cidrs", "shown_bind", "shown_cidrs", "shown_names",
                                        "dns_sans", "ip_sans", "confirm_phrase", "accept_unverified_clock")
                    if k in f]
            return render_template("webserver_replace_confirm.html", version=__version__,
                                   summary=r.summary, details=r.details, echo=echo,
                                   digest=r.data["replacement"]["digest"])
        return _apply_answer(r, url_for("stacks_overview") + "#webserver-row", own="")

    @app.post("/webserver/apply")
    def webserver_apply():
        """Firewall › Apply & commands: activate the saved console and proxy settings, as `lhpc webserver apply` does."""
        if not _csrf_ok():
            abort(400)
        r = service.webserver_apply(**_apply_opts())
        return _apply_answer(r, url_for("stacks_overview") + "#firewall-row")

    @app.post("/stacks/<stack_id>/webserver")
    def stack_web_configure(stack_id: str):
        """Web-UI proxy policy for ONE proxied page of the stack (`page`, `<page>@<rid>`). A bare page (none given, or
        one without `@<rid>`) is the stack's instance on its lowest enabled radio; with no such radio the reason is
        shown (no hardware list, or no radio for the stack). Same
        typed-confirmation contract as /webserver/configure."""
        if not _csrf_ok():
            abort(400)
        f = request.form
        page_id = (f.get("page") or stack_id).strip()
        if "@" not in page_id and service.stack(stack_id) is not None:
            can = _instances.can_run_on(service, service.stack(stack_id))
            if not can:
                from lhpc.core import radio_start as _rs
                flash(_rs.no_list_notice(service.paths)
                      or f"{stack_id} can run on no enabled radio of the hardware list: add one on the Hardware page", "err")
                return redirect(url_for("stacks_overview") + "#stackrow-" + stack_id)
            page_id = f"{page_id}@{can[0]}"
        page = service.web_page(page_id)
        if service.stack(stack_id) is None or page is None or page.stack_id != stack_id:
            abort(404)                                   # unknown stack, or not one of its pages
        back = url_for("stacks_overview", open=stack_id, radio=page_id.partition("@")[2]) + "#stack-webserver-" + page_id
        saved = service._page_settings(page)
        if (_changed_since("shown_cidrs", ",".join(getattr(saved, "allowed_cidrs", ())))
                or _changed_since("shown_page", f"{saved.mode} {saved.port} {saved.scheme} {saved.access_mode}" if saved else "",
                                  "The page's access, port, scheme or access mode")):
            return redirect(back)
        cidrs = [x.strip() for x in f.get("cidrs", "").split(",") if x.strip()]
        phrase = f.get("confirm_phrase", "").strip()
        # Single "Apply": save-and-apply in one action (autosave, then validate + reload).
        r = service.stack_web_configure_apply(
            page_id,
            mode=(f.get("mode") or None),
            port=(f.get("port") or None),
            scheme=(f.get("scheme") or None),
            access_mode=(f.get("access_mode") or None),
            cidrs=cidrs if "cidrs" in f else None,
            confirm=phrase in ("enable-remote", "enable-remote-danger"),
            confirm_public=(phrase == "enable-remote-danger"), **_apply_opts())
        if r.ok and f.get("offered") and not r.data.get("restart"):        # the button of `_port_in_use_banner`
            name, _, rid = page.label.partition(" @")
            link = Markup('<a href="{0}">{0}</a>') if peer_is_loopback() else "{0}"     # the box's own address
            r = _dataclasses.replace(
                r, summary=f"The {name} web page{f' of {rid}' if rid else ''} is on port {f['port']} now",
                details=["Web server settings applied.",
                         *(link.format(d.strip()) if d.strip().startswith(("http://", "https://")) else d
                           for d in r.details if not d.startswith("lhpc webserver apply"))])
        # The result belongs to the block that holds this form, the page's proxy Settings
        # (`stack-webserver-<page>--settings`); it shows there, on the Stacks page of that stack and radio (the panel is
        # server-rendered there, so the anchor resolves without JS); NOT ?cfg, which opens the stack's Settings.
        block = "stack-webserver-" + page_id + "--settings"
        return _apply_answer(r, back, " @" + block, refused="err", own=page_id)

    @app.post("/webserver/stacks")
    def stack_webs_configure():
        """ONE common policy for every eligible stack web UI ('Stacks Web Proxies'). Same typed-
        confirmation contract as the per-stack form; ports stay per-stack (preserved, or the
        suggested default where missing). Validation/persistence live in the service layer."""
        if not _csrf_ok():
            abort(400)
        f = request.form
        phrase = f.get("confirm_phrase", "").strip()
        if _changed_since("shown_cidrs", service._stack_webs_common()["each"]):
            return redirect(url_for("stacks_overview", wsg=1) + "#ws-stackwebs")
        # No field defaults here: the service refuses an unset one. A default would rewrite
        # EVERY page's policy from a select the operator never touched.
        r = service.stack_webs_configure_apply(
            mode=f.get("mode", ""),
            scheme=f.get("scheme", ""),
            access_mode=f.get("access_mode", ""),
            cidrs=[x.strip() for x in f.get("cidrs", "").split(",") if x.strip()],
            confirm=phrase in ("enable-remote", "enable-remote-danger"),
            confirm_public=(phrase == "enable-remote-danger"), **_apply_opts())
        # ONE banner at the bulk form: the summary its title, each refused or noted item one line.
        return _apply_answer(r, url_for("stacks_overview", wsg=1) + "#ws-stackwebs", " @ws-stackwebs", refused="err")

    @app.route("/webserver/reset", methods=["POST"])
    def webserver_reset():
        if not _csrf_ok():
            abort(400)
        if request.form.get("confirm_phrase", "") != "reset":
            flash("type 'reset' to confirm reset-to-default", "err")
            return _ws_back()
        r = service.webserver_reset_defaults()
        flash(r.summary, "ok" if r.ok else "err")
        return _ws_back()

    @app.post("/backup/download")
    def backup_download():
        """The whole-box backup (`lhpc backup`) as a browser download, with an optional password typed
        twice. Written under the locks into an unnamed file in state/, sent after they are released; every
        refusal is a normal page before the first byte, and nothing named stays on the box."""
        if not _csrf_ok():
            abort(400)
        password = request.form.get("password", "")
        if password != request.form.get("password_again", ""):
            flash("The two passwords differ. No backup file was written.", "err")
            return redirect(url_for("stacks_overview") + "#controller-backup")
        r = service.secrets_backup(password=password or None, download=True)
        if not r.ok:
            flash(r.summary, "err")
            return redirect(url_for("stacks_overview") + "#controller-backup")
        fd = r.data["fd"]
        resp = send_file(_os.fdopen(fd, "rb"), as_attachment=True, download_name=r.data["path"].rpartition("/")[2],
                         mimetype="application/octet-stream")              # the response closes the file
        resp.content_length = _os.fstat(fd).st_size        # not set for a file object; no-store: _SECURITY_HEADERS
        # the file is written: named after the click's marker, read by static/backup.js (not HttpOnly)
        token = request.form.get("progress", "")
        if _re.fullmatch(r"[0-9a-f]{16}", token):
            resp.set_cookie("lhpc_backup_" + token, "done", max_age=60, path="/", samesite="Strict",
                            secure=_cookies_secure())
        return resp

    def _backup_back():
        return redirect(url_for("stacks_overview") + "#controller-backup")

    _restore_lock = threading.Lock()

    def _one_at_a_time(view):
        """An upload and a restore share the one staged file: a request that comes while another works on it is refused."""
        @wraps(view)
        def alone():
            if not _csrf_ok():
                abort(400)
            if not _restore_lock.acquire(blocking=False):
                flash("Another upload or restore of a backup is still running; this request changed nothing. Try again "
                      "when it is done.", "err")
                return _backup_back()
            try:
                return view()
            finally:
                _restore_lock.release()
        return alone

    @app.post("/backup/upload")
    @_one_at_a_time
    def backup_upload():
        """Stage the upload in state/backup-upload (0600) and preview the restore without applying it."""
        state = _Path(service.runtime_root) / "state"
        _restores.clear()
        up, password = request.files.get("file"), request.form.get("password", "")
        if up is None or not up.filename:
            _sb.drop_upload(state)
            flash("Choose a backup file. Nothing was changed.", "err")
            return _backup_back()
        try:
            digest, encrypted = _sb.stage_upload(state, up.stream)
        except OSError as exc:
            flash(f"The upload could not be stored ({exc.strerror or exc}); nothing was changed.", "err")
            return _backup_back()
        if encrypted and not password:
            _sb.drop_upload(state)
            flash("This file has a password: choose it again and type its password. Nothing was changed.", "err")
            return _backup_back()
        r = service.secrets_restore(str(state / _sb.UPLOAD), password=password or None, from_console=True)
        if not r.ok:
            _sb.drop_upload(state)
            flash(r.summary, "err")
            return _backup_back()
        token = _restores.put({"plan": r.data["plan"], "digest": digest, "password": password or None})
        stops = [f"lhpc stack stop {k}" for s in service.stacks() if service.stack_running(s.id)
                 for k in _instances.stop_keys(service, s.id)]
        return render_template("backup_restore.html", details=r.details, stops=stops, token=token, done=None)

    @app.post("/backup/restore")
    @_one_at_a_time
    def backup_restore():
        """Restore, step 2: the plan shown is applied only with the word `overwrite`, a kept plan and an
        unchanged staged file; Cancel applies nothing. The staged file goes with its plan, also with one that is too old."""
        state = _Path(service.runtime_root) / "state"
        kept = _restores.take(request.form.get("token", ""))
        if kept is None:                    # a second press too; a staged upload is then another plan's, or of none
            if not len(_restores):
                _sb.drop_upload(state)
            flash("This restore plan is gone: it was used, replaced or too old, or the console was restarted. If you "
                  "pressed Restore before, that restore may be done. To restore again, upload the file again.", "err")
            return _backup_back()
        try:
            if request.form.get("cancel"):
                flash("Restore cancelled; nothing was changed.", "ok")
                return _backup_back()
            if request.form.get("word", "") != "overwrite":
                flash("Type the word overwrite to restore. Nothing was changed.", "err")
                return _backup_back()
            if _sb.upload_digest(state) != kept["digest"]:
                flash("The uploaded file changed after the plan was shown: upload it again. Nothing was changed.",
                      "err")
                return _backup_back()
            r = service.secrets_restore(str(state / _sb.UPLOAD), choice="overwrite", password=kept["password"],
                                        expected_plan=kept["plan"], from_console=True)
        finally:
            _sb.drop_upload(state)
        if not r.ok:
            flash(" ".join([r.summary, *r.next_commands]), "err")
            return _backup_back()
        return render_template("backup_restore.html", details=r.details, stops=[], token=None, done=r)

    @app.post("/operator/callsign")
    def operator_callsign_save():
        """The GLOBAL operator callsign — its own deliberate card on the LHPC main card,
        never a stack-page side effect. Empty clears it (licensed stacks then require
        their local callsign)."""
        if not _csrf_ok():
            abort(400)
        r = service.set_operator_identity(callsign=request.form.get("callsign", "").strip())
        flash(r.summary + (" " + "; ".join(r.details) if r.details else ""),
              "ok" if r.ok else "err")
        return redirect(url_for("stacks_overview") + "#operator-callsign")

    @app.route("/webserver/verify", methods=["POST"])
    def webserver_verify():
        if not _csrf_ok():
            abort(400)
        # This console answers this request: that proves it is serving (not that its unit is active).
        r = service.webserver_verify(console_serving=True)
        flash(r.summary, "ok" if r.ok else "warn")
        return _ws_back()

    def _fw_back():
        return redirect(url_for("stacks_overview") + "#firewall-row")

    def _fw_open_port_rows(f):
        """The Open ports table's rows (op_*_<i>; the last index is the add row): a ticked Remove and a row without
        name and port are left out. None when the form has no table (the rows stay as saved)."""
        if "op_name_0" not in f:
            return None
        rows, i = [], 0
        while f"op_name_{i}" in f:
            name, port = f.get(f"op_name_{i}", "").strip(), f.get(f"op_port_{i}", "").strip()
            if (name or port) and f.get(f"op_remove_{i}") not in ("on", "yes", "1"):
                rows.append({"name": name, "port": port, "proto": f.get(f"op_proto_{i}", "tcp"),
                             "from": f.get(f"op_from_{i}", ""), "on": f.get(f"op_on_{i}") in ("on", "yes", "1")})
            i += 1
        return rows

    @app.route("/firewall/configure", methods=["GET", "POST"])
    def firewall_configure():
        if request.method != "POST":                    # GET and its automatic HEAD never configure
            return redirect(url_for("stacks_overview") + "#firewall-row")
        if not _csrf_ok():
            abort(400)
        f = request.form
        close_ssh = f.get("confirm_close_ssh") in ("on", "yes", "1")
        if f.get("recommended") == "yes":
            r = service.firewall_configure(recommended=True, confirm_close_ssh=close_ssh)
        elif "switch" in f:                                     # this form carries no other setting
            if f["switch"] not in ("on", "off"):
                abort(400)
            r = service.firewall_configure(enabled=f["switch"] == "on", confirm_close_ssh=close_ssh)
        else:
            if _changed_since("shown_settings", _open_ports.form_text(service.config().firewall, service._system.etc_root),
                              "The firewall settings", "Save firewall settings"):
                return _fw_back()
            allow = [k[len("allow_"):] for k in f if k.startswith("allow_")
                     and f.get(k) in ("on", "yes", "1")]
            r = service.firewall_configure(
                mode=(f.get("mode") or None),
                allow_endpoints=allow,
                open_ports=_fw_open_port_rows(f),
                confirm_close_ssh=close_ssh,
                ap_enabled=(f.get("ap_enabled") in ("on", "yes", "1")),
                ap_interface=(f.get("ap_interface") or ""),
                ap_cidr=(f.get("ap_cidr") or ""))
        flash(r.summary, "ok" if r.ok else "err")
        for d in r.details:
            flash(d, "warn")
        return _fw_back()

    @app.post("/firewall/apply")
    def firewall_apply():
        """Firewall › Apply & commands: ask the root helper for the saved settings now (`firewall_auto.apply_now`)."""
        if not _csrf_ok():
            abort(400)
        r = _firewall_auto.apply_now(service)
        flash(r.summary, "ok" if r.ok else "err")
        for d in r.details:
            flash(d, "warn")
        return _fw_back()

    @app.route("/firewall/refresh", methods=["POST"])
    def firewall_refresh():
        # READ-ONLY: re-render the cached status from the root-written receipt. It cannot
        # inspect live nftables (unprivileged) — the immediate-check sudo command is shown
        # in the panel for that.
        if not _csrf_ok():
            abort(400)
        st = service.firewall_status()
        flash(st.get("line", "firewall status refreshed"),
              "ok" if st.get("live_ok") else "warn")
        return _fw_back()

    def _accept_unverified_clock() -> bool:
        """The WebGUI half of the one-shot clock override. Read per REQUEST and never stored,
        which is what makes it one-shot: there is no session flag and no setting to forget to
        clear. It is its own checkbox, deliberately separate from the typed destructive
        confirmations beside it -- "yes, recreate my CAs" and "yes, I accept certificates dated
        from a clock this box cannot verify" are different statements."""
        return request.form.get("accept_unverified_clock") == "1"

    @app.route("/webserver/init", methods=["POST"])
    def webserver_init():
        if not _csrf_ok():
            abort(400)
        # First-time init on a fresh PKI needs no phrase; RE-initializing (destructive) requires
        # the typed phrase 'recreate'.
        confirm = request.form.get("confirm_phrase", "").strip() == "recreate"
        # No clock override: init is not clock-gated (commissioning may not depend on a clock),
        # and an unverified clock yields the fixed provisional window, not dates from the clock.
        r = service.webserver_init(confirm=confirm)
        # nginx takes the new CAs with its next load. Not from here: it would shut out a browser with an old certificate.
        flash(r.summary + (". The old certificates still open LHPC, and new ones do not, until nginx loads the new authorities: with "
                           "the next Apply, Renew, Revoke or restart, or when LHPC renews something by itself. Issue and save your new "
                           "certificate now." if r.ok and confirm else ""), "ok" if r.ok else "err")
        return _ws_back()

    @app.route("/webserver/tls-renew", methods=["POST"])
    def webserver_tls_renew():
        if not _csrf_ok():
            abort(400)
        r = service.webserver_tls_renew(_accept_unverified_clock(), serve=True)
        flash(r.summary, "ok" if r.ok else "err")
        return _ws_back()

    @app.route("/webserver/cert", methods=["POST"])
    def webserver_cert():
        if not _csrf_ok():
            abort(400)
        f = request.form
        op, label = f.get("op", ""), f.get("label", "")
        if op == "issue":
            pw = _secrets.token_urlsafe(18)     # one-time; shown once, never persisted/logged
            r = service.webserver_cert_issue(label, pw, _accept_unverified_clock())
            if r.ok:
                # The passphrase never enters the (readable) session cookie: a one-shot slot, the
                # redirect carries only its nonce, the next page shows it once.
                flash(f"{r.summary}. The one-time passphrase is shown below; record it now.", "ok")
                if p12_allowed():
                    flash("Bundle ready: download it now.", "info")
                else:
                    flash("Bundle created. This browser showed no valid device certificate, so it cannot download it: "
                          "use the fetch command, or a browser on the box.", "warn")
                return redirect(url_for("stacks_overview", pw=_passphrases.put(pw)) + "#webserver-row")
            flash(r.summary, "err")
        elif op == "reissue":
            return _cert_renew(label)
        elif op == "revoke":
            # Typed confirmation: the operator must type the exact certificate label to revoke it.
            if f.get("confirm_phrase", "").strip() != label:
                flash(f"type the certificate label '{label}' to confirm revocation", "err")
            else:
                r = service.webserver_cert_revoke(label, _accept_unverified_clock())
                flash(r.summary, "ok" if r.ok else "err")
        else:
            flash("unknown certificate action", "err")
        return _ws_back()

    def _cert_renew(label: str):
        """Renew a client certificate. Without the tick or the serial it was asked about: the confirm page, nothing
        changed. A renewal revokes the old certificate and reloads the proxy, so the browser that uses it may load
        nothing more: the answer itself holds the one-time password and the file."""
        def rows():
            return [c for c in service.webserver_cert_list().data["certs"] if c.get("label") == label]
        if not rows():
            flash(f"no client certificate '{label}'", "err")
            return _ws_back()
        serial, res, note, again = request.form.get("serial", ""), None, "", True
        if request.form.get("confirmed") == "yes" and serial:
            pw = _secrets.token_urlsafe(18)         # one-time; only in this answer, never persisted/logged
            res = service.webserver_cert_reissue(label, pw, _accept_unverified_clock(), old_serial=serial)
            if res.data.get("bundle_created"):      # also with a failed proxy reload: the new certificate exists
                allowed = p12_allowed()
                blob = service.webserver_cert_export_bytes(label) if allowed else None
                mine = blob and _hashlib.sha256(blob).hexdigest() == res.data["export_sha256"]
                return render_template("cert_renew.html", label=label, res=res, pw=pw, allowed=allowed,
                                       p12=_base64.b64encode(blob).decode() if mine else "")
            active = [c["serial"] for c in rows() if c["state"] == "active"]
            again = not active or serial in active
            note = ("" if not again else "Nothing was changed." if active else
                    f"No active certificate is recorded for '{label}'. Try again now, before you leave this page.")
        return render_template("cert_renew.html", label=label, res=res, note=note, again=again,
                               serial=serial if res is not None else rows()[-1]["serial"])

    @app.route("/webserver/ca.crt")
    def webserver_ca_download():
        # The server CA CERTIFICATE is public material (no key), so everybody may load it — the
        # risk profile is trust-on-first-use, same as the scp path. This is also the import
        # path a phone can use. The .p12 below holds a key: p12_allowed.
        blob = service.webserver_server_ca_bytes()
        if not blob:
            abort(404)
        from flask import Response
        return Response(blob, mimetype="application/x-x509-ca-cert",
                        headers={"Content-Disposition":
                                 'attachment; filename="lhpc-server-ca.crt"'})

    @app.route("/webserver/cert/<label>/download")
    def webserver_cert_download(label):
        # A private key: the box itself, or a browser with a verified client certificate.
        if not p12_allowed():
            abort(403)
        try:
            blob = service.webserver_cert_export_bytes(label)
        except Exception:
            abort(404)
        if not blob:
            abort(404)
        from flask import Response
        safe = label.replace('"', "").replace("\\", "")
        return Response(blob, mimetype="application/x-pkcs12",
                        headers={"Content-Disposition": f'attachment; filename="{safe}.p12"',
                                 "Cache-Control": "no-store"})

    return app


# Periodic background update check: default cadence + hard bounds. 0 disables the loop
# (the one startup check still runs). Clamped so a typo can neither hammer upstream
# (min 1h) nor silently never check (max 7 days).
UPDATE_CHECK_DEFAULT_HOURS = 12
UPDATE_CHECK_MIN_HOURS = 1
UPDATE_CHECK_MAX_HOURS = 168


def update_check_interval_s() -> float:
    """Resolve `[web] update_check_hours` from config/local.toml to seconds (0 = disabled).
    A bad type falls back to the default; out-of-range values are clamped to 1..168 — never an exception
    (this runs on server startup)."""
    try:
        from lhpc.core.config import load_config
        from lhpc.core.paths import resolve_paths
        raw = load_config(resolve_paths()).get("web", "update_check_hours",
                                               UPDATE_CHECK_DEFAULT_HOURS)
    except Exception:
        raw = UPDATE_CHECK_DEFAULT_HOURS
    if not isinstance(raw, int) or isinstance(raw, bool):
        raw = UPDATE_CHECK_DEFAULT_HOURS
    if raw == 0:
        return 0.0
    return float(min(max(raw, UPDATE_CHECK_MIN_HOURS), UPDATE_CHECK_MAX_HOURS)) * 3600.0


# The previous disk level per filesystem path, for ONE log line per change. Process-local and
# module-level: the web loop builds a NEW ControllerService for every pass (`_network_watch_loop`).
_DISK_LEVELS: dict[str, str] = {}


def _disk_level_log(svc) -> None:
    """Log one line per filesystem when its level CHANGES. At console start an ok level is silent
    and a low/critical one is logged once; after that, one line per transition, recovery included."""
    from lhpc.core.service_system import disk_figure
    for row in svc.disk_health():
        prev = _DISK_LEVELS.get(row["path"])
        _DISK_LEVELS[row["path"]] = row["level"]
        if prev == row["level"] or (prev is None and row["level"] == "ok"):
            continue
        print(f"disk {row['path']}: {prev or 'start'} -> {row['level']} ({disk_figure(row)})",
              flush=True)


def network_watch_pass(svc) -> float:
    """Run the watchdog pass and return the next sleep interval. Disk logging and maintenance handle exceptions
    separately. Maintenance runs even without AP support because an expired client-CA CRL can prevent console
    access. The caller handles AP probe and tick exceptions."""
    try:                            # the disk-space level: one log line per change
        _disk_level_log(svc)
    except Exception:
        pass
    try:
        from lhpc.core import maintenance
        for task, (outcome, message) in maintenance.run(svc).items():
            if outcome is maintenance.Outcome.FAILED:
                _logging.getLogger(__name__).warning("maintenance %s failed: %s", task, message)
    except Exception:
        pass
    ap_box = svc._net_watched()
    # non-AP box: probe rarely, exit never — unless an Apply or a normalisation is still owed
    interval_s = (60.0 if (ap_box or svc.webserver_apply_pending()
                           or svc.pki_normalise_pending()) else 300.0)
    if ap_box:
        svc._network_watch_tick()
    return interval_s


# Set after each web POST: it may have saved what the firewall follows (a port, a radio, the firewall itself).
_POSTED = threading.Event()


def network_watch_wait(interval_s, new_service) -> None:
    """Wait out the interval after one watch pass, in slices of at most 30 s. A web POST ends a slice at once, for
    the firewall pass only; with an interval over 60 s a fresh deferred Apply, or a POST that made the box's first access point,
    ends the whole wait."""
    deadline = time.monotonic() + interval_s
    while (left := deadline - time.monotonic()) > 0:
        posted = _POSTED.wait(min(30.0, max(0.1, left)))
        try:
            if posted:
                _POSTED.clear()
                new_service().firewall_auto_pass(background=True)
            if interval_s > 60.0 and ((svc := new_service()).webserver_apply_pending() or (posted and svc._net_watched())):
                return
        except Exception:
            pass


def run_server(host: str = "127.0.0.1", port: int = 8770, socket: bool = False) -> int:
    """Run the console. Two serving modes:

      * PRODUCTIVE (``socket=True``): serve over a protected Unix-domain socket under the
        runtime root (``state/run/lhpc-web.sock``, 0600) — NO TCP listener. This is the
        backend behind the Nginx TLS/mTLS boundary. Waitress is MANDATORY here: if it is
        absent we FAIL CLOSED (never the Flask dev server) — productive serving must never
        silently degrade.
      * INTERACTIVE (default, ``socket=False``): a loopback-only TCP bind for bare local use;
        Waitress preferred, Flask dev server only as a loud non-productive fallback.
    """
    from lhpc.core.source_fs import arm_lease_break_handler
    arm_lease_break_handler()
    if not socket and host not in _LOOPBACK_HOSTS:
        print(
            f"ERR  refusing to bind '{host}': the console is loopback-only "
            f"(allowed: {', '.join(sorted(_LOOPBACK_HOSTS))}).\n"
            "     For remote access run: lhpc webserver expose"
        )
        return 1
    # Productive serving needs Waitress. Refuse FIRST, like the host check above: before the
    # runtime lock, the app, the post-update reconcile or any watchdog thread, so a refused
    # start writes nothing and leaves nothing running.
    try:
        from waitress import serve as _waitress_serve
    except ImportError:
        _waitress_serve = None
    if socket and _waitress_serve is None:
        print("ERR  waitress is not installed — refusing to start (the Unix-socket service "
              "needs it). Install 'waitress' in the venv.")
        return 1
    # Controller-runtime lock: acquire it SHARED, NON-BLOCKING, BEFORE the startup
    # self-check or binding the socket, and hold it for the ENTIRE serving lifetime. If a
    # self-update holds it EXCLUSIVE, fail CLOSED here — never serve with unlocked source
    # that an apply could `reset --hard`/`clean` underneath the running process. The lock is
    # released in the contextmanager's finally on ALL exit paths, incl. startup failure.
    from lhpc.core import selfupdate as _su
    from lhpc.core.paths import resolve_paths as _resolve_paths
    try:
        _lock_cm = _su.controller_runtime_lock(_resolve_paths(), exclusive=False)
        _lock_cm.__enter__()
    except _su.ControllerRuntimeBusy:
        print("ERR  a self-update is in progress — not starting the web server. "
              "Retry once it finishes.")
        return 1
    except _su.ControllerRuntimeLockError as exc:
        print(f"ERR  could not acquire the controller-runtime lock ({exc}) — not starting.")
        return 1
    try:
        app = create_app()
        # Post-update firewall reconcile: this is the FRESH (new-code) process after a self-update
        # restart, so it can safely regenerate the firewall scripts + migrate the LHPC-owned nginx
        # unit with the CURRENT templates (the update itself only left a marker). Best-effort.
        try:
            for _fw_note in ControllerService().firewall_post_update_reconcile():
                print(f"INFO firewall: {_fw_note}")
        except Exception:
            pass
        # After the reconcile (it can write the nginx unit itself): an update that left units-stale asks for one
        # nginx restart, whose pre-start starts the unit repair. Best-effort: a failed write leaves the record. In its own
        # thread: after three restarts within a minute it waits, and the console does not.

        def _request_repair():
            try:
                if (note := ControllerService().self_update_request_repair()):
                    print(f"INFO self-update: {note}")
            except Exception as exc:
                print(f"WARN self-update: could not ask for the unit repair ({type(exc).__name__}: "
                      f"{' '.join(str(exc).split())}); units-stale stays recorded")

        threading.Thread(target=_request_repair, name="lhpc-repair-request", daemon=True).start()
        if socket:
            app.config["LHPC_BEHIND_NGINX"] = True
        # Best-effort, NON-BLOCKING upstream freshness checks (process startup + a slow
        # periodic loop — NOT GET routes) so the footer's "Update →" indicator appears
        # without the operator pressing "Check for updates". One check right away, then
        # every `[web] update_check_hours` (config/local.toml; default 12,
        # clamped 1..168, 0 = disabled → startup check only). self_update_check serializes
        # via the update lock and defers when busy; failures are swallowed — the footer
        # simply keeps the last cached state.
        interval_s = update_check_interval_s()

        def _selfcheck_loop():
            while True:
                try:
                    ControllerService().self_update_check()
                except Exception:
                    pass
                # Per-component source freshness, same cadence and same knob. Its OWN try/except:
                # a failing stack sweep must never kill the console's self-update cadence.
                try:
                    ControllerService().source_check()
                except Exception:
                    pass
                if interval_s <= 0:
                    return                       # periodic checks disabled: startup check only
                # Sleep in short slices so a daemon-thread teardown never blocks exit paths.
                deadline = time.monotonic() + interval_s
                while time.monotonic() < deadline:
                    time.sleep(min(30.0, max(0.1, deadline - time.monotonic())))

        threading.Thread(target=_selfcheck_loop, name="lhpc-selfcheck", daemon=True).start()

        # Network watchdog — the ONE worker for the Wi-Fi feature (started HERE only, never
        # from service construction: CLI runs and tests must not spawn threads). Each tick
        # reads the current state fresh; the first pass primes the cached views for cold-process GETs. Same shape
        # as the self-check loop: ≤30 s sleep slices, every unit in its own try/except. The
        # pass itself is `network_watch_pass` (module level, so it is unit-tested) — it also
        # carries the CRL heal for every box, AP feature or not.
        def _network_watch_loop():
            interval_s = 60.0
            while True:
                try:
                    interval_s = network_watch_pass(ControllerService())
                except Exception:
                    pass
                network_watch_wait(interval_s, ControllerService)

        threading.Thread(target=_network_watch_loop, name="lhpc-network-watch",
                         daemon=True).start()
        if socket:
            # PRODUCTIVE: Unix socket only, Waitress MANDATORY (checked first, at the top).
            # No TCP, no dev-server fallback.
            from lhpc.core import runtime_fs as _rfs
            from lhpc.core.webserver import WAITRESS_SOCK as _SOCK
            paths = _resolve_paths()
            _rfs.mkdir(paths, "state", "run")
            # waitress's request buffers and werkzeug's upload parts (a backup upload: up to 1 GB, twice)
            # go to unnamed files on the runtime disk, not to /tmp (a small tmpfs on a Pi Zero).
            import tempfile as _tempfile
            _tempfile.tempdir = str(paths.under("state"))
            sock_path = str(paths.under(*_SOCK))
            # Clear a stale socket leaf (no-follow, contained) so bind() cannot fail on leftovers.
            try:
                _rfs.unlink(paths, paths.under(*_SOCK))
            except (FileNotFoundError, OSError):
                pass
            print(f"OK   LoRaHAM Pi Control console on unix socket {sock_path} (behind nginx).")
            print("     No TCP listener. Press Ctrl-C to stop.")
            # The unit's `status` output shows no journal lines (output goes to logs/lhpc-web.log),
            # and this process owns no TCP port — nginx does. Publish the reachable URL(s) as the
            # unit's Status: line via sd_notify. Best effort: any failure is swallowed, and
            # Type=simple means there is no readiness handshake to miss.
            # (No service control here: this is a datagram to $NOTIFY_SOCKET, not a bus call.)
            try:
                from lhpc.core import sdnotify
                from lhpc.core.config import load_config as _load_config
                from lhpc.core.webserver import console_urls as _console_urls
                _wcfg = _load_config(paths).webserver
                _urls = _console_urls(_wcfg)
                _where = "remote" if _wcfg.remote_exposed else "loopback-only"
                sdnotify.notify_status(f"{' · '.join(_urls)} ({_where})")
            except Exception:
                pass
            _waitress_serve(app, unix_socket=sock_path, unix_socket_perms="600",
                            threads=8, ident="lhpc")
            return 0
        # INTERACTIVE loopback TCP (bare local use). Waitress preferred; Flask dev server only
        # as a loud, explicitly non-productive fallback.
        print(f"OK   LoRaHAM Pi Control console at http://{host}:{port}/")
        print("     Loopback-only. Press Ctrl-C to stop.")
        if _waitress_serve is not None:
            _waitress_serve(app, host=host, port=port, threads=8, ident="lhpc")
        else:
            print("WARN waitress not installed — using the Flask dev server (local use only).\n"
                  "     For the systemd service, install 'waitress' in the venv "
                  "(see docs/deployment.md).")
            app.run(host=host, port=port, debug=False, use_reloader=False, threaded=True)
        return 0
    finally:
        _lock_cm.__exit__(None, None, None)
