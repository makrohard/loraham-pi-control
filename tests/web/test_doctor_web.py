"""Doctor on the web: `GET /api/doctor` returns the same findings as `lhpc doctor` as JSON (read-only), and
`GET /doctor/result` renders them as the Doctor fragment (groups with problems open, OK + INFO folded, a verdict,
each badge with its word). Driven on the fixed boxes of tests/doctor_boxes.py: A (errors), B (warnings only),
H (healthy)."""
import json
import re
from urllib.parse import parse_qs, urlsplit

import pytest
from doctor_boxes import BOXES, doctor_box
from htmlq import parse

from lhpc.core.doctor_findings import GROUPS, LINKS, Finding, Fix, as_data
from lhpc.core.service_base import ActionResult

WORD = {"ok": "OK", "info": "INFO", "warn": "WARN", "err": "ERR"}
TASK_OPS = ("build", "install", "update")                            # the fixes the web runs as /action tasks
REPAIR_FORM = ("/doctor/repair-integration", None, None, True, "Repair")   # posts only the confirmation
REISSUE_NOTE = ("After it, a browser that uses this certificate must import the new bundle to connect again; the bundle "
                "downloads only on the box itself.")
FORM_ACTION = {**dict.fromkeys(TASK_OPS, "/action"), "reissue": "/webserver/cert",
               "repair-integration": REPAIR_FORM[0]}                 # every fix the web posts
LINK_NAMES = {"operator": "Global operator callsign", "gps": "Position (GPS)",
              "install-stacks": "Install › Install Stacks", "firewall": "Firewall › Apply & commands",
              "hardware-usb": "Hardware › USB setup"}


def _box(web, monkeypatch, tmp_path, name):
    """(test client, the service, the data of one direct doctor run as JSON reads it)."""
    svc = doctor_box(monkeypatch, tmp_path, name)
    return web(service_factory=lambda: svc), svc, json.loads(json.dumps(svc.doctor().data))


def _tree(root):
    return {str(p): (p.stat().st_size, p.stat().st_mtime_ns) for p in sorted(root.rglob("*"))}


def _words(text):
    return " ".join(text.split())


def test_api_doctor_returns_the_findings_and_writes_nothing(web, monkeypatch, tmp_path):
    client, svc, data = _box(web, monkeypatch, tmp_path, "A")
    calls = []
    real = svc.doctor
    monkeypatch.setattr(svc, "doctor", lambda: calls.append(1) or real())
    before = _tree(tmp_path)

    r = client.get("/api/doctor")
    assert r.status_code == 200
    j = r.get_json()
    assert set(j) == {"ok", "summary", "ran_at", "findings", "install_cmds"}
    assert j["findings"] == data["findings"] and j["ok"] is False and j["summary"] == real().summary
    assert j["install_cmds"] == data["install_cmds"] != [], "box A shows the install block; the JSON carries it"
    assert re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d UTC", j["ran_at"])
    assert calls == [1]
    assert client.post("/api/doctor").status_code == 405
    assert calls == [1] and _tree(tmp_path) == before


