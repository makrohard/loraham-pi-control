"""UI-REORG c8 (plan v7 s7, L78 = PLAN-CERTS-TREE-v1, 11-19): Webserver › Certificates holds three nodes, PKI,
Server certificate and Client certificate, each a closed panel with its own page; the contents are split, nothing is
dropped: every form and field id of today sits on exactly one child. Also s7's controller order."""
from __future__ import annotations

import re

import pytest
from cryptography import x509
from htmlq import parse

import nginx_fixture
import radios_fixture
from lhpc.adapters.cli import main as cli
from lhpc.core import pki, webserver
from lhpc.core.probes.backends import CommandResult
from lhpc.core.services import ActionResult, ControllerService

_KIDS = [("pki", "PKI", {"/webserver/init"}, {"ws-init-confirm"}),
         ("server", "Server certificate", {"/webserver/tls-renew"}, {"ws-tls-clock"}),
         ("client", "Client certificate", {"/webserver/cert"}, {"ws-issue-label", "ws-issue-clock"})]
_CERTS = "/stacks/controller/menu/webserver-row--certificates"


def _doc(c, path):
    r = c.get(path)
    assert r.status_code == 200, (path, r.status_code)
    return parse(r.get_data(as_text=True))


def test_the_tree_lists_the_three_nodes_under_certificates_in_order(web):
    tree = web().get("/stacks/menus").get_data(as_text=True)
    ids = re.findall(r'/stacks/controller/menu/(webserver-row--certificates--[a-z]+)"', tree)
    assert ids == [f"webserver-row--certificates--{k}" for k, *_ in _KIDS]


@pytest.mark.parametrize("kid, label, actions, fields", _KIDS)
def test_each_childs_page_holds_exactly_its_forms(web, kid, label, actions, fields):
    c = web()
    mid = f"webserver-row--certificates--{kid}"
    doc = _doc(c, f"/stacks/controller/menu/{mid}")
    crumbs = " ".join(doc.find("nav", class_="crumbs")[0].text.split())
    assert crumbs.endswith(f"› Certificates › {label}"), crumbs
    panel = doc.by_id(mid)
    assert panel.has_attr("open")
    assert {f["action"] for f in doc.within(panel).find("form")} == actions
    assert {i["id"] for i in doc.within(panel).find("input") if i["id"]} == fields
    others = set().union(*(f for k, _l, _a, f in _KIDS if k != kid))
    assert not [i for i in doc.find("input") if i["id"] in others]               # nothing of a sibling


def test_the_certificates_page_shows_all_three_and_every_id_once(web):
    doc = _doc(web(), _CERTS)
    for kid, *_ in _KIDS:
        assert doc.by_id(f"webserver-row--certificates--{kid}") is not None, kid
    ids = [i["id"] for i in doc.find("input") if i["id"]]
    assert sorted(ids) == sorted(set().union(*(f for *_x, f in _KIDS))) and len(ids) == len(set(ids))


def test_a_form_posted_from_a_childs_page_returns_to_it(web):
    c = web()
    page = "/stacks/controller/menu/webserver-row--certificates--server"
    doc = _doc(c, page)
    [form] = [f for f in doc.find("form") if f["action"] == "/webserver/tls-renew"]
    data = {i["name"]: i["value"] for i in doc.within(form).find("input") if i["type"] == "hidden"}
    r = c.post("/webserver/tls-renew", data=data)
    assert r.status_code == 302 and r.headers["Location"].split("#")[0].endswith(page), r.headers["Location"]


def _children(doc, el):
    """The ids of the <details> directly inside `el` (no other <details> between them)."""
    inner = [d for d in doc.within(el).find("details") if d is not el]
    return [d["id"] for d in inner if not any(e.index < d.index <= e.end for e in inner if e is not d)]


def test_the_controller_order(web):
    # UI-REORG s7 + F1 (his proposal C): Install · Doctor · Global operator callsign · Network · Webserver ·
    # Firewall · Position (GPS) · Time · Backup · Logs (Backup just before Logs); Install holds LHPC-Update ·
    # Install Stacks · Dependencies (B5), on its page and on Apps
    doc = _doc(web(), "/stacks/controller/menu/controller-row")
    top = [i for i in _children(doc, doc.by_id("controller-row")) if i in (
        "controller-install", "controller-doctor", "operator-callsign", "controller-network", "webserver-row",
        "firewall-row", "gps-row", "time-row", "controller-backup", "controller-logs")]
    assert top.index("time-row") == top.index("gps-row") + 1, top
    assert top.index("operator-callsign") < top.index("controller-backup") == len(top) - 2, top
    assert top[-1] == "controller-logs", top
    assert top[:3] == ["controller-install", "controller-doctor", "operator-callsign"], top
    install = ["controller-update", "controller-install-stacks", "controller-system-deps"]
    assert _children(doc, doc.by_id("controller-install")) == install
    apps = _doc(web(), "/stacks?open=controller-row")
    assert _children(apps, apps.by_id("controller-install")) == install
    tree = web().get("/stacks/menus").get_data(as_text=True)
    order = [m for m in re.findall(r'/stacks/controller/menu/([a-z-]+)"', tree) if m in top]
    assert order[-1] == "controller-backup", order          # (Logs links its own page, /controller/logs)


