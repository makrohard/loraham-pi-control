"""The firewall the console configures is the ruleset the operator's apply loads.

`POST /firewall/configure` never runs a privileged command: its effect is the candidate it embeds
in `config/files/firewall/firewall-apply.sh`, which the operator runs with sudo and which hands
that candidate to the root helper. So the applied effect is the helper's ruleset for the candidate
in the script: a route the form allows is accepted, every other declared route is dropped, the
recommended preset drops them all, and a refused submission leaves the script as it was.
"""
from __future__ import annotations

import json
import re

import pytest

from htmlq import parse
from lhpc.core import firewall_helper as fh
from lhpc.core.config import load_config, save_firewall_config
from lhpc.core.firewall_auto import OFF_NOTE
from lhpc.core.paths import Paths

pytestmark = [pytest.mark.contract, pytest.mark.safety("firewall-fail-closed")]

SCRIPT = "config/files/firewall/firewall-apply.sh"
SSH = [{"proto": "tcp", "family": "dual", "addr": "*", "port": 22}]
# K4b: meshtastic has an instance per radio of the default list (r1 433, r2 868), each its own rows: r2's ports are
# base + 133; a row id is `<component>-<rid>.tcp-<base>`, and a tick on the base id selects every instance's row.
PORTS = {(rid, base): base + 133 * (int(rid[1:]) - 1) for rid in ("r1", "r2") for base in (4403, 9443)}
ACCEPT = {base: [f"tcp dport {PORTS[rid, base]} accept" for rid in ("r1", "r2")] for base in (4403, 9443)}
DROP = {base: [f'tcp dport {PORTS[rid, base]} drop comment "lhpc-deny:meshtastic-{rid}.tcp-{base}"'
               for rid in ("r1", "r2")] for base in (4403, 9443)}


def _rules(*per_base):
    return sorted((r for rs in per_base for r in rs), key=lambda r: int(r.split()[2]))


def _configure(client, csrf, **form):
    r = client.post("/firewall/configure", data={"_csrf": csrf(client), **form})
    assert r.status_code in (302, 303)


def _applied(tmp_path) -> list[str]:
    """The rules the root helper loads for the candidate in the apply script, for the two
    meshtastic routes (TCP 4403 and 9443) the default manifest declares, on each instance."""
    text = (tmp_path / SCRIPT).read_text()
    candidate = json.loads(re.search(r"<<'LHPC_EOF_CANDIDATE'\n(.*?)\nLHPC_EOF_CANDIDATE\n",
                                     text, re.S).group(1))
    assert fh.validate_candidate(candidate) == []
    nft = fh.render_nft_text(fh.resolve_model(candidate, ownership_id="x"))
    return sorted((line.strip() for line in nft.splitlines()
                   if re.search(r"dport (4403|9443|4536|9576) ", line)), key=lambda r: int(r.split()[2]))


@pytest.mark.parametrize("allowed,rules", [
    ([], _rules(DROP[4403], DROP[9443])),
    (["meshtastic.tcp-4403"], _rules(ACCEPT[4403], DROP[9443])),
    (["meshtastic.tcp-4403", "meshtastic.tcp-9443"], _rules(ACCEPT[4403], ACCEPT[9443])),
])
def test_an_allowed_route_is_accepted_and_every_other_is_dropped(tmp_path, web, csrf,
                                                                allowed, rules):
    client = web()
    _configure(client, csrf, mode="secure-default",
               **{f"allow_{route}": "on" for route in allowed})
    assert _applied(tmp_path) == rules


def test_the_recommended_preset_drops_every_route(tmp_path, web, csrf):
    client = web()
    _configure(client, csrf, mode="secure-default",
               **{"allow_meshtastic.tcp-4403": "on"})
    _configure(client, csrf, recommended="yes")
    assert _applied(tmp_path) == _rules(DROP[4403], DROP[9443])


def test_a_refused_submission_leaves_the_applied_ruleset_as_it_was(tmp_path, web, csrf):
    client = web()
    _configure(client, csrf, mode="secure-default",
               **{"allow_meshtastic.tcp-4403": "on"})
    before = (tmp_path / SCRIPT).read_bytes()
    _configure(client, csrf, mode="secure-default", ap_enabled="on",
               **{"allow_meshtastic.tcp-9443": "on"})        # an AP without interface/CIDR
    assert (tmp_path / SCRIPT).read_bytes() == before
    assert _applied(tmp_path) == _rules(ACCEPT[4403], DROP[9443])


