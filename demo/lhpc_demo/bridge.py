"""The browser bridge. Holds ONE persistent app + test client (so the Flask session cookie
and CSRF token survive across navigations), exposes handle() for the JS layer to call per
navigation/form submit, and (de)serializes the simulated state for localStorage."""
from __future__ import annotations

import json
import re
import shutil

from . import network_sim
from .app import build_app

# Bump when the saved-state meaning changes so returning visitors with an older save get
# the current default (e.g. the all-installed box) instead of a stale layout.
_STATE_SCHEMA = 2

_svc = None
_client = None


def _step(name: str, call, *args, **kwargs) -> list[str]:
    """One step of the set-up. A failed one does not stop the demo: its line tells the visitor what is missing."""
    try:
        result = call(*args, **kwargs)
    except Exception as e:
        return [f"{name}: {e}"]
    return [] if getattr(result, "ok", True) else [f"{name}: {result.summary}"]


def _seed(svc) -> str:
    """Present a CONFIGURED box: a radio board, the identities below, the firewall and the web server, so the dashboard
    shows a set-up station every stack can start on, instead of first-run prompts. "ok", or the failed steps."""
    return "; ".join([
        *_step("radio board", svc.set_hardware_setup, "loraham"),
        *_seed_identities(svc),
        # The access point's firewall rules, as on a box with the lhpc-ap profile.
        *(_step("firewall", svc.firewall_configure, ap_enabled=True, ap_interface="wlan0", ap_cidr="10.42.0.0/24")
          if svc.network_supported() else []),
        # Opened at home, with the client certificate: the console and two stack pages.
        *_step("console", svc.webserver_expose, [network_sim.HOME], confirm=True),
        *(line for page, port in (("reticulum@r2", 8451), ("meshcore-meshcore-node@r2", 8452)) if svc.web_page(page)
          for line in _step(page, svc.stack_web_configure, page, mode="lan", port=port, cidrs=[network_sim.HOME], confirm=True)),
        *_step("certificates", svc.webserver_init),         # the CAs and the server's, as a box's first start makes them
        *_step("web server", svc.webserver_start_service)]) or "ok"


def _seed_identities(svc) -> list[str]:
    """A callsign, and the node names Meshtastic and MeshCore require (they never inherit the
    callsign): what the start's identity gate asks for. Returns the steps that failed."""
    from lhpc.core import known_bands
    from lhpc.core.config import save_operator_config
    failed = _step("callsign", save_operator_config, svc.paths, "DL0DEM")
    if not svc.radio_bands():      # a node name is a radio's own setting: the failed radio board says it already
        return failed
    for stack, values, bands in (("meshtastic", {"node_name": "LHPC Demo", "node_short": "DEMO"},
                                  known_bands.ALL),
                                 ("meshcore", {"file_node_name": "lhpc-demo"}, ("",))):
        for band in bands:
            failed += _step(f"{stack} node name", svc.save_config_bundle, stack, values=values, band=band)
    return failed


def boot(state_json: str = "") -> str:
    """Start the app on a set-up box. "ok", or what could not be set up: the page shows it (boot.js)."""
    global _svc, _client  # noqa: PLW0603  (module-level singletons for the browser session)
    import os
    root = os.environ.setdefault("LHPC_RUNTIME_ROOT", "/tmp/lhpcroot")      # a test names its own
    os.makedirs(root, exist_ok=True)
    os.environ.setdefault("LHPC_SYSTEM_PROVIDER", "lhpc_demo.provider:build")
    app, _svc = build_app()
    _client = app.test_client()
    # Restore ONLY a current-schema save. A save with a missing or other _schema is discarded,
    # so the visitor gets the current default instead of a stale state.
    restored = None
    if state_json:
        try:
            parsed = json.loads(state_json)
            if (isinstance(parsed, dict) and parsed.get("_schema") == _STATE_SCHEMA
                    and isinstance(parsed.get("stacks"), dict)):
                restored = parsed["stacks"]
                if parsed.get("box") in list(network_sim.BOXES):
                    _svc._nm.reset(parsed["box"])
        except ValueError:
            restored = None
    seeded = _seed(_svc)
    if restored is not None:
        _svc._demo = restored           # returning visitor's saved (current-schema) state
        _svc._write_logs()              # its running instances' logs, as their starts wrote them
    else:
        _svc.seed_all_installed()       # fresh or stale-schema: a fully installed, not-running box
    return seeded


# The one browser cookie the app reads that the page writes itself: stacks_state.js remembers the open Apps rows in it
# (app.py reads it to render them open). The client's own jar (Flask's signed cookie with the CSRF token) is never
# touched otherwise.
_OPEN_COOKIE = "lhpc_open"


_NO_FILES = "The demo hands out no files; on a box this link downloads one."
_NO_OPENHOP = "The demo runs no openHop; on a box this link opens its dashboard logged in."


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
        return json.dumps({"status": 200, "ctype": "text/html; charset=utf-8",
                           "body": f"<p>{_NO_FILES}</p><p><a href='/'>Back to Home</a></p>"})
    if resp.status_code == 503 and path.startswith("/stacks/openhop-login/"):     # a start in the demo makes no login secret
        return json.dumps({"status": 200, "ctype": "text/html; charset=utf-8",
                           "body": f"<p>{_NO_OPENHOP}</p><p><a href='/'>Back to Home</a></p>"})
    # A renewed certificate's page holds the file itself, in its link.
    return json.dumps({"status": resp.status_code, "ctype": ctype,
                       "body": re.sub(r'<a [^>]*href="data:[^>]*>.*?</a>', _NO_FILES, resp.get_data(as_text=True),
                                      flags=re.DOTALL)})


def dump_state() -> str:
    return json.dumps({"_schema": _STATE_SCHEMA, "stacks": getattr(_svc, "_demo", {}), "box": _svc._nm.box})


def boxes() -> str:
    """The boxes of the demo bar's choice, and the one that is shown."""
    return json.dumps({"boxes": {name: b["label"] for name, b in network_sim.BOXES.items()}, "box": _svc._nm.box})


def set_box(name: str) -> str:
    """Another box, as it is first seen; its stacks stay as the visitor left them. Answers as `boot`."""
    state = {**json.loads(dump_state()), "box": str(name)}
    shutil.rmtree(_svc.paths.runtime_root)
    return boot(json.dumps(state))


def reset_state() -> str:
    """The box a first visit sees: every file the session left (settings, certificates) goes, and the box boots again."""
    shutil.rmtree(_svc.paths.runtime_root)
    return boot()