def test_the_controllers_update_and_system_dependencies_sit_under_install(web):
    # The tree page nests them under Install; their pages' crumbs and the levels on Apps read LHPC-Update / Dependencies
    c = web()
    tree = parse(c.get("/stacks/menus").get_data(as_text=True))
    [inst] = [d for d in tree.find("details") if d.text.startswith("Install Install page ›")
              and "/stacks/controller/menu/controller-install" in str([a["href"] for a in tree.within(d).find("a")])]
    hrefs = [a["href"] for a in tree.within(inst).find("a")]
    assert hrefs[1:] == ["/stacks/controller/menu/controller-update", "/auto-install",       # Install Stacks: its page
                         "/stacks/controller/menu/controller-system-deps"]
    apps = _doc(c, "/stacks?open=controller-row")
    for mid, last in (("controller-update", "LHPC-Update"), ("controller-system-deps", "Dependencies")):
        crumbs = _doc(c, f"/stacks/controller/menu/{mid}").find("nav", class_="crumbs")[0].text
        assert crumbs.endswith(f"LoRaHAM Pi Control › Install › {last}"), crumbs
        assert apps.within(apps.by_id(mid)).find("summary")[0].text == last


def test_all_menus_lists_install_stacks_with_its_page_and_no_second_card(web):
    # B5: Auto-install is Install › Install Stacks, so All menus' second card (the page the tree could not reach) is
    # gone; the tree lists the level linking its page /auto-install, and the level's menu URL answers 302 there
    c = web()
    doc = _doc(c, "/stacks/menus")
    assert [a["href"] for a in doc.find("a") if a.text == "Install Stacks"] == ["/auto-install"]
    assert not doc.present("menu-other") and not doc.find("a", href="/auto-install")[1:]
    r = c.get("/stacks/controller/menu/controller-install-stacks")
    assert r.status_code == 302 and r.headers["Location"].removeprefix("http://localhost") == "/auto-install"


def test_the_auto_install_crumbs_name_the_levels_as_the_tree_does(web):
    # B5: the /auto-install page's crumbs (_ai_crumbs.html, written out) = a sibling level page's crumbs down to
    # Install, then the Install Stacks level's label on Apps
    c = web()
    sibling = _doc(c, "/stacks/controller/menu/controller-update").find("nav", class_="crumbs")[0].text
    apps = _doc(c, "/stacks?open=controller-row")
    label = apps.within(apps.by_id("controller-install-stacks")).find("summary")[0].text
    page = _doc(c, "/auto-install").find("nav", class_="crumbs")[0].text
    assert sibling.endswith(" › Install › LHPC-Update"), sibling
    assert page == sibling.removesuffix("LHPC-Update") + label, page


def test_server_certificate_offers_the_ca_download_once_the_pki_exists(web, csrf):
    c = web()
    server, pki = (f"webserver-row--certificates--{k}" for k in ("server", "pki"))

    def panel(mid):
        doc = _doc(c, f"/stacks/controller/menu/{mid}")
        return doc.within(doc.by_id(mid))

    before = panel(server)
    assert [f for f in before.find("form") if f["action"] == "/webserver/tls-renew"]   # the panel rendered
    assert not before.find("a", href="/webserver/ca.crt")                              # no PKI, no button

    assert c.post("/webserver/init", data={"_csrf": csrf(c)}).status_code == 302

    [button] = panel(server).find("a", href="/webserver/ca.crt")
    assert button.has_class("button") and button.has_attr("download")
    assert panel(pki).find("a", href="/webserver/ca.crt")                              # the PKI link stays


# ---- a server certificate renewed in the console reloads nginx -----------------------------------------------------