def test_the_page_names_the_settings_file_the_rules_cannot_be_built_without(tmp_path, web):
    # red before: the whole Firewall section was missing
    def page():
        r = web().get("/stacks/controller/menu/firewall-row")
        assert r.status_code == 200
        return parse(r.get_data(as_text=True))
    parts = ("firewall-row--policy", "firewall-row--configure")
    whole = page()
    assert all(whole.by_id(p) and whole.find("a", href=f"/stacks/controller/menu/{p}") for p in parts)
    bad = tmp_path / "config/stacks/kiss@r1.toml"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_text("kiss_port = \n")
    doc = page()
    assert f"cannot build the rules from the saved settings: {bad}: " in doc.text
    assert doc.by_id("firewall-apply") and doc.by_id("firewall-row--log")
    # no rows are known: no "no listener is opened", and no form whose empty ticks a save would store
    assert not any(doc.by_id(p) or doc.find("a", href=f"/stacks/controller/menu/{p}") for p in parts)
    assert web().get("/stacks/controller/menu/firewall-row--configure").status_code == 404


# --- Open ports table: the posted rows are the saved rows; less let in over SSH needs the confirm box ---------------

SSH_ROW = {"name": "SSH", "port": "22", "proto": "tcp", "from": "anywhere", "on": True}
WAEV = {"name": "Waev", "port": "8792", "proto": "tcp", "from": "home", "on": True}


def _table(*rows):
    """The table's form fields: each row at its index, then the empty add row."""
    form = {}
    for i, r in enumerate([*rows, {"name": "", "port": "", "proto": "tcp", "from": "home", "on": True}]):
        form.update({f"op_name_{i}": r["name"], f"op_port_{i}": r["port"], f"op_proto_{i}": r["proto"],
                     f"op_from_{i}": r["from"], **({f"op_on_{i}": "on"} if r["on"] else {}),
                     **({f"op_remove_{i}": "on"} if r.get("remove") else {})})
    return form


def _saved_rows(tmp_path):
    from lhpc.core import config
    from lhpc.core.paths import Paths
    return list(config.load_config(Paths(runtime_root=tmp_path)).firewall.open_ports or ())


def _candidate_ports(tmp_path):
    text = (tmp_path / SCRIPT).read_text()
    cand = json.loads(re.search(r"<<'LHPC_EOF_CANDIDATE'\n(.*?)\nLHPC_EOF_CANDIDATE\n", text, re.S).group(1))
    return sorted({(e["proto"], e["port"], e["port_end"]) for e in cand["extra_allow"]})


def test_the_posted_open_port_rows_are_saved_and_rendered(tmp_path, web, csrf):
    client = web()
    outpost = {"name": "Outpost", "port": "8000-8010", "proto": "udp", "from": "anywhere", "on": True}
    _configure(client, csrf, mode="secure-default", **_table(SSH_ROW, WAEV, outpost))
    assert _saved_rows(tmp_path) == [SSH_ROW, WAEV, outpost]
    assert _candidate_ports(tmp_path) == [("tcp", 22, 22), ("tcp", 8792, 8792), ("udp", 8000, 8010)]
    _configure(client, csrf, mode="secure-default",
               **_table(SSH_ROW, {**WAEV, "on": False}, {**outpost, "remove": True}))
    assert _saved_rows(tmp_path) == [SSH_ROW, {**WAEV, "on": False}]          # off row kept, removed row gone
    assert _candidate_ports(tmp_path) == [("tcp", 22, 22)]


def test_switching_off_ssh_needs_the_confirm_box(tmp_path, web, csrf):
    client = web()
    _configure(client, csrf, mode="secure-default", **_table(SSH_ROW, WAEV))
    before = (tmp_path / SCRIPT).read_bytes()
    _configure(client, csrf, mode="secure-default", **_table({**SSH_ROW, "on": False}, WAEV))
    assert (tmp_path / SCRIPT).read_bytes() == before                            # not saved, not rendered
    assert _saved_rows(tmp_path) == [SSH_ROW, WAEV]
    _configure(client, csrf, mode="secure-default", confirm_close_ssh="on", **_table({**SSH_ROW, "on": False}, WAEV))
    assert _saved_rows(tmp_path) == [{**SSH_ROW, "on": False}, WAEV]
    assert _candidate_ports(tmp_path) == [("tcp", 8792, 8792)]