@pytest.mark.parametrize("name", ["A", "B", "H"])
def test_doctor_result_renders_groups_verdict_and_badges(web, monkeypatch, tmp_path, name):
    client, _svc, data = _box(web, monkeypatch, tmp_path, name)
    found = data["findings"]
    sevs = {f["severity"] for f in found}
    assert {"A": "err" in sevs, "B": "warn" in sevs and "err" not in sevs,
            "H": not sevs & {"warn", "err"}}[name], sevs              # each box is the case it stands for
    r = client.get("/doctor/result")
    assert r.status_code == 200
    doc = parse(r.get_data(as_text=True))

    rank = {}
    for gid in dict.fromkeys(f["group"] for f in found):
        fs = [f for f in found if f["group"] == gid]
        problems = [f for f in fs if f["severity"] in ("warn", "err")]
        rest = [f for f in fs if f["severity"] in ("ok", "info")]
        el = doc.by_id(f"doctor-group-{gid}")
        assert el.has_attr("open") == bool(problems), gid
        group = doc.within(el)
        rank[gid] = 2 if "err" in {f["severity"] for f in fs} else 1 if problems else 0
        uls = group.find("ul", class_="doctor-problems")
        assert len(uls) == (1 if problems else 0), gid
        _same(group, group.within(uls[0]).find("li", class_="doctor-finding") if uls else [], problems)
        folds = group.find("details", class_="doctor-rest")
        assert len(folds) == (1 if rest else 0), gid
        if rest:
            fold = group.within(folds[0])
            assert not folds[0].has_attr("open"), gid
            n_ok, n_info = (sum(f["severity"] == s for f in rest) for s in ("ok", "info"))
            label = " · ".join([f"{n_ok} OK"] * bool(n_ok) + [f"{n_info} INFO"] * bool(n_info))
            assert fold.find("summary")[0].text == label, gid
            _same(fold, fold.find("li", class_="doctor-finding"), rest)
    shown = [el["id"].removeprefix("doctor-group-") for el in doc.find("details", class_="doctor-group")]
    assert shown == sorted((g for g in GROUPS if g in rank), key=lambda g: -rank[g])   # ERR, WARN, rest; each in GROUPS order

    verdict = doc.find("p", class_="doctor-verdict")[0].text
    errs = [f["text"].split(": ", 1)[0] for f in found if f["severity"] == "err"]
    if errs:
        assert verdict == "Needs attention: " + ", ".join(errs)
    elif "warn" in sevs:
        n = sum(f["severity"] == "warn" for f in found)
        assert verdict == f"{n} warning{'s' if n != 1 else ''}, nothing failing"
    else:
        assert verdict == "No problems found"
    links = [a["href"] for p in doc.find("p", class_="doctor-install") for a in doc.within(p).find("a")]
    assert links == (["/stacks/controller/menu/controller-system-deps"] if data["install_cmds"] else [])
    if name == "A":
        assert doc.find("div", class_="doctor-fix-slot"), "box A has run fixes: the slot check is not vacuous"


def _same(scope, items, findings):
    """The rendered finding items are `findings` in doctor's order: the badge holds the severity's word, the line
    its text and `more` lines, and each run fix has its empty fix slot under it."""
    assert [i["data-key"] for i in items] == [f["key"] for f in findings]
    for li, f in zip(items, findings, strict=True):
        item = scope.within(li)
        assert item.find("span", class_="badge")[0].text == WORD[f["severity"]]
        head = _words(" ".join([WORD[f["severity"]], f["text"], *f["more"]]))
        assert _words(li.text)[:len(head)] == head, f["key"]                # the fixes follow the line
        slots = [d["data-fix-slot"] for d in item.find("div", class_="doctor-fix-slot")]
        assert slots == [":".join(x["action"]) for x in f["fixes"] if x["kind"] == "run"], f["key"]
        _fixes(item, f)


def _fixes(item, f):
    """Each fix of finding f renders as its kind: build/install/update as a form posting that /action op on the stack
    of Fix.action, with the "starts a task" line; a reissue as a busy form posting op reissue of its label to
    /webserver/cert; every run or copy command as a copy box of the exact command; a link as its page's name. No
    other form."""
    acts = [x["action"] for x in f["fixes"] if x["kind"] == "run"]
    tasks = [a for a in acts if a[0] in TASK_OPS]
    forms = [(fm["action"], item.within(fm).field_default("op"),
              item.within(fm).field_default("target") or item.within(fm).field_default("label"),
              fm.has_attr("data-busy-form"), item.within(fm).find("button")[0].text) for fm in item.find("form")]
    assert forms == [REPAIR_FORM if a[0] == "repair-integration" else
                     (FORM_ACTION[a[0]], *a, a[0] == "reissue", f"{a[0].capitalize()} {a[1]}")
                     for a in acts if a[0] in FORM_ACTION], f["key"]
    for fm in item.find("form"):                     # a reissue revokes, a repair rewrites units: a ticked box first
        ticks = [(i["name"], i["value"], i.has_attr("required")) for i in item.within(fm).find("input", type="checkbox")]
        assert ticks == ([] if fm["action"] == "/action" else [("confirmed", "yes", True)]), f["key"]
        assert (REISSUE_NOTE in item.within(fm).text) == (fm["action"] == "/webserver/cert"), f["key"]
    notes = [p.text for p in item.find("p", class_="doctor-fix-note")]
    assert notes == ["starts a task: press Run again when it has finished"] * len(tasks), f["key"]
    boxes = [_words(pre.text) for pre in item.find("pre", class_="next")]
    assert boxes == [_words(x["target"]) for x in f["fixes"] if x["kind"] != "link"], f["key"]
    names = [p.text for p in item.find("p", class_="doctor-fix-link")]
    assert names == [LINK_NAMES[x["target"]] for x in f["fixes"] if x["kind"] == "link"], f["key"]