class _Renewal(nginx_fixture.Box):
    """A console nginx serves, with one page applied. `loaded_serials`: the server certificate at each nginx load."""

    def __init__(self, root, web, csrf):
        radios_fixture.write(root, radios_fixture.BOX_H)
        super().__init__(root)
        self.save("meshtastic@r1", 8445)
        self.apply()
        self.nginx.calls.clear()
        self.loaded_serials = []
        self.nginx.on_reload = lambda: self.loaded_serials.append(self.serial())
        self.client = web(service_factory=self.svc)
        self.token = csrf(self.client)

    def serial(self):
        """The certificate on disk, its serial as the messages write it."""
        cert = x509.load_pem_x509_certificate(self.paths.under("config", "tls", "server", "server.crt").read_bytes())
        return format(cert.serial_number, "x")

    def renew(self, route="tls-renew", **typed):
        """The console's button -> (level, message)."""
        assert self.client.post(f"/webserver/{route}", data={"_csrf": self.token, **typed}).status_code == 302
        with self.client.session_transaction() as cookie:
            [flashed] = cookie.pop("_flashes")
        return flashed


@pytest.fixture
def renewal(tmp_path, web, csrf):
    return _Renewal(tmp_path, web, csrf)


def test_the_consoles_renewal_reloads_nginx_and_applies_no_saved_settings(renewal):
    old, config = renewal.serial(), renewal.nginx.live.read_text()
    renewal.save("meshtastic@r1", 8450)                                       # saved, waits for the operator's Apply
    level, message = renewal.renew()
    assert renewal.serial() != old and renewal.loaded_serials == [renewal.serial()]
    assert level == "ok" and renewal.serial() in message
    assert renewal.nginx.nginx_calls() == ["nginx -s reload"]
    assert renewal.nginx.live.read_text() == config and renewal.served() == {8445: False}


def test_a_reload_that_fails_after_the_renewal_is_said_with_its_reason(renewal, monkeypatch):
    real = renewal.nginx.run
    monkeypatch.setattr(renewal.nginx, "run", lambda argv, *a, **k: CommandResult(1, "", "no signal sent")
                        if argv[:3] == ["nginx", "-s", "reload"] else real(argv, *a, **k))
    old = renewal.serial()
    level, message = renewal.renew()
    assert renewal.serial() != old and level == "err"
    for part in (renewal.serial(), "old one", "no signal sent", "Apply"):         # what is new, served, wrong, to do
        assert part in message, part


def test_without_a_running_nginx_the_renewal_is_a_plain_success(renewal):
    old = renewal.serial()
    renewal.paths.under(*webserver.NGINX_PID).unlink()
    level, message = renewal.renew()
    assert renewal.serial() != old and level == "ok" and renewal.serial() in message
    assert renewal.nginx.nginx_calls() == []


def test_a_failed_renewal_reloads_nothing(renewal, monkeypatch):
    def refuse(*a, **k):
        raise pki.PKIError("no CA")
    monkeypatch.setattr(pki, "issue_server_cert", refuse)
    level, message = renewal.renew()
    assert level == "err" and "no CA" in message
    assert renewal.nginx.nginx_calls() == []


def test_the_command_line_renewal_leaves_nginx_to_the_apply(renewal, monkeypatch, capsys):
    old = renewal.serial()
    monkeypatch.setattr(cli, "ControllerService", lambda *a, **k: renewal.svc())
    assert cli.main(["webserver", "tls-renew"]) == 0
    assert renewal.serial() != old and renewal.nginx.nginx_calls() == []


def test_new_cas_say_that_the_old_certificates_count_until_nginx_loads_the_new_ones(renewal):
    """A lost device still opens LHPC by then. A reload from here would shut out the browser that asked."""
    old = renewal.serial()
    level, message = renewal.renew("init", confirm_phrase="recreate")
    assert level == "ok" and renewal.serial() != old and renewal.nginx.nginx_calls() == []
    assert all(w in message for w in ("old certificates still open LHPC", "Apply, Renew, Revoke or restart", "by itself", "save your new certificate now"))
    renewal.renew("tls-renew")                      # not only an Apply loads them
    assert renewal.loaded_serials[-1:] == [renewal.serial()]


def test_a_first_setup_and_one_that_failed_do_not_speak_of_old_certificates(renewal, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(ControllerService, "webserver_init", lambda self, confirm: ActionResult(False, "webserver init failed: disk full"))
        assert tuple(renewal.renew("init", confirm_phrase="recreate")) == ("err", "webserver init failed: disk full")
    renewal.paths.under("config", "tls").rename(renewal.paths.under("config", "tls-away"))
    level, message = renewal.renew("init")
    assert level == "ok" and "old certificates" not in message
