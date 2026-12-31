"""Proxied web page per COMPONENT: a stack may carry several web UIs, each its own page
with its own `[stackweb]` policy, port, nginx block, panel and credentials. The stack's first web
component (manifest order, the stack's `main` sorted last) keeps the STACK id as its page id — so every policy saved before pages existed is still
valid and the four shipped stacks render byte-identical (test_stackweb.py) — and any further one is
`<stack_id>-<component_id>`, collision-checked at manifest load."""
from __future__ import annotations

import itertools
import json
import re

import pytest
import radios_fixture

from lhpc.adapters.cli.main import main
from lhpc.core import config as cfgmod
from lhpc.core import radio_start, service_webserver, webserver
from lhpc.core.manifest import ManifestError, load_manifest
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem, Listener
from lhpc.core.services import ControllerService
from htmlq import parse

_TWO_PAGES = '''
[[stack]]
id = "solo"
name = "Solo"
main = "solo-app"
[[stack.component]]
id = "solo-app"
name = "Solo app"
kind = "service"
run = "true"
readiness = "endpoint"
  [[stack.component.endpoint]]
  kind = "tcp"
  address = "127.0.0.1:18300"
  ready = true
  role = "listener"
  client = true
  scheme = "http"
  description = "Solo web UI"

[[stack]]
id = "two"
name = "Two Pages"
main = "b"
[[stack.component]]
id = "a"
name = "Chat GUI"
kind = "service"
run = "true"
readiness = "endpoint"
  [[stack.component.endpoint]]
  kind = "tcp"
  address = "127.0.0.1:18100"
  ready = true
  role = "listener"
  client = true
  scheme = "http"
  description = "Chat web UI"
[[stack.component]]
id = "b"
name = "Dashboard"
kind = "service"
run = "true"
readiness = "endpoint"
depends_on = ["a"]
ui_user = "admin"
ui_password_file = "state/b/admin.txt"
  [[stack.component.endpoint]]
  kind = "tcp"
  address = "127.0.0.1:18200"
  ready = true
  role = "listener"
  client = true
  scheme = "https"
  description = "Dashboard web UI"
  proxy_deny_paths = ["/api/update", "/ws/frame"]
'''

_COLLIDING = '''
[[stack]]
id = "foo-bar"
name = "Foo Bar"
main = "fb"
[[stack.component]]
id = "fb"
name = "FB"
kind = "service"
run = "true"
readiness = "endpoint"
  [[stack.component.endpoint]]
  kind = "tcp"
  address = "127.0.0.1:18400"
  ready = true
  role = "listener"
  client = true
  scheme = "http"

[[stack]]
id = "foo"
name = "Foo"
main = "bar"
[[stack.component]]
id = "x"
name = "X"
kind = "service"
run = "true"
readiness = "endpoint"
  [[stack.component.endpoint]]
  kind = "tcp"
  address = "127.0.0.1:18500"
  ready = true
  role = "listener"
  client = true
  scheme = "http"
[[stack.component]]
id = "bar"
name = "Bar"
kind = "service"
run = "true"
readiness = "endpoint"
depends_on = ["x"]
  [[stack.component.endpoint]]
  kind = "tcp"
  address = "127.0.0.1:18600"
  ready = true
  role = "listener"
  client = true
  scheme = "http"
'''

def _web_upstream(svc, page_id):
    p = svc.web_page(page_id)
    return (p.address, p.scheme) if p is not None else None


def _web_deny(svc, page_id):
    p = svc.web_page(page_id)
    return tuple(p.deny_paths) if p is not None else ()


def _svc(tmp_path, listeners=()):
    m = tmp_path / "pages.toml"
    m.write_text(_TWO_PAGES)
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    fake = FakeSystem(listeners=[Listener(**l) for l in listeners])
    return ControllerService(manifest_path=m, system=fake.system,
                             paths=Paths(runtime_root=tmp_path))


def _stackweb(tmp_path):
    return cfgmod.load_config(Paths(runtime_root=tmp_path)).stackweb


# --- derivation -------------------------------------------------------------------------------

def test_pages_are_derived_one_per_web_component_first_keeps_the_stack_id(tmp_path):
    svc = _svc(tmp_path)
    pages = svc.stack_web_pages("two")
    assert [p.page_id for p in pages] == ["two@r1", "two-b@r1"]
    assert [p.primary for p in pages] == [True, False]
    assert pages[0].component_id == "a" and pages[1].component_id == "b"
    assert pages[1].name == "Dashboard" and pages[1].deny_paths == ("/api/update", "/ws/frame")
    assert svc.stack_web_pages("nope") == ()
    assert svc.web_page("two-b@r1").address == "127.0.0.1:18200"
    assert svc.web_page("b") is None                     # a component id is NOT a page id


def test_eligible_lists_stack_keyed_pages_first_then_component_keyed(tmp_path):
    svc = _svc(tmp_path)
    assert svc.stack_web_eligible() == ["solo@r1", "two@r1", "two-b@r1"]      # manifest order
    assert svc._page_positions() == ["solo@r1", "two@r1", "two-b@r1"]        # first pages, then the rest
    assert _web_upstream(svc, "two@r1") == ("127.0.0.1:18100", "http")
    assert _web_upstream(svc, "two-b@r1") == ("127.0.0.1:18200", "https")
    assert _web_deny(svc, "two-b@r1") == ("/api/update", "/ws/frame")
    assert _web_deny(svc, "two@r1") == ()


