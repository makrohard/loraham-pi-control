"""A Stored-networks action result is addressed by its connection, never by its place in the list: after forgetting
network A the list is [B], and A's result must not show up in B's row (a position-numbered slot did that)."""
from unittest.mock import patch

from htmlq import parse

from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.service_base import ActionResult
from lhpc.core.services import ControllerService


def _net(uuid, name):
    return {"uuid": uuid, "name": name, "type": "802-11-wireless", "autoconnect": False, "priority": "0"}


def _view(stored):
    return {"home": True, "silent": False, "authorized": True, "mode": "ap", "active": {}, "stored": list(stored),
            "hostname": "zero2w-ref", "outcome": {}, "scan": [], "pending": False}


def _row(body, name):
    """The text of the list entry of stored network `name`, with its own result, if any."""
    doc = parse(body)
    return next(e.text for e in doc.find("li") if [n for n in doc.within(e).find("strong") if n.text == name])


def _slot(body, label):
    return parse(body).find("button", name="_slot", **{"aria-label": label})[0]["value"]


def _client(web, tmp_path, state):
    (tmp_path / "config" / "stacks").mkdir(parents=True, exist_ok=True)
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    return web(service_factory=lambda: svc)


def test_forgetting_a_network_never_puts_its_result_under_the_next_one(web, csrf, tmp_path):
    state = [_net("aaaa-1111", "NetA"), _net("bbbb-2222", "NetB")]

    def forget(self, uuid, ask=False, warned=None):
        gone = next(c for c in state if c["uuid"] == uuid)
        state.remove(gone)
        return ActionResult(True, f"Forgot {gone['name']}")
    c = _client(web, tmp_path, state)
    with patch.object(ControllerService, "network_view", lambda self: _view(state)), \
            patch.object(ControllerService, "_ap_profile", lambda self: "lhpc-ap"), \
            patch.object(ControllerService, "network_forget", forget):
        page = c.get("/stacks").get_data(as_text=True)
        r = c.post("/network/forget", data={"_csrf": csrf(c), "uuid": "aaaa-1111",
                                             "_slot": _slot(page, "Forget NetA")}, follow_redirects=True)
        body = r.get_data(as_text=True)
    doc = parse(body)
    stored = next(doc.within(s) for s in doc.find("section") if doc.within(s).find("h3")[0].text == "Known networks")
    before, said, _after = stored.text.partition("Forgot NetA")
    assert said and stored.find("ul")[0].text in before            # under the list, not in it or above it
    assert "Forgot NetA" not in _row(body, "NetB")                 # never under the network that took its place


def test_a_kept_networks_result_stays_under_its_own_row(web, csrf, tmp_path):
    # Auto-join reorders nothing here, but the slot must still name the connection: NetB's result under NetB only
    state = [_net("aaaa-1111", "NetA"), _net("bbbb-2222", "NetB")]

    def autojoin(self, uuid, on, ask=False):
        net = next(c for c in state if c["uuid"] == uuid)
        net["autoconnect"] = on
        return ActionResult(True, f"Auto-join of {net['name']} is on")
    c = _client(web, tmp_path, state)
    with patch.object(ControllerService, "network_view", lambda self: _view(state)), \
            patch.object(ControllerService, "_ap_profile", lambda self: "lhpc-ap"), \
            patch.object(ControllerService, "network_autojoin", autojoin):
        page = c.get("/stacks").get_data(as_text=True)
        r = c.post("/network/autojoin", data={"_csrf": csrf(c), "uuid": "bbbb-2222", "on": "1",
                                             "_slot": _slot(page, "Auto-join NetB on")}, follow_redirects=True)
        body = r.get_data(as_text=True)
    assert "Auto-join of NetB is on" in _row(body, "NetB") and "is on" not in _row(body, "NetA")


def test_a_scanned_networks_join_slot_names_the_network_not_its_place(web, tmp_path):
    # the scan list changes between scans; a result addressed to the Join of "Other" stays with "Other"
    def join_slots(scan):
        view = {**_view([]), "mode": "client", "active": {"uuid": "U1", "name": "HomeNet", "address": "10.0.0.2/24"},
                "scan": scan}
        with patch.object(ControllerService, "network_view", lambda self: dict(view)), \
                patch.object(ControllerService, "_ap_profile", lambda self: "lhpc-ap"):
            doc = parse(c.get("/stacks").get_data(as_text=True))
        forms = [doc.within(f) for f in doc.find("form") if doc.within(f).find("input", name="ssid", type="hidden")]
        return [(f.find("input", name="ssid")[0]["value"], f.find("button", name="_slot")[0]["value"]) for f in forms]
    c = _client(web, tmp_path, [])
    first = dict(join_slots([{"ssid": "Cafe", "signal": 70, "security": "WPA2"},
                             {"ssid": "Other", "signal": 60, "security": "WPA2"}]))
    later = dict(join_slots([{"ssid": "Other", "signal": 61, "security": "WPA2"}]))
    assert len(first) == 2 and first["Other"] == later["Other"] and first["Cafe"] != first["Other"], (first, later)


def test_network_page_addresses_use_the_configured_scheme_and_port(web, tmp_path):
    # red on f291e888b: the Current line and the .local address said https://, the phone-friendly ones
    # https://...:8443
    from lhpc.core import config as _config
    c = _client(web, tmp_path, [])
    _config.save_webserver_config(Paths(runtime_root=tmp_path), scheme="http", port=9443, access_mode="no-auth",
                                  bind="0.0.0.0", remote_exposed=True, allowed_cidrs=["192.168.1.0/24"])
    for fqdn, want in (("zero2w-ref.home.lan", ["http://zero2w-ref.local:9443", "http://zero2w-ref.home.lan:9443"]),
                       ("", ["http://zero2w-ref.local:9443", "http://192.168.1.7:9443", "http://zero2w-ref.local:9443"])):
        view = dict(_view([]), mode="client", active={"name": "HomeNet", "address": "192.168.1.7/24"},
                    outcome={"uuid": "aaaa-1111", "ok": True, "ssid": "HomeNet", "address": "192.168.1.7/24",
                             "fqdn": fqdn, "console": "off"})
        with patch.object(ControllerService, "network_view", lambda self, v=view: v), \
                patch.object(ControllerService, "_ap_profile", lambda self: "lhpc-ap"):
            body = c.get("/stacks").get_data(as_text=True)
        doc = parse(body)
        seg = doc.within(doc.by_id("controller-network"))
        shown = [" ".join(c.text.split()) for c in seg.find("code") if "://" in c.text]
        assert shown == want, shown                # the Current line + the last join's address(es)
