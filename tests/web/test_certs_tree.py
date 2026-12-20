"""UI-REORG c8 (plan v7 s7, L78 = PLAN-CERTS-TREE-v1, 11-19): Webserver › Certificates holds three nodes, PKI,
Server certificate and Client certificate, each a closed panel with its own page; the contents are split, nothing is
dropped: every form and field id of today sits on exactly one child. Also s7's controller order."""
from __future__ import annotations

import re

import pytest
from htmlq import parse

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