def _console(web, monkeypatch, tmp_path, name, **swap):
    """(test client of the fake console, whose doctor is box `name`'s and whose other service calls `swap` replaces;
    that box's doctor data). The box's own service builds no controller levels, so links need the console."""
    box = doctor_box(monkeypatch, tmp_path, name)

    def guard(svc):
        for attr, fn in {"doctor": box.doctor, **swap}.items():
            setattr(svc, attr, fn)
        return svc
    return web(guard=guard), json.loads(json.dumps(box.doctor().data))


def _links(doc):
    """{shown name: [hrefs]} of the fragment's link fixes."""
    out = {}
    for p in doc.find("p", class_="doctor-fix-link"):
        out.setdefault(p.text, []).extend(a["href"] for a in doc.within(p).find("a"))
    return out


@pytest.mark.parametrize("name", BOXES)
def test_doctor_fixes_post_only_task_ops_copy_the_rest_and_link_live_pages(web, monkeypatch, tmp_path, name):
    client, data = _console(web, monkeypatch, tmp_path, name)
    doc = parse(client.get("/doctor/result").get_data(as_text=True))
    forms = doc.find("form")
    for fm in forms:                                                # no sudo or copy command is ever posted
        op = doc.within(fm).field_default("op") or "repair-integration"   # the repair posts no op field
        assert (fm["action"], fm["method"]) == (FORM_ACTION.get(op), "post"), op
    ids = [pre["id"] for pre in doc.find("pre", class_="next")]
    assert len(ids) == len(set(ids))
    assert sorted(b["data-copy"] for b in doc.find("button", class_="copybtn")) == sorted(ids)
    links = _links(doc)
    assert set(links) == {LINK_NAMES[x["target"]] for f in data["findings"] for x in f["fixes"] if x["kind"] == "link"}
    for shown, hrefs in links.items():                              # every page this console has: linked and live
        assert hrefs, shown
        for href in hrefs:
            assert client.get(href.split("#")[0]).status_code == 200, href
    kinds = {x["kind"] for f in data["findings"] for x in f["fixes"]}
    if name == "A":
        assert kinds == {"run", "copy", "link"} and forms, "box A holds every fix kind: the checks are not vacuous"


def test_a_doctor_task_form_as_rendered_hands_its_op_and_stack_to_the_action_route(web, monkeypatch, tmp_path):
    """Each build/install/update fix form of the fragment (box A has an install and an update), posted with exactly
    its rendered fields, reaches /action: the route plans that op on that stack (its confirm step, as every
    Install/Update button) and its confirm form carries the same op and stack."""
    planned = []

    def plan(op, target, apply=False, **_k):
        planned.append((op, target, apply))
        return ActionResult(True, f"{op} plan for {target}")
    client, data = _console(web, monkeypatch, tmp_path, "A", run_action=plan)
    doc = parse(client.get("/doctor/result").get_data(as_text=True))
    tasks = [fm for fm in doc.find("form") if fm["action"] == "/action"]
    want = sorted(tuple(x["action"]) for f in data["findings"] for x in f["fixes"]
                  if x["kind"] == "run" and x["action"][0] in TASK_OPS)
    assert want == [("install", "alpha"), ("install", "alpha"), ("update", "alpha")]
    assert sorted((doc.within(fm).field_default("op"), doc.within(fm).field_default("target")) for fm in tasks) == want
    for fm in tasks:
        fields = {i["name"]: i["value"] for i in doc.within(fm).find("input")}
        assert fields["_csrf"], "the form renders its CSRF token"
        planned.clear()
        r = client.post("/action", data=fields)
        assert r.status_code == 200, r.status_code
        assert planned == [(fields["op"], fields["target"], False)]
        confirm = parse(r.get_data(as_text=True))
        assert (confirm.field_default("op"), confirm.field_default("target"), confirm.field_default("confirmed")) \
            == (fields["op"], fields["target"], "yes")