@pytest.mark.parametrize("source", ["anywhere", "0.0.0.0/0"])                    # the word, and the same as a CIDR
def test_the_table_shows_the_rows_and_warns_on_an_open_to_anywhere_row(tmp_path, web, csrf, source):
    client = web()
    outpost = {"name": "Outpost", "port": "8010", "proto": "tcp", "from": source, "on": True}
    old = {"name": "Old", "port": "9000", "proto": "tcp", "from": source, "on": False}
    _configure(client, csrf, mode="secure-default", **_table(SSH_ROW, WAEV, outpost, old))
    r = client.get("/stacks")
    assert r.status_code == 200
    doc = parse(r.get_data(as_text=True))
    table = doc.within(doc.by_id("fw-open-ports"))
    names = [el["value"] for el in table.find("input", type="text") if el["name"].startswith("op_name_")]
    assert names == ["SSH", "Waev", "Outpost", "Old", ""]                         # the rows, then the add row
    flagged = []
    for tr in table.find("tr"):
        row = table.within(tr)
        if row.find("span", class_="fw-anywhere"):
            flagged.append(row.find("input", type="text")[0]["value"])
    assert flagged == ["Outpost"]                              # not SSH, open to anywhere too; not the switched-off row
    red = [el.text for el in doc.find("span", class_="pill-bad")
           if el.text.startswith(("SSH", "Waev", "Outpost", "Old"))]
    assert red == ["Outpost open to anywhere", f"Outpost tcp/8010 ({source})"]    # status chip + Policy pill; SSH not
    assert doc.find("input", type="checkbox", name="confirm_close_ssh")
    # beside the table: SSH's From can be limited like any other row's
    hints = [p.text for p in doc.within(doc.by_id("fw-form")).find("p", class_="muted") if "SSH" in p.text and "From" in p.text]
    assert len(hints) == 1 and all(word in hints[0] for word in ("home", "CIDRs", "log in", "recommended mode")), hints


def _firewall(body):
    doc = parse(body)
    return doc.within(doc.by_id("firewall-row"))


def _switch_form(body):
    """The on/off form of a page and what its button sends."""
    doc = parse(body)
    form, = (f for f in doc.find("form") if doc.within(f).find("input", name="switch"))
    own = doc.within(form)
    assert len(own.find("input", name="switch")) == 1
    return form, {el["name"]: el["value"] for el in own.find("input") + own.find("button")}


def test_the_switch_saves_only_the_switch_and_the_page_shows_the_saved_one(tmp_path, web, csrf):
    """Off and on again keep the other settings; the script the operator would run carries the switch."""
    client = web()
    _configure(client, csrf, mode="secure-default", **{"allow_meshtastic.tcp-4403": "on"})
    rules = _applied(tmp_path)
    page = client.get("/stacks").get_data(as_text=True)
    assert _switch_form(page)[1]["switch"] == "off"
    _configure(client, csrf, switch="off")
    assert '"off": true' in (tmp_path / SCRIPT).read_text()
    page = client.get("/stacks").get_data(as_text=True)
    assert _switch_form(page)[1]["switch"] == "on"
    # the policy table lists rules that do not count now
    assert "Switch off: once that is applied" in _firewall(page).by_id("firewall-row--policy").text
    _configure(client, csrf, switch="on")
    assert _applied(tmp_path) == rules and '"off": true' not in (tmp_path / SCRIPT).read_text()
    r = client.get("/stacks")
    assert r.status_code == 200
    page = r.get_data(as_text=True)
    assert _switch_form(page)[1]["switch"] == "off"
    heads = [th.text for th in _firewall(page).within(_firewall(page).by_id("firewall-row--policy")).find("th")]
    assert "Mode" in heads and "Switch" not in heads


def test_the_panel_says_the_saved_switch_what_off_means_and_who_applies(web):
    """The rendered switch form is sent as it is, to where it says, and its result stands below it; what it says is the
    saved setting, for the live state is the pill's to say."""
    client = web()
    page = client.get("/stacks").get_data(as_text=True)
    for now, then in (("on", "off"), ("off", "on")):
        form, sent = _switch_form(page)
        assert f"Saved setting: {now} ." in form.text and OFF_NOTE in form.text and sent["switch"] == then
        assert form["method"] == "post"
        page = client.post(form["action"], follow_redirects=True, data=sent).get_data(as_text=True)
        result, = _firewall(page).find("div", class_="panel-result")
        assert "firewall settings saved" in result.text
        text = _firewall(page).text
        assert "Run the apply command once" in text and "LHPC applies changes itself" in text
    assert _switch_form(page)[1]["switch"] == "off"                             # on again


def test_an_unknown_switch_position_changes_nothing(tmp_path, web, csrf):
    client = web()
    _configure(client, csrf, mode="secure-default")
    before = (tmp_path / SCRIPT).read_text()
    r = client.post("/firewall/configure", data={"_csrf": csrf(client), "switch": "false"})
    assert r.status_code == 400 and (tmp_path / SCRIPT).read_text() == before


