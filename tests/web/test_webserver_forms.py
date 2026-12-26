"""The console's own webserver form (LHPC Webserver) and each stack page's proxy form (Settings) open on the saved
settings, so Apply as opened keeps them; the web server button of Firewall › Apply & commands applies them. The common
form (Web Proxies All Stacks) is in test_stackweb.py."""
from __future__ import annotations

import pytest

import radios_fixture
from htmlq import parse
from lhpc.core import config as cfgmod
from lhpc.core import firewall_auto, radios, webserver
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.service_base import ActionResult
from lhpc.core.services import ControllerService

FOUR = (*radios_fixture.RADIOS, radios.Radio("r3", "stick 433", "ch341-rfm98pw-433", "433", usb_serial="CHE1W433"),
        radios.Radio("r4", "stick 868", "meshstick-1262", "868", usb_serial="MSTICK01"))
PHRASE = {"confirm_phrase": "enable-remote-danger"}
CONSOLE = "/stacks/controller/menu/webserver-row--lhpc-webgui"
LAN = {"mode": "lan", "scheme": "https", "access_mode": "auth-everywhere", "allowed_cidrs": ["192.168.7.0/24", "10.1.0.0/16"]}
# What the pages have saved, in turn; the first one's proxy is switched off (port 0).
POLICIES = (LAN, LAN, {"mode": "public", "scheme": "http", "access_mode": "no-auth", "allowed_cidrs": ["0.0.0.0/0"]},
            {**LAN, "mode": "local"})


@pytest.fixture
def box(tmp_path, web, monkeypatch):
    """(client, service, the runs of nginx's Apply) on a box with four radios."""
    radios_fixture.write(tmp_path, FOUR)
    svc, applies = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path)), []
    monkeypatch.setattr(webserver, "local_ip", lambda: "192.168.7.5")      # an exposed console's certificate names it
    monkeypatch.setattr(ControllerService, "webserver_apply",
                        lambda self, *a, **k: applies.append(1) or ActionResult(True, "applied"))
    return web(service_factory=lambda: svc), svc, applies


def _opened(client, url, action):
    """The fields a browser sends for the form as it opened."""
    r = client.get(url)
    assert r.status_code == 200, url
    doc = parse(r.get_data(as_text=True))
    form = doc.within(next(f for f in doc.find("form") if f["action"] == action))
    names = [c["name"] for tag in ("input", "select") for c in form.find(tag) if c["name"] and c["type"] != "checkbox"]
    return {n: form.field_default(n) or "" for n in names}


def _saved(svc):
    svc._invalidate_config()
    return svc.config().stackweb


def _shown(policy):
    """The policy as its form's fields."""
    return {**{k: str(v) for k, v in policy.items() if k != "allowed_cidrs"}, "cidrs": ",".join(policy["allowed_cidrs"])}


def _applied_as_opened(client, applies, url, action):
    """The fields the form opened with; it was then sent unchanged, with the phrase, and accepted."""
    opened, before = _opened(client, url, action), len(applies)
    assert client.post(action, data={**opened, **PHRASE}).status_code == 302 and len(applies) == before + 1
    return opened


@pytest.mark.parametrize("scheme", ["https", "http"])
def test_the_monitor_names_the_address_with_the_saved_scheme(box, scheme):
    client, svc, _applies = box
    cfgmod.save_webserver_config(svc._paths, scheme=scheme, access_mode="no-auth")
    svc._invalidate_config()
    doc = parse(client.get("/stacks/controller/menu/webserver-row--monitor").get_data(as_text=True))
    line = next(li.text for li in doc.within(doc.by_id("webserver-row--monitor")).find("li") if "Local IP" in li.text)
    assert f" {scheme}://192.168.7.5:8443/" in line and "desired" in line        # saved: nginx may still run another one