def _no_web(block: str) -> str:
    """Strip the client web endpoint from one component block (keep the ready endpoint)."""
    return block.replace("  client = true\n  scheme = \"http\"\n", "", 1)


@pytest.mark.parametrize("variant", ["with-web-ui", "without-web-ui"])
def test_a_derived_page_id_colliding_with_a_stack_id_is_refused_at_manifest_load(tmp_path, variant):
    # stack `foo-bar` vs stack `foo` + component `bar` -> both would answer to "foo-bar". The
    # stack owns its id whether or not it has a web UI of its own.
    text = _COLLIDING
    if variant == "without-web-ui":
        head, tail = text.split('[[stack]]\nid = "foo"', 1)
        text = _no_web(head) + '[[stack]]\nid = "foo"' + tail
    m = tmp_path / "collide.toml"
    m.write_text(text)
    with pytest.raises(ManifestError, match="proxy page id 'foo-bar'"):
        load_manifest(m)


def test_two_page_ids_folding_to_one_nginx_identifier_are_refused_at_manifest_load(tmp_path):
    # `two-b` (derived) and a stack `two_b` both fold to `two_b`; rendering would raise at Apply.
    text = _TWO_PAGES + '''
[[stack]]
id = "two_b"
name = "Fold"
main = "fold"
[[stack.component]]
id = "fold"
name = "Fold"
kind = "service"
run = "true"
readiness = "endpoint"
  [[stack.component.endpoint]]
  kind = "tcp"
  address = "127.0.0.1:18700"
  ready = true
  role = "listener"
  client = true
  scheme = "http"
'''
    m = tmp_path / "fold.toml"
    m.write_text(text)
    with pytest.raises(ManifestError, match="fold to the nginx identifier 'two_b'"):
        load_manifest(m)


def test_proxies_render_in_manifest_order_while_ports_follow_the_kind_table(tmp_path, monkeypatch):
    # `zeta` is declared FIRST but sorts LAST: nginx/applied order follows the manifest, the walk order follows the
    # id order, and a port follows its kind's index (B1b: 8444 + k on r1) — three rules, one owner each.
    monkeypatch.setattr(service_webserver, "PAGE_KINDS", ("solo", "two", "two-b", "zeta"))
    text = _TWO_PAGES.replace('[[stack]]\nid = "solo"', '[[stack]]\nid = "zeta"\nname = "Zeta"\nmain = "z"\n[[stack.component]]\nid = "z"\nname = "Z"\nkind = "service"\nrun = "true"\nreadiness = "endpoint"\n  [[stack.component.endpoint]]\n  kind = "tcp"\n  address = "127.0.0.1:18800"\n  ready = true\n  role = "listener"\n  client = true\n  scheme = "http"\n\n[[stack]]\nid = "solo"', 1)
    m = tmp_path / "order.toml"
    m.write_text(text)
    (tmp_path / "config").mkdir(exist_ok=True)
    svc = ControllerService(manifest_path=m, system=FakeSystem().system,
                            paths=Paths(runtime_root=tmp_path))
    assert svc.stack_web_eligible() == ["zeta@r1", "solo@r1", "two@r1", "two-b@r1"]      # manifest order
    assert svc._page_positions() == ["solo@r1", "two@r1", "zeta@r1", "two-b@r1"]        # id order, firsts first
    assert svc.stack_web_view("zeta@r1")["suggested_port"] == 8444 + 3
    for pid, port in (("zeta@r1", 9001), ("solo@r1", 9002)):
        assert svc.stack_web_configure(pid, port=port).ok
    assert [p.swc.stack_id for p in svc._stack_web_proxies()] == ["zeta@r1", "solo@r1"]


# --- ports, config keys, nginx -----------------------------------------------------------------

def test_a_second_page_gets_its_own_kind_s_port_and_never_shifts_the_first_pages(tmp_path, monkeypatch):
    monkeypatch.setattr(service_webserver, "PAGE_KINDS", ("solo", "two", "two-b"))
    svc = _svc(tmp_path)
    suggested = lambda pid: svc.stack_web_view(pid)["suggested_port"]     # noqa: E731
    assert (suggested("solo@r1"), suggested("two@r1"), suggested("two-b@r1")) == (8444, 8445, 8446)   # 8444 + k
    # saving the first page's port does not move the second page's suggestion
    assert svc.stack_web_configure("two@r1", port=8445).ok
    svc._invalidate_config()
    assert suggested("two-b@r1") == 8446
    # the bulk candidate walk assigns the same unique ports, in the same order
    assert [(sid, port) for sid, port, _, _ in svc._stack_webs_candidates()] == [
        ("solo@r1", 8444), ("two@r1", 8445), ("two-b@r1", 8446)]
    rows = svc.stack_webs_overview()["stacks"]
    assert [(r["sid"], r["label"]) for r in rows] == [
        ("solo@r1", "Solo @r1"), ("two@r1", "Two Pages @r1"), ("two-b@r1", "Two Pages · Dashboard @r1")]