def test_a_doctor_link_to_a_level_this_console_lacks_shows_its_name_only(web, monkeypatch, tmp_path):
    def no_gps_view():
        raise OSError("gps view unreadable")                        # the console then registers no GPS level
    client, _data = _console(web, monkeypatch, tmp_path, "A", gps_view=no_gps_view)
    links = _links(parse(client.get("/doctor/result").get_data(as_text=True)))
    assert links["Position (GPS)"] == [] and client.get("/stacks/controller/menu/gps-row").status_code == 404
    assert links["Global operator callsign"] == ["/stacks/controller/menu/operator-callsign"]   # the others stay linked


def test_every_doctor_link_id_renders_as_a_named_link(web, monkeypatch, tmp_path):
    """A finding linking every id doctor may name: the fragment shows each page's name with its link (an id the web
    does not map fails the route)."""
    every = Finding("system", "links", "warn", "links: every page", fixes=tuple(Fix("link", i) for i in LINKS))
    client, _data = _console(web, monkeypatch, tmp_path, "A",
                             doctor=lambda: ActionResult(True, "doctor", data=as_data([every], [])))
    r = client.get("/doctor/result")
    assert r.status_code == 200 and set(LINK_NAMES) == set(LINKS)
    links = _links(parse(r.get_data(as_text=True)))
    assert set(links) == set(LINK_NAMES.values()) and all(links.values()), links
    assert links["Hardware › USB setup"] == ["/hardware#usb-setup"]                 # the section, not only the page
    assert links["Install › Install Stacks"] == ["/auto-install"]                   # the level's own page (OWN_PAGES)


def _counting(web):
    """A test client whose service counts doctor runs (the real doctor never runs)."""
    calls = []

    def doctor():
        calls.append(1)
        raise AssertionError("the page ran doctor")

    def guard(svc):
        svc.doctor = doctor
        return svc
    return web(guard=guard), calls


def _level(doc):
    """(the Doctor level <details>, its output element, the level a menu page frame names or None). The output starts
    with a Run button, so a level a script opened (hash link, reopen) can still run doctor."""
    level = doc.by_id("controller-doctor")
    frame = doc.find("div", class_="menupage")
    out = doc.within(level).find("div", class_="doctor-out")[0]
    assert [b.text for b in doc.within(out).find("button", class_="doctor-rerun")] == ["Run"]
    return level, out, frame[0]["data-level"] if frame else None


def test_the_apps_page_never_runs_doctor_and_never_opens_its_level(web):
    client, calls = _counting(web)
    client.set_cookie("lhpc_open", "controller-row")                 # the open-state restore of the controller row
    for path in ("/stacks", "/stacks?open=controller-doctor", "/stacks?open=controller-row"):
        r = client.get(path)
        assert r.status_code == 200, path
        level, out, frame = _level(parse(r.get_data(as_text=True)))   # anchor: the level is on the page
        assert not level.has_attr("open") and frame is None, path
        assert out["data-src"] == "/doctor/result", path
    assert calls == []


def test_the_doctor_page_opens_the_level_and_names_it_to_run(web):
    client, calls = _counting(web)
    level, out, frame = _level(parse(client.get("/stacks/controller/menu/controller-doctor").get_data(as_text=True)))
    assert level.has_attr("open") and frame == "controller-doctor" and out["data-src"] == "/doctor/result"
    level, out, frame = _level(parse(client.get("/stacks/controller/menu/controller-row").get_data(as_text=True)))
    assert not level.has_attr("open") and frame == "controller-row"     # the row's page holds it closed: no run
    assert calls == []                                               # the page's script fetches the result


def _reissuing(web, result):
    """(test client of the fake console whose cert reissue returns `result`, the passphrases it was given)."""
    given = []

    def reissue(label, passphrase, accept_unverified=False):
        given.append((label, passphrase))
        return result

    def guard(svc):
        svc.webserver_cert_reissue = reissue
        return svc
    return web(guard=guard), given