def _confirming_form(page, what):
    """What the named form of the rendered page sends as it stands, and its confirm checkbox."""
    doc = parse(page)
    form, = (f for f in doc.find("form") if (f["action"] or "").endswith("/firewall/configure")
             and any(b.text.strip() == what for b in doc.within(f).find("button")))
    own = doc.within(form)
    box, = own.find("input", name="confirm_close_ssh")
    assert box["type"] == "checkbox" and not box.has_attr("checked") and "Yes, limit or close SSH" in form.text
    sent = {el["name"]: "on" if el["value"] is None else el["value"] for el in own.find("input")
            if el["name"] and (el["type"] != "checkbox" or el.has_attr("checked"))}
    for select in own.find("select"):
        options = doc.within(select).find("option")
        sent[select["name"]] = next((o for o in options if o.has_attr("selected")), options[0])["value"]
    return form, sent


@pytest.mark.parametrize("button, saved", [
    ("Switch on", {"enabled": False, "mode": "secure-default"}),
    ("Use recommended settings", {"enabled": False, "mode": "secure-default"}),
    ("Use recommended settings", {"enabled": True, "mode": "compatibility"}),
    ("Save firewall settings", {"enabled": True, "mode": "compatibility"})])
def test_each_form_that_starts_to_limit_ssh_asks_and_takes_the_confirm(tmp_path, web, button, saved):
    client, paths = web(), Paths(runtime_root=tmp_path)
    row = {"name": "SSH", "port": "22", "proto": "tcp", "from": "home", "on": True}
    save_firewall_config(paths, open_ports=[row], **saved)
    before = load_config(paths).firewall
    form, sent = _confirming_form(client.get("/stacks").get_data(as_text=True), button)
    if button.startswith("Save"):
        sent["mode"] = "secure-default"
    for confirm in ({}, {"confirm_close_ssh": "on"}):
        page = client.post(form["action"], data={**sent, **confirm}, follow_redirects=True).get_data(as_text=True)
        now = load_config(paths).firewall
        if confirm:
            assert (now.enabled, now.mode, now.open_ports) == (True, "secure-default", before.open_ports)
        else:
            assert now == before
        assert ("this limits SSH" in page and "port 22: home" in page) is not bool(confirm)


@pytest.mark.parametrize("shown", [{"ap_enabled": False, "ap_interface": "wlan0", "ap_cidr": "10.42.0.0/24"},
                                   {"ap_enabled": True, "ap_interface": "wlan1", "ap_cidr": "10.42.0.0/24"},
                                   {"ap_enabled": True, "ap_interface": "wlan0", "ap_cidr": "10.43.0.0/24"}],
                         ids=["switched on", "moved to another card", "another address range"])
def test_a_form_opened_before_the_access_point_changed_does_not_take_its_rules_back(tmp_path, web, shown):
    client, paths, pressed = web(), Paths(runtime_root=tmp_path), {"_slot": "slot-fw-save"}
    save_firewall_config(paths, enabled=True, mode="secure-default", **shown)
    form, old = _confirming_form(client.get("/stacks").get_data(as_text=True), "Save firewall settings")
    save_firewall_config(paths, ap_enabled=True, ap_interface="wlan0", ap_cidr="10.42.0.0/24")       # what its switch saves
    before = load_config(paths).firewall
    page = client.post(form["action"], data={**old, **pressed}, follow_redirects=True).get_data(as_text=True)
    assert load_config(paths).firewall == before
    assert "changed after this page was opened. Nothing was saved" in _firewall(page).text
    _form, new = _confirming_form(page, "Save firewall settings")
    page = client.post(form["action"], data={**new, **pressed}, follow_redirects=True).get_data(as_text=True)
    assert "firewall settings saved" in _firewall(page).text and load_config(paths).firewall.ap_enabled


@pytest.mark.parametrize("other", [{"open_ports": [{"name": "Waev", "port": "8792", "proto": "tcp", "from": "home", "on": True}]},
                                   {"allow_endpoints": ["meshtastic.tcp-4403"]}, {"mode": "compatibility"}],
                         ids=["an open port", "direct access", "the mode"])
def test_an_old_firewall_page_does_not_take_back_what_another_window_saved(tmp_path, web, other):
    client, paths, pressed = web(), Paths(runtime_root=tmp_path), {"_slot": "slot-fw-save"}
    save_firewall_config(paths, enabled=True, mode="secure-default")
    form, old = _confirming_form(client.get("/stacks").get_data(as_text=True), "Save firewall settings")
    save_firewall_config(paths, **other)
    before = load_config(paths).firewall
    page = client.post(form["action"], data={**old, **pressed}, follow_redirects=True).get_data(as_text=True)
    assert load_config(paths).firewall == before
    assert "changed after this page was opened. Nothing was saved" in _firewall(page).text