def test_every_page_of_every_stack_opens_on_its_saved_proxy_and_apply_keeps_it(box):
    """Red before for a page switched off: it opened with the default port, and Apply switched it on."""
    client, svc, applies = box
    pages = svc.web_pages()
    assert {p.page_id.partition("@")[2] for p in pages} == {r.id for r in FOUR} and len({p.stack_id for p in pages}) == 5
    saved = {p.page_id: {**POLICIES[n % len(POLICIES)], "port": 9100 + n if n % len(POLICIES) else 0}
             for n, p in enumerate(pages)}
    for page_id, policy in saved.items():
        cfgmod.save_stackweb_config(svc._paths, page_id, **policy)
    before = dict(_saved(svc))
    for page in pages:
        opened = _applied_as_opened(client, applies, f"/stacks/{page.stack_id}/menu/stack-webserver-{page.page_id}--settings",
                                    f"/stacks/{page.stack_id}/webserver")
        want = {**_shown(saved[page.page_id]), "page": page.page_id}
        assert {k: opened[k] for k in want} == want
        assert _saved(svc) == before, page.page_id


def test_a_page_never_saved_opens_with_its_default_port(box):
    client, svc, applies = box
    url = "/stacks/meshtastic/menu/stack-webserver-meshtastic@r4--settings"
    assert _saved(svc) == {}
    default = svc.stack_web_view("meshtastic@r4")["suggested_port"]
    opened = _applied_as_opened(client, applies, url, "/stacks/meshtastic/webserver")
    assert default and opened["port"] == str(default) and opened["mode"] == "local"
    assert _saved(svc)["meshtastic@r4"].port == default


@pytest.mark.parametrize("saved", [
    {"bind": "0.0.0.0", "port": 9443, "scheme": "https", "access_mode": "auth-everywhere", "remote_exposed": True,
     "allowed_cidrs": ["192.168.7.0/24", "10.1.0.0/16"], "dns_sans": ["pi.local", "box.lan"], "ip_sans": ["192.168.7.5"]},
    {"bind": "0.0.0.0", "port": 8080, "scheme": "http", "access_mode": "no-auth", "remote_exposed": True,
     "allowed_cidrs": ["0.0.0.0/0"], "ip_sans": ["192.168.7.5"]},
    {"bind": "127.0.0.1", "port": 8443, "access_mode": "local-open-remote-auth", "remote_exposed": False,
     "allowed_cidrs": ["192.168.7.0/24"]},
], ids=["lan", "public, no-auth, http", "this box only"])
def test_the_consoles_own_form_opens_on_the_saved_settings_and_apply_keeps_them(box, saved):
    client, svc, applies = box
    cfgmod.save_webserver_config(svc._paths, **saved)
    svc._invalidate_config()
    before = svc.config().webserver
    opened = _applied_as_opened(client, applies, CONSOLE, "/webserver/configure")
    lists = {"allowed_cidrs": "cidrs", "dns_sans": "dns_sans", "ip_sans": "ip_sans"}
    want = {lists.get(k, k): ",".join(v) if k in lists else str(v) for k, v in saved.items() if k != "remote_exposed"}
    assert {k: opened[k] for k in want} == want
    svc._invalidate_config()
    assert svc.config().webserver == before


@pytest.mark.parametrize("url, action", [
    (CONSOLE, "/webserver/configure"), ("/stacks/graywolf/menu/stack-webserver-graywolf@r1--settings", "/stacks/graywolf/webserver"),
    ("/stacks?wsg=1", "/webserver/stacks"), ("/stacks?wsg=1", "/webserver/stacks")], ids=["console", "a page", "all pages", "pages that differ"])
