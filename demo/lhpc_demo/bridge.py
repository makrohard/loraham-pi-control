"""The browser bridge. Holds ONE persistent app + test client (so the Flask session cookie
and CSRF token survive across navigations), exposes handle() for the JS layer to call per
navigation/form submit, and (de)serializes the simulated state for localStorage."""
from __future__ import annotations

import json

from .app import build_app

# Bump when the saved-state meaning changes so returning visitors with an older save get
# the current default (e.g. the all-installed box) instead of a stale layout.
_STATE_SCHEMA = 2

_svc = None
_client = None


def _seed(svc) -> None:
    """Present a CONFIGURED box: a radio board, the identities below, the firewall and the web server, so the dashboard
    shows a set-up station every stack can start on, instead of first-run prompts."""
    try:
        svc.set_hardware_setup("loraham")
    except Exception:
        pass
    _seed_identities(svc)
    # The access point's firewall rules, as on a box with the lhpc-ap profile.
    svc.firewall_configure(ap_enabled=True, ap_interface="wlan0", ap_cidr="10.42.0.0/24")
    svc.webserver_init()                # the CAs and the server certificate, as a box's first start makes them
    svc.webserver_start_service()


def _seed_identities(svc) -> None:
    """A callsign, and the node names Meshtastic and MeshCore require (they never inherit the
    callsign): what the start's identity gate asks for. Non-fatal."""
    try:
        from lhpc.core.config import save_operator_config
        save_operator_config(svc.paths, "DL0DEM")
    except Exception:
        pass
    from lhpc.core import known_bands
    for stack, values, bands in (("meshtastic", {"node_name": "LHPC Demo", "node_short": "DEMO"},
                                  known_bands.ALL),
                                 ("meshcore", {"file_node_name": "lhpc-demo"}, ("",))):
        for band in bands:
            try:
                svc.save_config_bundle(stack, values=values, band=band)
            except Exception:
                pass


def boot(state_json: str = "") -> str:
    global _svc, _client  # noqa: PLW0603  (module-level singletons for the browser session)
    import os
    root = os.environ.setdefault("LHPC_RUNTIME_ROOT", "/tmp/lhpcroot")      # a test names its own
    os.makedirs(root, exist_ok=True)
    # A stable simulated boot id clears the "boot identity unavailable" warning (lhpc reads
    # LHPC_BOOT_ID_FILE when set — the documented sandbox override).
    bid = os.path.join(root, "boot_id")
    if not os.path.exists(bid):
        with open(bid, "w") as fh:
            fh.write("00000000-0000-4000-8000-0000000000d1\n")
    os.environ["LHPC_BOOT_ID_FILE"] = bid
    os.environ.setdefault("LHPC_SYSTEM_PROVIDER", "lhpc_demo.provider:build")
    app, _svc = build_app()
    _client = app.test_client()
    _seed(_svc)
    # Restore ONLY a current-schema save. A save with a missing or other _schema is discarded,
    # so the visitor gets the current default instead of a stale state.
    restored = None
    if state_json:
        try:
            parsed = json.loads(state_json)
            if (isinstance(parsed, dict) and parsed.get("_schema") == _STATE_SCHEMA
                    and isinstance(parsed.get("stacks"), dict)):
                restored = parsed["stacks"]
        except ValueError:
            restored = None
    if restored is not None:
        _svc._demo = restored           # returning visitor's saved (current-schema) state
        _svc._write_logs()              # its running instances' logs, as their starts wrote them
    else:
        _svc.seed_all_installed()       # fresh or stale-schema: a fully installed, not-running box
    return "ok"


# The one browser cookie the app reads that the page writes itself: stacks_state.js remembers the open Apps rows in it
# (app.py reads it to render them open). The client's own jar (Flask's signed cookie with the CSRF token) is never
# touched otherwise.
_OPEN_COOKIE = "lhpc_open"


def handle(method: str, path: str, form_json: str = "", cookies: str = "") -> str:
    """Route one request through the real app's test client and return {status,ctype,body}. `cookies`: the page's
    document.cookie; only `lhpc_open` is taken from it (set while it holds one, else deleted)."""
    pairs = (c.strip().partition("=") for c in str(cookies or "").split(";"))
    val = next((v for k, _eq, v in pairs if k == _OPEN_COOKIE), None)
    if val is None:
        _client.delete_cookie(_OPEN_COOKIE)
    else:
        _client.set_cookie(_OPEN_COOKIE, val)
    data = None
    if form_json:
        try:
            data = json.loads(form_json)
        except ValueError:
            data = None
    m = str(method).upper()
    resp = (_client.post(path, data=data, follow_redirects=True) if m == "POST"
            else _client.get(path, follow_redirects=True))
    ctype = resp.headers.get("Content-Type", "")
    if resp.headers.get("Content-Disposition", "").startswith("attachment"):      # a file, perhaps binary: no page to show
        return json.dumps({"status": 200, "ctype": "text/html; charset=utf-8", "body": (
            "<p>The demo hands out no files; on a box this link downloads one.</p><p><a href='/'>Back to Home</a></p>")})
    return json.dumps({"status": resp.status_code, "ctype": ctype,
                       "body": resp.get_data(as_text=True)})


def dump_state() -> str:
    return json.dumps({"_schema": _STATE_SCHEMA, "stacks": getattr(_svc, "_demo", {})})


def reset_state() -> str:
    if _svc is not None:
        _svc._demo = {}
        # Settings the session saved land in the (Pyodide) FS via the real config APIs, so a
        # reset must clear them too (local.toml: the web server, the firewall, the callsign),
        # not just the in-memory model. The boot seed then sets the box up again.
        try:
            for f in [_svc.paths.under("config", "local.toml"), *_svc.paths.under("config", "stacks").glob("*.toml")]:
                try:
                    f.unlink()
                except OSError:
                    pass
        except OSError:
            pass
        _svc._invalidate_config()
        _svc.reset_network()
        _seed(_svc)
        _svc.seed_all_installed()       # Reset -> the clean fully-installed baseline
    return "ok"
