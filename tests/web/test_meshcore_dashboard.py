"""The openHop repeater dashboard as the MeshCore stack's SECOND proxied page:
`meshcore` stays the MeshCore Web UI with every saved `meshcore_*` proxy setting, the dashboard is
`meshcore-meshcore-node`, and LHPC's proxy refuses every dashboard route that would mutate the
repeater's configuration (the deny list is source-derived from the pinned upstream)."""
from __future__ import annotations

import htmlq
from lhpc.core import webserver as ws
from lhpc.core.config import save_stackweb_config
from lhpc.core.manifest import load_manifest
from lhpc.core.model import web_pages
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService
from lhpc.core.webserver import StackWebProxy

def _web_upstream(svc, page_id):
    p = svc.web_page(page_id)
    return (p.address, p.scheme) if p is not None else None


def _web_deny(svc, page_id):
    p = svc.web_page(page_id)
    return tuple(p.deny_paths) if p is not None else ()


def _svc(tmp_path, mode="chat+repeater"):
    (tmp_path / "config" / "stacks").mkdir(parents=True, exist_ok=True)
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    if mode != "chat":
        r = svc.save_config("meshcore", {"file_mode": mode, "file_repeater_name": "Relay"})
        assert r.ok, (r.summary, r.details)
        svc._invalidate_config()
    return svc


def test_the_web_ui_keeps_the_stack_id_and_the_dashboard_is_the_second_page():
    # AUDITOR P1: adding meshcore-node:8000 must NOT make it the primary `meshcore` page.
    st = {s.id: s for s in load_manifest()}["meshcore"]
    pages = web_pages(st)
    assert [(p.page_id, p.component_id, p.address) for p in pages] == [
        ("meshcore", "meshcore-webui", "127.0.0.1:8788"),
        ("meshcore-meshcore-node", "meshcore-node", "127.0.0.1:8000")]
    assert pages[0].primary and not pages[1].primary
    # the node carries the stack's own name, so the page is named by what it IS
    assert pages[1].name == "openHop repeater dashboard"
    assert pages[1].label == "MeshCore (OpenHop) · openHop repeater dashboard"
    # the other stacks are untouched by the main-last rule
    for sid in ("graywolf", "meshtastic", "meshcom"):
        assert [p.page_id for p in web_pages({s.id: s for s in load_manifest()}[sid])] == [sid]


def test_saved_meshcore_proxy_settings_still_govern_the_web_ui(tmp_path):
    svc = _svc(tmp_path)
    # K4b: meshcore is 868's, so its pages are meshcore@r2's, proxied to r2's ports (base + 133)
    save_stackweb_config(svc._paths, "meshcore@r2", mode="lan", port=8460,
                         allowed_cidrs=["192.168.178.0/24"])
    svc._invalidate_config()
    v = svc.stack_web_view("meshcore@r2")
    assert v["upstream_address"] == "127.0.0.1:8921" and v["cfg"].port == 8460
    d = svc.stack_web_view("meshcore-meshcore-node@r2")
    assert d["upstream_address"] == "127.0.0.1:8133" and not d["cfg"].enabled
    # Positions: primary pages first in stack order, then the non-primary ones. The literals are
    # a SNAPSHOT on purpose — deriving them from `_page_positions()` would assert the
    # implementation against itself and stop this catching an accidental reordering, which
    # silently moves an operator's saved [stackweb] policy from one page to another.
    # reticulum joined as a primary page (MeshChat). K4b: radio by radio, r1's three pages, then r2's, the node's
    # (non-primary) last; Reticulum runs on 868 only, so its page is r2's. B1b: the walk order no longer decides a port; the dashboard's is its kind's (k = 5) on r2,
    # 8444 + 5 + 133 = 8582, on the default list (r1 433, r2 868).
    assert svc._page_positions() == ["graywolf@r1", "meshcom@r1", "meshtastic@r1", "graywolf@r2",
                                     "meshcore@r2", "meshtastic@r2", "reticulum@r2", "meshcore-meshcore-node@r2"]
    assert svc.stack_web_view("meshcore-meshcore-node@r2")["suggested_port"] == 8582
    assert svc.stack_web_eligible() == ["graywolf@r1", "graywolf@r2", "meshtastic@r1", "meshtastic@r2", "meshcom@r1",
                                        "meshcore@r2", "meshcore-meshcore-node@r2", "reticulum@r2"]