def _reissue(client, csrf, confirmed=True, **environ):
    """POST Doctor's reissue of "phone" (the revocation confirmed or not) -> (the redirect's path, its query)."""
    data = {"_csrf": csrf(client), "op": "reissue", "label": "phone", **({"confirmed": "yes"} if confirmed else {})}
    r = client.post("/webserver/cert", data=data, environ_base=environ)
    assert r.status_code == 302, r.status_code
    loc = urlsplit(r.headers["Location"])
    return loc.path, parse_qs(loc.query)


def _fix_block(client, path, query, **environ):
    """(GET response of the Doctor page the reissue returned to, its fix block's parsed scope or None)."""
    r = client.get(path, query_string={k: v[0] for k, v in query.items()}, environ_base=environ)
    assert r.status_code == 200
    doc = parse(r.get_data(as_text=True))
    blocks = doc.find("div", class_="doctor-fix-result")
    assert len(blocks) <= 1
    return r, doc, (blocks[0], doc.within(blocks[0])) if blocks else None


def _banner(scope):
    """(severity class, title) of the fix block's result banner."""
    b, = scope.find("div", class_="panel-result")
    return next(c for c in b.classes if c.startswith("depnote-")), scope.find("strong", class_="bnr-title")[0].text


def test_doctor_reissue_needs_the_csrf_token(web):
    client, given = _reissuing(web, ActionResult(True, "reissued"))
    assert client.post("/webserver/cert", data={"op": "reissue", "label": "phone"}).status_code == 400
    assert given == []


def test_doctor_reissue_shows_its_result_and_the_passphrase_once_on_the_doctor_page(web, csrf):
    client, given = _reissuing(web, ActionResult(True, "reissued client certificate 'phone'; proxy reloaded",
                                                 details=["serial 0A issued", "serial 09 revoked"]))
    path, query = _reissue(client, csrf)
    assert len(given) == 1, given
    (label, pw), = given
    assert path == "/stacks/controller/menu/controller-doctor" and query["fix"] == ["reissue:phone"] and label == "phone"
    assert query["pw"] != [pw]                                       # the URL carries a nonce, never the passphrase
    with client.session_transaction() as sess:
        assert pw not in repr(dict(sess))                            # nor does the readable session cookie
    r, doc, (block, scope) = _fix_block(client, path, query)
    assert block["data-fix"] == "reissue:phone" and r.headers["Cache-Control"] == "no-store"
    summary = ("reissued client certificate 'phone'; proxy reloaded. The one-time passphrase is shown below; "
               "record it now.")
    assert _banner(scope) == ("depnote-ok", summary)
    lines = [li.text for li in scope.find("li")]
    assert summary in scope.text and lines[:2] == ["serial 0A issued", "serial 09 revoked"]
    assert [c.text for c in scope.find("code", class_="doctor-passphrase")] == [pw]
    assert [a["href"] for a in scope.find("a")] == ["/webserver/cert/phone/download"]   # loopback: the download
    assert "Bundle ready — download it now from this loopback session." in scope.text
    assert doc.find("code", id="one-time-passphrase") == [] and pw not in doc.text.replace(pw, "", 1)  # shown once
    assert any(re.fullmatch(r"/static/confirm\.js\?v=[0-9a-f]{12}", s["src"] or "") for s in doc.find("script"))   # rule-10: a versioned URL: the fixed path and a generated file hash
    _r, doc2, block2 = _fix_block(client, path, query)               # the same URL again: nothing left to show
    assert block2 is None and doc2.by_id("controller-doctor") and pw not in doc2.text


def test_only_the_doctor_page_takes_the_passphrase(web, csrf):
    client, given = _reissuing(web, ActionResult(True, "reissued"))
    path, query = _reissue(client, csrf)
    client.get("/stacks/controller/menu/controller-row", query_string={"pw": query["pw"][0]})   # another level's page
    _r, _doc, (_block, scope) = _fix_block(client, path, query)
    assert [c.text for c in scope.find("code", class_="doctor-passphrase")] == [given[0][1]]


def test_doctor_reissue_from_a_remote_peer_offers_no_download(web, csrf):
    client, given = _reissuing(web, ActionResult(True, "reissued client certificate 'phone'"))
    far = {"REMOTE_ADDR": "203.0.113.5"}
    path, query = _reissue(client, csrf, **far)
    _r, _doc, (_block, scope) = _fix_block(client, path, query, **far)
    assert scope.find("a") == [] and [c.text for c in scope.find("code", class_="doctor-passphrase")] == [given[0][1]]
    assert "a NEW bundle can be downloaded only from a loopback session" in scope.text