def test_each_page_keeps_its_own_policy_key_and_nginx_block(tmp_path):
    svc = _svc(tmp_path)
    assert svc.stack_web_configure("two@r1", port=8445).ok
    assert svc.stack_web_configure("two-b@r1", port=8446).ok
    sw = _stackweb(tmp_path)
    assert sw["two@r1"].port == 8445 and sw["two-b@r1"].port == 8446    # flat keys `<page>_<field>`
    proxies = svc._stack_web_proxies()
    assert [(p.swc.stack_id, p.upstream_address, p.upstream_scheme) for p in proxies] == [
        ("two@r1", "127.0.0.1:18100", "http"), ("two-b@r1", "127.0.0.1:18200", "https")]
    cfg = webserver.render_nginx_config(Paths(runtime_root=tmp_path), svc.config().webserver,
                                        stack_webs=proxies)
    assert "upstream lhpc_ui_two_r1 {" in cfg and "upstream lhpc_ui_two_b_r1 {" in cfg
    assert "listen 127.0.0.1:8445" in cfg and "listen 127.0.0.1:8446" in cfg
    # 404, never 403: a 403 logs the operator out of a single-page dashboard (openHop's interceptor)
    assert f"location ~ {webserver.deny_location_regex('/api/update')} {{ return 404; }}" in cfg
    assert cfg.count(f"location ~ {webserver.deny_location_regex('/ws/frame')} {{ return 404; }}") == 1
    assert "return 403; }" not in cfg.split("location ~")[1] if "location ~" in cfg else True


def test_an_unknown_page_id_is_refused_and_the_valid_ids_are_named(tmp_path):
    r = _svc(tmp_path).stack_web_configure("b", port=8450)      # component id, not a page id
    assert not r.ok and "names no web UI" in r.summary
    assert any("solo@r1, two@r1, two-b@r1" in d for d in r.details)


# --- views, credentials, client links ------------------------------------------------------------

def test_views_carry_the_page_and_credentials_stay_per_component(tmp_path):
    svc = _svc(tmp_path)
    views = svc.stack_web_views("two")
    assert [v["page_id"] for v in views] == ["two@r1", "two-b@r1"]
    assert views[1]["name"] == "Dashboard" and views[1]["stack"] == "two"
    assert views[1]["label"] == "Two Pages · Dashboard @r1" and views[0]["primary"]
    assert svc.stack_web_views("nope") == []
    # Password sections are per COMPONENT that declares a file — never a sibling's login
    assert [(c["component_id"], c["user"]) for c in svc.ui_credentials_list("two")] == [("b", "admin")]
    assert svc.ui_credentials("two")["user"] == "admin" and svc.ui_credentials("two", "a") == {}


class _Obs:
    def __init__(self, spec):
        self.spec, self.present = spec, True


class _Spec:
    client = True

    def __init__(self, address, scheme, description=""):
        self.address, self.scheme, self.description = address, scheme, description


class _Status:
    def __init__(self, component_id, eps):
        self.component_id, self.endpoints = component_id, eps


def test_client_links_point_each_web_endpoint_at_its_own_pages_proxy(tmp_path):
    svc = _svc(tmp_path, [{"family": "ipv4", "ip": "127.0.0.1", "port": 8446, "inode": 1}])
    assert svc.stack_web_configure("two-b@r1", port=8446).ok        # only the second page is proxied
    a = svc._client_interfaces(_Status("a", [_Obs(_Spec("127.0.0.1:18100", "http", "Chat"))]), "two")
    b = svc._client_interfaces(_Status("b", [_Obs(_Spec("127.0.0.1:18200", "https", "Dash"))]), "two")
    assert a[0]["proxy_port"] == 0 and a[0]["link"] == "http://127.0.0.1:18100"   # not proxied
    assert b[0]["proxy_port"] == 8446 and b[0]["link"] == "https://127.0.0.1:8446/"


# --- the console -----------------------------------------------------------------------------

def test_the_stack_panel_renders_one_webserver_subpanel_and_password_block_per_page(tmp_path, web):
    svc = _svc(tmp_path)
    doc = parse(web(service_factory=lambda: svc).get("/stacks?open=two").get_data(as_text=True))
    assert doc.present("stack-webserver-two@r1") and doc.present("stack-webserver-two-b@r1")
    # U3 (K2): one "Web Proxies" submenu; each page's panel is headed "Proxy · <page>" (WEBSERVER-RENAME)
    assert doc.present("stack-webservers-two") and "Proxy · Dashboard" in doc.text
    assert doc.within(doc.by_id("stack-webserver-two-b@r1")).field_default("page") == "two-b@r1"
    assert doc.present("stack-password-b") and not doc.present("stack-password-a")


def test_the_route_saves_the_named_page_and_refuses_a_foreign_one(tmp_path, web, csrf):
    svc = _svc(tmp_path)
    client = web(service_factory=lambda: svc)
    tok = csrf(client)
    r = client.post("/stacks/two/webserver", data={"_csrf": tok, "page": "two-b@r1", "mode": "local",
                                                   "port": "8446", "scheme": "https",
                                                   "access_mode": "local-open-remote-auth"})
    assert r.status_code == 302 and r.headers["Location"].endswith("#stack-webserver-two-b@r1")
    assert _stackweb(tmp_path)["two-b@r1"].port == 8446 and "two@r1" not in _stackweb(tmp_path)
    # a page that belongs to another stack, or no page at all, is not this stack's form
    assert client.post("/stacks/two/webserver", data={"_csrf": tok, "page": "solo@r1"}).status_code == 404
    assert client.post("/stacks/two/webserver", data={"_csrf": tok, "page": "b"}).status_code == 404
    # W290 (kept): no `page` field, or a bare one, is the stack's page on its lowest enabled radio (r1 here)
    r = client.post("/stacks/two/webserver", data={"_csrf": tok, "mode": "local", "port": "8445", "scheme": "https",
                                                   "access_mode": "local-open-remote-auth"})
    assert r.status_code == 302 and r.headers["Location"].endswith("#stack-webserver-two@r1")
    assert _stackweb(tmp_path)["two@r1"].port == 8445