def test_the_dashboard_login_is_lhpcs_minted_password_on_the_node(tmp_path):
    svc = _svc(tmp_path)
    creds = svc.ui_credentials("meshcore", "meshcore-node")
    assert creds["user"] == "admin" and creds["path"].endswith("openhop_repeater_admin.txt")
    assert "LHPC mints this password" in creds["note"]          # not graywolf's contract
    assert svc.ui_credentials("meshcore", "meshcore-webui") == {}
    assert [c["component_id"] for c in svc.ui_credentials_list("meshcore")] == ["meshcore-node"]
    assert "signs in on every start" in svc.ui_credentials("graywolf")["note"]


def test_the_dashboard_page_exists_in_every_mode_and_says_when_it_is_served(tmp_path, monkeypatch):
    """User decision (2026-09-04): both pages always — like every stack's page exists while the
    stack is stopped — so the proxy is configured BEFORE the mode is switched and a saved policy
    is never hidden. The panel says when the upstream is not served in the saved mode; the
    Password section says when the admin password is not minted yet."""
    svc = _svc(tmp_path, mode="chat")
    assert [p.page_id for p in svc.stack_web_pages("meshcore")] == ["meshcore@r2", "meshcore-meshcore-node@r2"]
    assert "meshcore-meshcore-node@r2" in svc.stack_web_eligible()
    dash, webui = svc.web_page("meshcore-meshcore-node@r2"), svc.web_page("meshcore@r2")
    assert "Not served in the current mode (chat)" in svc.page_mode_note(dash)
    assert "chat+repeater and repeater" in svc.page_mode_note(dash)
    assert svc.page_mode_note(webui) == ""
    assert svc.page_mode_note(svc.web_page("graywolf@r1")) == ""
    creds = svc.ui_credentials_list("meshcore")
    assert [c["component_id"] for c in creds] == ["meshcore-node"] and creds[0]["exists"] is False
    r = svc.stack_web_configure("meshcore-meshcore-node@r2", port=8448)   # configurable in chat
    assert r.ok, (r.summary, r.details)
    assert svc.stack_web_view("meshcore-meshcore-node@r2")["mode_note"]
    # the Dashboard row (rendered once the main component runs) carries the same note instead
    # of "listener absent — check its logs or restart it"
    from lhpc.core.model import RunState
    snap = svc.build_snapshot()
    for ss in snap.stacks:
        if ss.stack.id == "meshcore":
            ss.components["meshcore-node"].run_state = RunState.RUNNING
    monkeypatch.setattr(type(svc), "build_snapshot", lambda self, *a, **k: snap)
    row = next(w for w in svc.dashboard_webservers() if w.get("pid") == "meshcore-meshcore-node@r2")
    assert "Not served in the current mode (chat)" in row["mode_note"]
    assert "Settings (Mode)" in row["mode_note"] and "chat+repeater and repeater" in row["mode_note"]
    # the other way round: in repeater-only the WEB UI's upstream is the one not served
    r = svc.save_config("meshcore", {"file_mode": "repeater", "file_repeater_name": "Relay"})
    assert r.ok
    svc._invalidate_config()
    assert svc.page_mode_note(dash) == ""
    assert "chat and chat+repeater" in svc.page_mode_note(webui)