def test_doctor_reissue_needs_the_revocation_confirmed(web, csrf):
    client, given = _reissuing(web, ActionResult(True, "reissued"))
    path, query = _reissue(client, csrf, confirmed=False)
    assert given == [] and query == {"fix": ["reissue:phone"]}
    _r, _doc, (_block, scope) = _fix_block(client, path, query)
    assert _banner(scope) == ("depnote-bad", "Confirm the revocation first; nothing was changed.")


def test_a_refused_doctor_reissue_shows_the_refusal_and_no_passphrase(web, csrf):
    client, given = _reissuing(web, ActionResult(False, "no client certificate 'phone'"))
    path, query = _reissue(client, csrf)
    assert len(given) == 1, given
    assert "pw" not in query and query["fix"] == ["reissue:phone"]
    _r, _doc, (_block, scope) = _fix_block(client, path, query)
    assert _banner(scope) == ("depnote-bad", "no client certificate 'phone'")
    assert scope.find("code", class_="doctor-passphrase") == []


def test_a_reissue_whose_reload_failed_still_shows_the_new_bundles_passphrase(web, csrf):
    client, given = _reissuing(web, ActionResult(False, "reissued client certificate 'phone'; proxy reload failed",
                                                 data={"bundle_created": True}))
    path, query = _reissue(client, csrf)
    assert "pw" in query
    r, _doc, (_block, scope) = _fix_block(client, path, query)
    assert _banner(scope)[0] == "depnote-bad" and "proxy reload failed" in _banner(scope)[1]
    assert r.headers["Cache-Control"] == "no-store"
    assert [c.text for c in scope.find("code", class_="doctor-passphrase")] == [given[0][1]]


def _repairing(web, result):
    """(test client of the fake console whose integration repair returns `result`, the (restart, bus_check) flags it
    was given)."""
    given = []

    def repair(*, restart=True, bus_check=False):
        given.append((restart, bus_check))
        return result

    def guard(svc):
        svc.self_update_repair_integration = repair
        return svc
    return web(guard=guard), given


def _repair(client, data):
    """POST Doctor's repair with form `data` -> the fix block's parsed scope on the Doctor page it returned to."""
    r = client.post("/doctor/repair-integration", data=data)
    assert r.status_code == 302, r.status_code
    loc = urlsplit(r.headers["Location"])
    query = parse_qs(loc.query)
    assert loc.path == "/stacks/controller/menu/controller-doctor" and query == {"fix": ["repair-integration"]}
    _r, _doc, (block, scope) = _fix_block(client, loc.path, query)
    assert block["data-fix"] == "repair-integration"
    return scope


def test_doctor_repair_needs_the_csrf_token(web):
    client, given = _repairing(web, ActionResult(True, "repaired"))
    assert client.post("/doctor/repair-integration", data={"confirmed": "yes"}).status_code == 400
    assert given == []


def test_doctor_repair_needs_the_unit_rewrite_confirmed(web, csrf):
    client, given = _repairing(web, ActionResult(True, "repaired"))
    scope = _repair(client, {"_csrf": csrf(client)})
    assert given == [] and _banner(scope) == ("depnote-bad", "Confirm the unit rewrite first; nothing was changed.")


@pytest.mark.parametrize("ok", [True, False])
def test_doctor_repair_keeps_the_console_running_and_shows_every_line(web, csrf, ok):
    summary = ("Web + one-click updater integration installed/repaired." if ok
               else "Could not enable the web service; not proceeding.")
    details = ["lhpc-web.service: rewritten", "lhpc-updater.path: enabled", "linger: enabled"]
    client, given = _repairing(web, ActionResult(ok, summary, details=details))
    scope = _repair(client, {"_csrf": csrf(client), "confirmed": "yes"})
    assert given == [(False, True)]          # no restart (this console answers the page); refused if bus-blocked
    assert _banner(scope) == ("depnote-ok" if ok else "depnote-bad", summary)
    assert [li.text for li in scope.find("li")] == details
