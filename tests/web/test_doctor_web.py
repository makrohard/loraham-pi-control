"""Doctor on the web: `GET /api/doctor` returns the same findings as `lhpc doctor` as JSON (read-only), and
`GET /doctor/result` renders them as the Doctor fragment (groups with problems open, OK + INFO folded, a verdict,
each badge with its word). Driven on the fixed boxes of tests/doctor_boxes.py: A (errors), B (warnings only),
H (healthy)."""
import json
import re

import pytest
from doctor_boxes import BOXES, doctor_box
from htmlq import parse

from lhpc.core.doctor_findings import GROUPS

WORD = {"ok": "OK", "info": "INFO", "warn": "WARN", "err": "ERR"}
TASK_OPS = ("build", "install", "update")                            # the fixes the web runs as /action tasks
LINK_NAMES = {"operator": "Global operator callsign", "gps": "Position (GPS)", "install-stacks": "Install",
              "firewall": "Firewall › Apply & commands", "hardware-usb": "Hardware › USB setup"}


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
    of Fix.action, with the "starts a task" line; every run or copy command as a copy box of the exact command; a
    link as its page's name. No other form."""
    tasks = [x["action"] for x in f["fixes"] if x["kind"] == "run" and x["action"][0] in TASK_OPS]
    forms = [(fm["action"], item.within(fm).field_default("op"), item.within(fm).field_default("target"))
             for fm in item.find("form")]
    assert forms == [("/action", op, stack) for op, stack in tasks], f["key"]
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
        assert (fm["action"], fm["method"], doc.within(fm).field_default("op") in TASK_OPS) == ("/action", "post", True)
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


def test_a_doctor_link_to_a_level_this_console_lacks_shows_its_name_only(web, monkeypatch, tmp_path):
    def no_gps_view():
        raise OSError("gps view unreadable")                        # the console then registers no GPS level
    client, _data = _console(web, monkeypatch, tmp_path, "A", gps_view=no_gps_view)
    links = _links(parse(client.get("/doctor/result").get_data(as_text=True)))
    assert links["Position (GPS)"] == [] and client.get("/stacks/controller/menu/gps-row").status_code == 404
    assert links["Global operator callsign"] == ["/stacks/controller/menu/operator-callsign"]   # the others stay linked


def test_every_doctor_link_id_names_a_page():
    from lhpc.adapters.web.app import _DOCTOR_LINKS
    from lhpc.core.doctor_findings import LINKS
    assert set(_DOCTOR_LINKS) == set(LINKS) == set(LINK_NAMES)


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
    """(the Doctor level <details>, its output element, the level a menu page frame names or None)."""
    level = doc.by_id("controller-doctor")
    frame = doc.find("div", class_="menupage")
    return level, doc.within(level).find("div", class_="doctor-out")[0], frame[0]["data-level"] if frame else None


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