def _panel_banners(doc, panel_id):
    """The result banners rendered INSIDE one panel, as (classes, title, lines)."""
    scope = doc.within(doc.by_id(panel_id))
    return [(b.classes, scope.within(b).find("strong", class_="bnr-title")[0].text.strip(),
             [li.text.strip() for li in scope.within(b).find("li")])
            for b in scope.find("div", class_="panel-result")]


def _top_flashes(doc):
    return [p.text.strip() for p in doc.find("p", class_="flash")]


def test_a_refused_page_save_shows_once_at_its_panel_and_an_ordinary_warning_stays_on_top(tmp_path, web, csrf):
    svc = _svc(tmp_path)
    client = web(service_factory=lambda: svc)
    form = {"_csrf": csrf(client), "mode": "local", "scheme": "https", "access_mode": "local-open-remote-auth"}
    first = client.post("/stacks/two/webserver", data={**form, "page": "two@r1", "port": "8446"})
    assert first.status_code == 302 and client.get(first.headers["Location"]).status_code == 200   # shown, gone
    r = client.post("/stacks/two/webserver", data={**form, "page": "two-b@r1", "port": "8446"})   # the same port
    assert r.status_code == 302
    with client.session_transaction() as sess:                  # a result no panel owns, in the same response
        sess["_flashes"] = [*sess.get("_flashes", []), ("warn", "an ordinary warning")]
    page = client.get(r.headers["Location"])
    assert page.status_code == 200
    doc = parse(page.get_data(as_text=True))
    [(classes, title, lines)] = _panel_banners(doc, "stack-webserver-two-b@r1")
    assert "depnote-bad" in classes and "cannot configure 'two-b@r1'" in title   # the refusal, at its control
    assert any("8446" in line for line in lines), lines                     # its reason, one line each
    assert doc.text.count(title) == 1                                       # and only there
    assert _top_flashes(doc) == ["an ordinary warning"]                      # the other result stays on top
    assert _panel_banners(doc, "stack-webserver-two@r1") == []               # the neighbour panel is untouched
    # the panel holding the result renders open (no JS needed to see it); the neighbour stays closed
    assert doc.by_id("stack-webserver-two-b@r1").has_attr("open")
    assert not doc.by_id("stack-webserver-two@r1").has_attr("open")
    # the redirect names that stack and radio (its panel is server-rendered there) and the panel's anchor
    assert "open=two" in r.headers["Location"] and "radio=r1" in r.headers["Location"]
    assert r.headers["Location"].endswith("#stack-webserver-two-b@r1")


@pytest.mark.no_default_hardware
def test_a_bare_page_without_a_hardware_list_says_so_and_saves_nothing(tmp_path, web, csrf):
    from lhpc.core import radio_start
    svc = _svc(tmp_path)
    client = web(service_factory=lambda: svc)
    r = client.post("/stacks/two/webserver", data={"_csrf": csrf(client), "page": "two", "mode": "local",
                                                   "port": "8445", "scheme": "https",
                                                   "access_mode": "local-open-remote-auth"})
    assert r.status_code == 302 and r.headers["Location"].endswith("#stackrow-two")
    with client.session_transaction() as sess:
        assert ("err", radio_start.NO_LIST_TEXT) in sess.get("_flashes", [])
    assert not _stackweb(tmp_path)


def test_the_bulk_policy_covers_every_page(tmp_path, monkeypatch):
    monkeypatch.setattr(service_webserver, "PAGE_KINDS", ("solo", "two", "two-b"))    # the synthetic kinds' indices
    svc = _svc(tmp_path)
    r = svc.stack_webs_configure_apply(mode="local", scheme="https",
                                       access_mode="local-open-remote-auth", cidrs=[])
    assert set(_stackweb(tmp_path)) == {"solo@r1", "two@r1", "two-b@r1"}, r.summary
    ports = {sid: c.port for sid, c in _stackweb(tmp_path).items()}
    assert len(set(ports.values())) == 3 and all(p > 0 for p in ports.values())



def test_a_busy_config_lock_reaches_the_bulk_policy_unchanged(tmp_path, monkeypatch):
    # The busy reason (e.g. an install running for its whole run) is passed on with no advice of the site's own.
    import contextlib
    monkeypatch.setattr(service_webserver, "PAGE_KINDS", ("solo", "two", "two-b"))
    svc = _svc(tmp_path)

    @contextlib.contextmanager
    def busy(paths, timeout=0):
        raise cfgmod.ConfigLockBusy("held by another save")
        yield
    monkeypatch.setattr(cfgmod, "config_lock", busy)
    r = svc.stack_webs_configure_apply(mode="local", scheme="https", access_mode="local-open-remote-auth", cidrs=[])
    assert (r.ok, r.summary) == (False, "web-UI config not saved — held by another save")
    assert not _stackweb(tmp_path)

# --- the CLI -----------------------------------------------------------------------------------

