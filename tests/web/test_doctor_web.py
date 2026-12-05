"""Doctor on the web: `GET /api/doctor` returns the same findings as `lhpc doctor` as JSON (read-only), and
`GET /doctor/result` renders them as the Doctor fragment (groups with problems open, OK + INFO folded, a verdict,
each badge with its word). Driven on the fixed boxes of tests/doctor_boxes.py: A (errors), B (warnings only),
H (healthy)."""
import json
import re

import pytest
from doctor_boxes import doctor_box
from htmlq import parse

WORD = {"ok": "OK", "info": "INFO", "warn": "WARN", "err": "ERR"}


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

    order = []
    for gid in dict.fromkeys(f["group"] for f in found):
        fs = [f for f in found if f["group"] == gid]
        problems = [f for f in fs if f["severity"] in ("warn", "err")]
        rest = [f for f in fs if f["severity"] in ("ok", "info")]
        el = doc.by_id(f"doctor-group-{gid}")
        assert el.has_attr("open") == bool(problems), gid
        group = doc.within(el)
        order.append((doc.index(el), 2 if "err" in {f["severity"] for f in fs} else 1 if problems else 0))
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
    assert [rank for _i, rank in sorted(order)] == sorted((rank for _i, rank in order), reverse=True)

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
        assert _words(li.text) == _words(" ".join([WORD[f["severity"]], f["text"], *f["more"]]))
        slots = [d["data-fix-slot"] for d in item.find("div", class_="doctor-fix-slot")]
        assert slots == [":".join(x["action"]) for x in f["fixes"] if x["kind"] == "run"], f["key"]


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