def test_the_deny_regex_refuses_spelling_variants_and_sub_paths():
    import re
    rx = re.compile(ws.deny_location_regex("/api/set_mode"))
    for hit in ("/api/set_mode", "/api/set_mode/", "/api/set-mode", "/api/set.mode",
                "/api/set_mode/extra", "/api/set-mode/x/y"):
        assert rx.search(hit), hit
    for miss in ("/api/set_modes", "/api/stats", "/apix/set_mode", "/api/set_mode_x"):
        assert not rx.search(miss), miss
    rx2 = re.compile(ws.deny_location_regex("/api/config_export"))
    assert rx2.search("/api/config_export/true")                 # positional-arg bypass
    rx3 = re.compile(ws.deny_location_regex("/ws/companion_frame/"))
    assert rx3.search("/ws/companion_frame/anything")


def test_repeater_dashboard_proxy_denies_only_the_hard_reason_routes(tmp_path):
    """Issue #5: openHop's own file holds every setting LHPC does not own, so the dashboard keeps
    upstream's routes (LHPC's values are guarded in the host). Exactly the hard-reason routes stay
    denied: the setup wizard, CAD, OTA, the chat node's name and position. This guard fails if a
    manifest edit drops one of them, or denies a route the user must keep."""
    svc = _svc(tmp_path)
    required = {
        "/api/setup_wizard", "/api/save_cad_settings", "/api/cad_calibration_start",
        "/api/cad_calibration_stop", "/api/cad_manual_check", "/api/update/install",
        "/api/update/check", "/api/update/set_channel", "/api/companion/set_advert_name",
        "/api/companion/set_advert_location",
    }
    deny = set(_web_deny(svc, "meshcore-meshcore-node@r2"))
    assert deny == required
    users = {"/api/default_region", "/api/unscoped_flood_policy", "/api/policy", "/api/policy_groups",
             "/api/policy_group_entries", "/api/transport_keys", "/api/transport_key",
             "/api/update_advert_rate_limit_config", "/api/update_mqtt_config",
             "/api/update_radio_config", "/api/cli", "/api/identities", "/api/identity",
             "/api/create_identity", "/api/update_identity", "/api/delete_identity",
             "/api/config_import", "/api/config_export", "/api/set_mode",
             "/api/update_duty_cycle_config", "/api/set_duty_cycle", "/auth/change_password",
             "/api/identity_export", "/api/generate_vanity_key", "/api/update_web_config",
             "/api/auth/tokens", "/api/restart_service", "/ws/companion_frame",
             "/api/sensors_config_update", "/api/plugins/install", "/api/stats", "/auth/login"}
    assert not (users & deny), sorted(users & deny)
    # and the MeshCore Web UI's own list is untouched by the sibling page
    assert "/api/device/reset" in _web_deny(svc, "meshcore@r2")
    up = _web_upstream(svc, "meshcore-meshcore-node@r2")

    class _SWC:
        stack_id = "meshcore-meshcore-node@r2"; enabled = True; remote = False; allowed_cidrs = []
        scheme = "https"; port = 8448; access_mode = "auth-everywhere"

    out = ws.render_nginx_config(
        svc._paths, svc.config().webserver,
        [StackWebProxy(_SWC(), up[0], up[1], _web_deny(svc, "meshcore-meshcore-node@r2"), True)])
    for p in required:
        # never 403 (it logs the dashboard user out): 200 with openHop's own error shape
        assert (f"location ~ {ws.deny_location_regex(p)} {{ default_type application/json; "
                f"return 200 '{ws.DENY_NOTICE_BODY}'; }}") in out, p
    assert not [ln for ln in out.splitlines() if "location ~" in ln and "return 403" in ln]
    stack_block = out.split("# meshcore-meshcore-node@r2 web UI")[1]
    # Deny rules must never be exact-match — `location = /api/x` is bypassed by a trailing slash or
    # any suffix, so they are emitted as regexes. Assert that PER DENY PATH rather than banning
    # `location = ` outright: the block legitimately carries exactly one exact-match location, the
    # internal branded 502/503/504 page, which is not a deny rule and is not reachable as a URL.
    for p in required:
        assert f"location = {p}" not in stack_block, p
    assert [ln.strip() for ln in stack_block.splitlines()
            if ln.strip().startswith("location = ")] == ["location = /_lhpc_updating.html {"]
    assert "upstream lhpc_ui_meshcore_meshcore_node_r2 {" in out