def test_cli_proxy_names_the_valid_page_ids_on_an_unknown_one(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    assert main(["bootstrap", "--yes"]) == 0
    capsys.readouterr()
    assert main(["webserver", "proxy", "nope", "--port", "8450"]) != 0
    out = capsys.readouterr().out
    assert "names no web UI" in out and "proxied pages:" in out and "meshcore" in out


_MAIN_FIRST = '''
[[stack]]
id = "mf"
name = "Main First"
main = "m"
[[stack.component]]
id = "m"
name = "Main"
kind = "service"
run = "true"
readiness = "endpoint"
  [[stack.component.endpoint]]
  kind = "tcp"
  address = "127.0.0.1:18900"
  ready = true
  role = "listener"
  client = true
  scheme = "http"
  description = "Main dashboard"
[[stack.component]]
id = "w"
name = "Web UI"
kind = "service"
run = "true"
readiness = "endpoint"
depends_on = ["m"]
  [[stack.component.endpoint]]
  kind = "tcp"
  address = "127.0.0.1:18901"
  ready = true
  role = "listener"
  client = true
  scheme = "http"
'''


def test_a_main_component_declared_first_still_yields_the_stack_id_to_the_web_component(tmp_path):
    # The rule under test: the stack's MAIN component's page sorts LAST, so a dedicated web
    # component keeps the stack id even when main is declared before it and grew a web UI.
    from lhpc.core.model import web_pages
    m = tmp_path / "mf.toml"
    m.write_text(_MAIN_FIRST)
    st = {s.id: s for s in load_manifest(m)}["mf"]
    pages = web_pages(st)
    assert [(p.page_id, p.component_id) for p in pages] == [("mf", "w"), ("mf-m", "m")]
    assert pages[1].name == "Main" and pages[1].label == "Main First · Main"


def test_a_password_file_declared_outside_the_runtime_root_is_never_read(tmp_path, web):
    # `ui_password_file` is unvalidated at manifest load; `Paths.under` is the containment gate.
    m = tmp_path / "escape.toml"
    m.write_text(_TWO_PAGES.replace('ui_password_file = "state/b/admin.txt"',
                                     'ui_password_file = "../outside/admin.txt"'))
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    outside = tmp_path.parent / "outside"
    outside.mkdir(exist_ok=True)
    (outside / "admin.txt").write_text("never-read\n")
    svc = ControllerService(manifest_path=m, system=FakeSystem().system,
                            paths=Paths(runtime_root=tmp_path))
    creds = svc.ui_credentials("two", "b")
    assert creds["value"] is None and creds["path"] == "" and creds["exists"] is False
    assert "outside the runtime root" in creds["reason"]
    body = web(service_factory=lambda: svc).get("/stacks?open=two").get_data(as_text=True)
    assert "outside the runtime root" in body and "never-read" not in body
    assert str(outside) not in body                        # never the path either


# --- the deny answer (issue #5, plan DELTA-3: option 1) -------------------------------------------

def test_deny_notice_is_off_by_default_and_a_flagged_endpoint_carries_it(tmp_path):
    assert _svc(tmp_path).web_page("two-b@r1").deny_notice is False
    flagged = tmp_path / "flagged"
    flagged.mkdir()
    m = flagged / "pages.toml"
    m.write_text(_TWO_PAGES.replace('proxy_deny_paths = [', 'proxy_deny_notice = true\n  proxy_deny_paths = ['))
    (flagged / "config").mkdir()
    svc = ControllerService(manifest_path=m, system=FakeSystem().system, paths=Paths(runtime_root=flagged))
    assert svc.web_page("two-b@r1").deny_notice is True
    assert svc.web_page("two@r1").deny_notice is False


def test_deny_notice_must_be_a_bool():
    from lhpc.core.manifest import _proxy_flag
    assert _proxy_flag({"proxy_deny_notice": True}, "proxy_deny_notice") is True
    assert _proxy_flag({"proxy_deny_notice": False}, "proxy_deny_notice") is False and _proxy_flag({}, "proxy_deny_notice") is False
    for raw in ("true", 1, None):
        with pytest.raises(ManifestError, match="proxy_deny_notice"):
            _proxy_flag({"proxy_deny_notice": raw}, "proxy_deny_notice")


def test_denied_routes_answer_200_notice_on_a_flagged_page_else_404():
    from types import SimpleNamespace
    plain = webserver._stack_deny_locations(SimpleNamespace(deny_paths=("/api/x",)))
    flagged = webserver._stack_deny_locations(SimpleNamespace(deny_paths=("/api/x",), deny_notice=True))
    assert "return 404;" in plain and "return 200" not in plain
    assert "403" not in plain + flagged
    assert ("default_type application/json; return 200 "
            "'{\"success\": false, \"error\": \"Managed by LoRaHAM Pi Control\"}';") in flagged


def _shipped_blocks(tmp_path):
    """{page id: its nginx block} of every page of the shipped manifest on a box with one radio, each saved with a port."""
    radios_fixture.write(tmp_path, (radios_fixture.R1,))
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    ids = [p.page_id for p in svc.web_pages()]
    for port, page_id in enumerate(ids, 8450):
        cfgmod.save_stackweb_config(svc._paths, page_id, port=port)
    conf = webserver.render_nginx_config(svc._paths, svc.config().webserver, svc._stack_web_proxies())
    return {page_id: conf.split(f"# {page_id} web UI")[1].split(" web UI -> ")[0] for page_id in ids}


def test_only_meshtastics_page_asks_for_the_start_page_and_after_the_login_check(tmp_path):
    blocks = _shipped_blocks(tmp_path)
    assert len(blocks) > 1 and [p for p, block in blocks.items() if "rewrite " in block] == ["meshtastic@r1"]
    location = blocks["meshtastic@r1"].split("location / {")[1]
    assert location.index("return 403;") < location.index("rewrite ") < location.index("proxy_pass ")


@pytest.mark.parametrize("address, asked", [
    ("/", "/index.html"), ("/messages", "/index.html"), ("/messages/broadcast/0", "/index.html"),
    ("/map/13.40/52.52/14", "/index.html"), ("/settings/", "/index.html"), ("/apiary", "/index.html"),
    ("/index.html", None), ("/index-B6pdVxfq.js", None), ("/sqlite3-DGXXSD5r.wasm", None),
    ("/i18n/locales/en/common.json", None), ("/api/v1/toradio", None), ("/api/v1/fromradio", None)])
def test_an_address_of_the_page_gets_the_start_page_and_a_file_or_the_api_does_not(tmp_path, address, asked):
    [line] = [ln for ln in _shipped_blocks(tmp_path)["meshtastic@r1"].splitlines() if "rewrite " in ln]
    _, rule, start, flag = line.rstrip(";").split()
    assert (start if re.search(rule, address) else None, flag) == (asked, "break")


@pytest.mark.parametrize("name, value", [
    ("proxy_start_page", '"/index.html"'), ("proxy_isolated", "1"), ("proxy_own_page", "1")])
def test_a_yes_or_no_of_the_proxy_takes_nothing_else(tmp_path, name, value):
    m = tmp_path / "pages.toml"
    m.write_text(_TWO_PAGES.replace('proxy_deny_paths = [', f'{name} = {value}\n  proxy_deny_paths = ['))
    with pytest.raises(ManifestError, match=f"{name} must be true or false"):
        load_manifest(m)


def test_only_meshtastics_server_is_told_which_requests_are_its_pages_own(tmp_path):
    blocks = _shipped_blocks(tmp_path)
    assert [p for p, block in blocks.items() if "proxy_set_header Origin " in block] == ["meshtastic@r1"]


def test_only_meshtastics_page_is_isolated_on_every_answer(tmp_path):
    blocks = _shipped_blocks(tmp_path)
    assert [p for p, block in blocks.items() if "Cross-Origin-" in block] == ["meshtastic@r1"]
    # At server level: an `add_header` in a location would replace these for its answers.
    server, *locations = re.split(r"\n        location ", blocks["meshtastic@r1"])
    assert [line.split()[1:] for line in server.splitlines() if line.startswith("        add_header ")] == [
        ["Strict-Transport-Security", '"max-age=0"', "always;"],
        ["Cross-Origin-Opener-Policy", '"same-origin"', "always;"],
        ["Cross-Origin-Embedder-Policy", '"require-corp"', "always;"]]
    assert not any("add_header" in location for location in locations)


def test_a_page_on_plain_http_gets_no_isolation_headers(tmp_path):
    page = webserver.StackWebProxy(cfgmod.StackWebConfig(stack_id="x", mode="local", port=8450, scheme="http"),
                                   "127.0.0.1:9443", "https", isolated=True)
    conf = webserver.render_nginx_config(Paths(runtime_root=tmp_path), cfgmod.WebserverConfig(), [page])
    assert "listen 127.0.0.1:8450;" in conf and "Cross-Origin-" not in conf


# --- the per-radio Webserver submenu (PLAN-UI-v5 K2, U3) ------------------------------------------------------------
#
# meshcom on r1 and r2 (both 433): one "Web Proxies" submenu with the Settings radio switcher; below it
# the chosen radio's pages, each headed "Proxy · MeshCom UI · rN". Every instance page keeps its own page and tree entry.

def _two_radio_web(tmp_path, web, installed=()):
    import radios_fixture
    from seams import seed_installed
    radios_fixture.write(tmp_path, (radios_fixture.R1, radios_fixture.R2))
    svc = ControllerService(system=FakeSystem(paths=seed_installed(tmp_path, *installed)).system,
                            paths=Paths(runtime_root=tmp_path))
    return web(service_factory=lambda: svc)


def _summary(doc, el_id):
    return doc.within(doc.by_id(el_id)).find("summary")[0].text


@pytest.mark.parametrize("rid, other", [("r1", "r2"), ("r2", "r1")])
def test_one_webserver_submenu_switches_radio_in_place_and_heads_each_page_by_its_instance(tmp_path, web, rid, other):
    # red on 6b82239a: a "Webserver (web UI proxy)" panel per instance page, no radio in its heading, no switcher
    c = _two_radio_web(tmp_path, web)
    r = c.get(f"/stacks?open=meshcom&radio={rid}")
    assert r.status_code == 200
    doc = parse(r.get_data(as_text=True))
    assert _summary(doc, "stack-webservers-meshcom").strip() == "Web Proxies"
    assert " ".join(_summary(doc, f"stack-webserver-meshcom@{rid}").split()) == f"Proxy · MeshCom UI · {rid} not proxied"
    assert doc.by_id(f"stack-webserver-meshcom@{other}") is None    # the other radio's page: its own page, the switch
    wrap = doc.within(doc.by_id("stack-webservers-meshcom"))
    [switch] = wrap.find("span", class_="bandswitch")
    links = {a.text.strip(): (a["href"], a.has_class("sel")) for a in wrap.within(switch).find("a")}
    assert links == {"r1 · 433": ("/stacks?radio=r1&open=meshcom#stack-webservers-meshcom", rid == "r1"),
                     "r2 · 433": ("/stacks?radio=r2&open=meshcom#stack-webservers-meshcom", rid == "r2")}
    # Expose all still names every instance page while the Stacks view shows one radio's
    bulk = doc.within(doc.by_id("ws-stackwebs")).text
    assert "meshcom@r1" in bulk and "meshcom@r2" in bulk


def test_every_instance_page_keeps_its_own_page_and_the_submenu_page_switches_radio(tmp_path, web):
    c = _two_radio_web(tmp_path, web, installed=("meshcom",))
    tree = c.get("/stacks/menus").get_data(as_text=True)
    for rid in ("r1", "r2"):
        assert f'href="/stacks/meshcom/menu/stack-webserver-meshcom@{rid}"' in tree
        page = c.get(f"/stacks/meshcom/menu/stack-webserver-meshcom@{rid}")
        assert page.status_code == 200
        doc = parse(page.get_data(as_text=True))
        assert doc.by_id(f"stack-webserver-meshcom@{rid}") is not None
        crumbs = " ".join(doc.find("nav", class_="crumbs")[0].text.split())     # the page sits under the one submenu
        assert crumbs.endswith(f"› Web Proxies › Proxy · MeshCom UI · {rid}"), crumbs
    # the submenu's own page: the chosen radio's panels, its switcher stays on that page
    doc = parse(c.get("/stacks/meshcom/menu/stack-webservers-meshcom?radio=r2").get_data(as_text=True))
    assert doc.by_id("stack-webserver-meshcom@r2") is not None and doc.by_id("stack-webserver-meshcom@r1") is None
    wrap = doc.within(doc.by_id("stack-webservers-meshcom"))
    assert sorted(a["href"] for a in wrap.within(wrap.find("span", class_="bandswitch")[0]).find("a")) == [
        "/stacks/meshcom/menu/stack-webservers-meshcom?radio=r1", "/stacks/meshcom/menu/stack-webservers-meshcom?radio=r2"]


def test_the_apps_page_renders_and_a_page_panel_names_a_stack_file_that_does_not_read(tmp_path, web):
    # no port owner is known while it does not read, so no port is suggested (tests/web/test_stackweb_default_ports.py)
    c = _two_radio_web(tmp_path, web)
    bad = tmp_path / "config/stacks/meshtastic@r2.toml"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_bytes(b"node_name = \n")
    assert (c.get("/stacks").status_code, c.get("/stacks/menus").status_code) == (200, 200)
    r = c.get("/stacks/meshtastic/body?radio=r1")
    assert r.status_code == 200
    doc = parse(r.get_data(as_text=True))
    panel = doc.by_id("stack-webserver-meshtastic@r1")
    assert panel is not None
    assert (f"meshtastic@r1: the stack listeners are unknown: {bad}: Invalid value (at line 1, column 13)"
            in " ".join(doc.within(panel).text.split()))


# --- a fixed-port stack has one page, on whichever radio it runs (Reticulum: MeshChat) -------------------------------

_LAN = dict(mode="lan", scheme="https", access_mode="auth-everywhere")
_NET = ["192.168.1.0/24"]


def _node_box(tmp_path, *saved, node="r4"):
    """Box H with Reticulum's node on `node` ("" = stopped) and its page saved as (radio, port): port 0 = off."""
    (tmp_path / "config").mkdir()
    radios_fixture.write(tmp_path, radios_fixture.BOX_H)
    paths = Paths(runtime_root=tmp_path)
    for rid, port in saved:
        cfgmod.save_stackweb_config(paths, f"reticulum@{rid}", port=port, allowed_cidrs=_NET, **_LAN)
    if node:
        _node_on(tmp_path, node)
    return ControllerService(system=FakeSystem().system, paths=paths)


def _node_on(tmp_path, rid):
    for old in (tmp_path / "state" / "owned").glob("rns__*"):
        old.unlink()
    radios_fixture.launch_record(tmp_path, "reticulum", "rns", rid, "868", 200)
    rec = tmp_path / "state" / "owned" / f"rns__868__200__{rid}.json"
    rec.write_text(json.dumps({**json.loads(rec.read_text()), "node_owner": True}))


def _served(svc):
    """(id its settings are saved under, port) of each page an Apply serves."""
    return [(p.swc.stack_id, p.swc.port) for p in svc._stack_web_proxies()]


def _served_pages(svc):
    return [p.page_id for p in svc._stack_web_proxies()]


def _saved_ports(tmp_path):
    return {key: c.port for key, c in _stackweb(tmp_path).items()}


def test_reticulums_page_keeps_its_settings_on_every_radio(tmp_path):
    svc = _node_box(tmp_path, ("r2", 8460), node="")
    assert _served(svc) == [("reticulum@r2", 8460)]
    _node_on(tmp_path, "r4")
    assert _served(svc) == [("reticulum@r2", 8460)]
    assert _served_pages(svc) == ["reticulum@r4"]
    view = svc.stack_web_view("reticulum@r4")
    assert view["cfg"].port == 8460 and view["plan"]["problems"] == []         # its own port is not taken
    assert svc._stack_webs_common()["mode"] == "lan"
    assert svc.stack_web_configure("reticulum@r4", port=8470, confirm=True).ok
    assert _saved_ports(tmp_path) == {"reticulum@r2": 8470}


@pytest.mark.parametrize("saved, used", [((("r2", 0), ("r4", 8461)), "reticulum@r4"),
                                         ((("r4", 8461), ("r2", 8460)), "reticulum@r2")])
def test_of_two_saved_entries_the_enabled_one_and_then_the_lowest_radios_is_the_pages(tmp_path, saved, used):
    svc = _node_box(tmp_path, *saved)
    assert _served(svc) == [(used, dict(saved)[used[-2:]])]
    assert _served_pages(svc) == ["reticulum@r4"]


def test_a_disable_closes_the_page_that_has_two_saved_entries(tmp_path):
    svc = _node_box(tmp_path, ("r2", 8460), ("r4", 8461))
    assert svc.stack_web_configure("reticulum@r4", port=0).ok
    assert _served(svc) == [] and _saved_ports(tmp_path) == {"reticulum@r2": 0}


def test_a_page_may_be_saved_on_the_port_of_its_own_other_entry(tmp_path):
    svc = _node_box(tmp_path, ("r2", 8460), ("r4", 8461))
    r = svc.stack_web_configure("reticulum@r4", port=8461, confirm=True)
    assert r.ok, r.details
    assert _saved_ports(tmp_path) == {"reticulum@r2": 8461}


def test_the_bulk_save_leaves_one_entry_of_the_page(tmp_path, monkeypatch):
    svc = _node_box(tmp_path, ("r2", 8460), ("r4", 8461))
    monkeypatch.setattr(type(svc), "webserver_apply", lambda self: service_webserver.ActionResult(True, "applied"))
    r = svc.stack_webs_configure_apply(mode="local", scheme="https", access_mode="auth-everywhere", cidrs=[])
    assert r.ok, r.details
    assert {k: v for k, v in _saved_ports(tmp_path).items() if k.partition("@")[0] == "reticulum"} == {"reticulum@r2": 8460}
    assert _stackweb(tmp_path)["reticulum@r2"].mode == "local"


def test_a_page_of_one_radio_never_takes_another_radios_settings(tmp_path):
    svc = _node_box(tmp_path)
    cfgmod.save_stackweb_config(svc._paths, "meshtastic@r1", port=8445, allowed_cidrs=_NET, **_LAN)
    assert _served(svc) == [("meshtastic@r1", 8445)]
    assert _served_pages(svc) == ["meshtastic@r1"]
    assert svc.stack_web_configure("meshtastic@r3", port=8446, confirm=True).ok
    assert _saved_ports(tmp_path) == {"meshtastic@r1": 8445, "meshtastic@r3": 8446}


@pytest.mark.parametrize("page, left, ok", [("reticulum@r4", {"reticulum@r1": 0}, True),
                                            ("meshtastic@r2", {"reticulum@r1": 8460}, False)])
def test_a_disable_that_waits_for_a_radios_removal_leaves_nothing_of_the_radio(tmp_path, monkeypatch, page, left, ok):
    svc = _node_box(tmp_path, ("r2", 8460))
    cfgmod.save_stackweb_config(svc._paths, "meshtastic@r2", port=8446, allowed_cidrs=_NET, **_LAN)
    assert svc.web_page(page) is not None
    lock = cfgmod.config_lock

    def after_the_removal(paths, *a, **kw):                # the other request had the lock
        monkeypatch.setattr(cfgmod, "config_lock", lock)
        other = ControllerService(system=FakeSystem().system, paths=paths)
        assert radio_start.remove_radio(other, "r2", "remove-r2").ok
        return lock(paths, *a, **kw)
    monkeypatch.setattr(cfgmod, "config_lock", after_the_removal)
    assert svc.stack_web_configure(page, port=0).ok == ok
    assert _saved_ports(tmp_path) == left


def test_a_node_that_moves_at_every_read_breaks_neither_the_bulk_form_nor_its_save(tmp_path, monkeypatch):
    svc = _node_box(tmp_path, ("r2", 8460))
    real, radio = ControllerService.web_pages, itertools.cycle(["r2", "r4"])

    def then_moves(self):
        pages = real(self)
        _node_on(tmp_path, next(radio))
        self._invalidate_config()
        return pages
    monkeypatch.setattr(ControllerService, "web_pages", then_moves)
    monkeypatch.setattr(ControllerService, "webserver_apply", lambda self: service_webserver.ActionResult(True, "applied"))
    assert "reticulum@r4" in [row["sid"] for row in svc.stack_webs_overview()["stacks"]]
    assert svc.stack_webs_configure_apply(mode="local", scheme="https", access_mode="auth-everywhere", cidrs=[]).ok
    assert _stackweb(tmp_path)["reticulum@r2"].mode == "local"


def test_the_monitor_warns_of_the_open_upstream_of_the_page_that_is_served(tmp_path):
    svc = _node_box(tmp_path, ("r2", 8460))
    upstream = int(svc.web_page("reticulum@r4").address.rsplit(":", 1)[1])
    view = svc.webserver_monitor(listeners=[Listener("ipv4", "0.0.0.0", upstream, 9)]).data
    assert [(p["stack_id"], p["bypassable"]) for p in view["stack_proxies"]] == [("reticulum@r4", True)]
    assert any(w["text"].startswith("reticulum@r4: its own port") for w in view["warnings"])     # rule-10: a sentence for people; the row above is the typed field


def test_the_card_links_to_the_proxy_wherever_the_node_runs(tmp_path):
    svc = _node_box(tmp_path, ("r2", 8460))
    svc._system = FakeSystem(listeners=[Listener("ipv4", "0.0.0.0", 8460, 9)]).system
    page = svc.web_page("reticulum@r4")
    (link,) = svc._client_interfaces(_Status(page.component_id, [_Obs(_Spec(page.address, page.scheme))]), "reticulum", "r4")
    assert link["proxy_port"] == 8460


def test_the_live_page_is_found_in_the_applied_record_by_its_saved_id(tmp_path, monkeypatch):
    svc = _node_box(tmp_path, ("r2", 8470))                               # saved on a new port, not applied yet
    monkeypatch.setattr(webserver, "read_applied", lambda paths: {
        "proxies": [{"stack_id": "reticulum@r2", "port": 8460, "mode": "lan"}]})
    view = svc.stack_web_view("reticulum@r4", listeners=[Listener("ipv4", "0.0.0.0", 8460, 9)])
    assert (view["live_port"], view["pending"]) == (8460, True)