def test_a_form_opened_before_a_join_does_not_close_what_the_join_opened(box, request, url, action):
    client, svc, applies = box
    own = ["192.168.8.0/24"] if "differ" in request.node.name else []

    def save(*cidrs):
        cfgmod.save_webserver_config(svc._paths, bind="0.0.0.0", remote_exposed=True, allowed_cidrs=list(cidrs))
        for page in ("graywolf@r1", "graywolf@r2"):
            cfgmod.save_stackweb_config(svc._paths, page, port=9100 + int(page[-1]), **{**LAN, "allowed_cidrs": [*cidrs, *own * (page[-1] == "2")]})
        svc._invalidate_config()
        return svc.config().webserver, dict(svc.config().stackweb)
    save("192.168.7.0/24")
    old = _opened(client, url, action)
    joined = save("192.168.7.0/24", "10.1.0.0/16")
    r = client.post(action, data={**old, **({"cidrs": "192.168.7.0/24"} if own else {}), **PHRASE}, follow_redirects=True)
    svc._invalidate_config()
    assert (svc.config().webserver, dict(svc.config().stackweb)) == joined and applies == []
    assert "changed after this page was opened. Nothing was saved" in parse(r.get_data(as_text=True)).text
    if not own:                                                         # else the form has no common list to send again
        _applied_as_opened(client, applies, url, action)                # opened again, it goes


@pytest.mark.parametrize("shown, saved", [
    ({"bind": "0.0.0.0", "remote_exposed": True}, {"dns_sans": ["pi.lan"], "ip_sans": ["192.168.7.5", "10.1.0.9"]}),
    ({"bind": "127.0.0.1", "remote_exposed": False}, {"bind": "0.0.0.0", "remote_exposed": True}),
    ({"bind": "0.0.0.0", "remote_exposed": True}, {"port": 9443}),
    ({"bind": "0.0.0.0", "remote_exposed": True}, {"access_mode": "auth-everywhere"}),
], ids=["a join's names in the certificate", "the console opened by the access point's tick", "the port", "the login"])
def test_the_consoles_old_form_does_not_take_back_what_changed_beside_the_allowed_networks(box, shown, saved):
    client, svc, applies = box                                          # the network was allowed before
    cfgmod.save_webserver_config(svc._paths, allowed_cidrs=["10.1.0.0/16"], ip_sans=["192.168.7.5"], **shown)
    svc._invalidate_config()
    old = _opened(client, CONSOLE, "/webserver/configure")
    cfgmod.save_webserver_config(svc._paths, **saved)
    svc._invalidate_config()
    joined = svc.config().webserver
    r = client.post("/webserver/configure", data={**old, **PHRASE}, follow_redirects=True)
    svc._invalidate_config()
    assert svc.config().webserver == joined and applies == []
    assert "changed after this page was opened. Nothing was saved" in parse(r.get_data(as_text=True)).text
    _applied_as_opened(client, applies, CONSOLE, "/webserver/configure")


@pytest.mark.parametrize("other", [{"port": 9200}, {"mode": "local"}, {"access_mode": "local-open-remote-auth"}, "reset"],
                         ids=["port", "mode", "access_mode", "reset"])
def test_a_pages_old_form_does_not_take_back_what_another_window_saved(box, other):
    client, svc, applies = box
    url, action = "/stacks/graywolf/menu/stack-webserver-graywolf@r1--settings", "/stacks/graywolf/webserver"
    cfgmod.save_stackweb_config(svc._paths, "graywolf@r1", port=9101, **LAN)
    old = _opened(client, url, action)
    if other == "reset":
        svc.webserver_reset_defaults()
        assert _saved(svc)["graywolf@r1"].port == 0
    else:
        cfgmod.save_stackweb_config(svc._paths, "graywolf@r1", **{"port": 9101, **LAN, **other})
    before = _saved(svc)
    r = client.post(action, data={**old, **PHRASE}, follow_redirects=True)
    assert _saved(svc) == before and applies == []
    assert "changed after this page was opened. Nothing was saved" in parse(r.get_data(as_text=True)).text
    _applied_as_opened(client, applies, url, action)


# --- Firewall › Apply & commands: a button under both apply commands ----------------------------------------------------