def test_the_repeater_password_is_shown_when_minted_and_malformed_is_said(tmp_path):
    from lhpc.core import meshcore_identity as _mci
    svc = _svc(tmp_path)
    creds = svc.ui_credentials("meshcore", "meshcore-node")
    assert creds["exists"] is False and creds["value"] is None      # not minted yet (chat)
    f = tmp_path / "config" / "secrets" / "r2" / _mci.REPEATER_ADMIN_FILENAME     # K6: meshcore@r2's own
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("short\n"); f.chmod(0o600)
    creds = svc.ui_credentials("meshcore", "meshcore-node")
    assert creds["value"] is None and "no usable password" in creds["reason"]   # openHop's shape rule
    good = "A" * 24
    f.write_text(good + "\n")
    creds = svc.ui_credentials("meshcore", "meshcore-node")
    assert creds["value"] == good and creds["edit_command"] == f"nano {f}"


def test_the_console_opens_the_proxied_dashboard_logged_in(tmp_path, web):
    """The link shows on the dashboard's panel only, and only while the page is proxied; it leads to the live port at
    the console's host with a ticket behind the `#`."""
    from lhpc.core import meshcore_identity as mi
    from lhpc.core.probes.backends import Listener
    svc = _svc(tmp_path)
    mi.ensure_password(svc._paths, mi.REPEATER_JWT_FILENAME, "r2")
    dash = "meshcore-meshcore-node@r2"
    for page, port in ((dash, 8582), ("meshcore@r2", 8460)):
        save_stackweb_config(svc._paths, page, mode="lan", port=port, allowed_cidrs=["192.168.178.0/24"])
    svc._invalidate_config()
    client = web(service_factory=lambda: svc)
    url = f"/stacks/openhop-login/{dash}"
    assert client.get(url).status_code == 404                        # nothing listens

    def links():                                                     # of the dashboard's panel, by their text
        r = client.get("/stacks/meshcore/body")
        assert r.status_code == 200
        return [(a.text.split(" https")[0], a["href"]) for a in htmlq.parse(r.get_data(as_text=True)).find("a", class_="wsurl")
                if a["href"] in ("https://localhost:8582", "https://localhost:8460") or "openhop-login" in a["href"]]
    plain = [("Open", "https://localhost:8460"), ("Open", "https://localhost:8582")]
    assert sorted(links()) == plain
    svc._system = FakeSystem(listeners=[Listener("ipv4", "127.0.0.1", 8133, 9), Listener("ipv4", "127.0.0.1", 8921, 9),
                                        Listener("ipv4", "0.0.0.0", 8582, 9), Listener("ipv4", "0.0.0.0", 8460, 9)]).system
    r = client.get(url)
    address, _, ticket = r.headers["Location"].partition("#")
    assert (r.status_code, address) == (303, "https://localhost:8582/lhpc/login")
    assert len(ticket.split(".")) == 3
    assert client.get("/stacks/openhop-login/meshcore@r2").status_code == 404
    assert client.get("/stacks/openhop-login/nope").status_code == 404
    assert sorted(links()) == [*plain, ("Open it logged in", url)]
    secret = mi.secret_path(svc._paths, mi.REPEATER_JWT_FILENAME, "r2")
    for broken in (lambda: secret.write_text("short"), secret.unlink):     # unusable, then missing: said, not sent to a login that fails
        broken()
        r = client.get(url)
        said = r.get_data(as_text=True)
        assert (r.status_code, r.headers.get("Location")) == (503, None) and "signing secret" in said
        assert str(secret) in said                                   # a restart alone never replaces an unusable file