COMMANDS_PAGE = "/stacks/controller/menu/firewall-apply"


def _commands_page(client, url=COMMANDS_PAGE):
    doc = parse(client.get(url).get_data(as_text=True))
    return doc.within(doc.by_id("firewall-apply"))


def _web_server_button(client, url=COMMANDS_PAGE):
    """The fields of the web server form's press."""
    page = _commands_page(client, url)
    form = page.within(page.find("form", action="/webserver/apply")[0])
    return {c["name"]: c["value"] for c in form.find("input") + form.find("button")}


@pytest.mark.parametrize("lhpc_applies", [True, False], ids=["LHPC applies the firewall", "the command is needed"])
def test_each_apply_button_sits_below_its_command(box, monkeypatch, lhpc_applies):
    client, _svc, _applies = box
    monkeypatch.setattr(firewall_auto, "can_apply", lambda svc, st: lhpc_applies)
    page = _commands_page(client)
    fw_cmd, ws_cmd = page.by_id("fw-apply-cmd").index, page.by_id("ws-apply-cmd").index
    firewall = [f.index for f in page.find("form", action="/firewall/apply")]
    web_server, = [f.index for f in page.find("form", action="/webserver/apply")]
    assert len(firewall) == lhpc_applies and all(fw_cmd < i < ws_cmd for i in firewall) and ws_cmd < web_server


@pytest.mark.parametrize("result, shown", [
    (ActionResult(True, "applied and reloaded"), "applied and reloaded"),
    (ActionResult(False, "the firewall is not ready", details=["it completes by itself"]), "it completes by itself"),
], ids=["applied", "refused"])
@pytest.mark.parametrize("url", [COMMANDS_PAGE, "/stacks"], ids=["its page", "Apps page"])
def test_the_web_server_button_applies_the_saved_settings_once_and_shows_the_result_below_itself(
        box, monkeypatch, url, result, shown):
    client, svc, _applies = box
    cfgmod.save_webserver_config(svc._paths, bind="0.0.0.0", port=9443, remote_exposed=True,
                                 allowed_cidrs=["192.168.7.0/24"])
    before, runs = svc._paths.under("config", "local.toml").read_text(), []
    monkeypatch.setattr(ControllerService, "webserver_apply", lambda self: runs.append(1) or result)
    r = client.post("/webserver/apply", data=_web_server_button(client, url))
    assert r.status_code == 302 and r.headers["Location"].split("#")[0].split("?")[0] == url and runs == [1]
    page = _commands_page(client, r.headers["Location"])
    banners = page.find("div", class_="panel-result")
    assert banners and shown in " ".join(b.text for b in banners) and result.summary in banners[0].text
    assert ("depnote-ok" in banners[0]["class"].split()) == result.ok
    assert all(b.index > page.find("form", action="/webserver/apply")[0].index for b in banners)
    assert svc._paths.under("config", "local.toml").read_text() == before


def test_the_web_server_button_needs_the_forms_token(box):
    client, _svc, applies = box
    assert client.post("/webserver/apply", data={}).status_code == 400 and applies == []


@pytest.mark.parametrize("first", [{"mode": "local", "port": 9200}, {"port": 9101, **LAN, "allowed_cidrs": []}], ids=["local", "lan"])
def test_a_pages_form_opened_before_the_first_save_does_not_take_back_what_another_window_saved(box, first):
    client, svc, applies = box
    url, action = "/stacks/graywolf/menu/stack-webserver-graywolf@r1--settings", "/stacks/graywolf/webserver"
    old = _opened(client, url, action)
    cfgmod.save_stackweb_config(svc._paths, "graywolf@r1", **first)
    before = _saved(svc)
    r = client.post(action, data={**old, **PHRASE}, follow_redirects=True)
    assert _saved(svc) == before and applies == []
    assert "changed after this page was opened. Nothing was saved" in parse(r.get_data(as_text=True)).text
