"""The browser demo answers: no button of it, pressed as the page offers it (nothing typed or ticked), answers with an
error; with stacks running, only the buttons that start and end processes are pressed. Each dictionary that a demo class
makes by hand has the keys of the one lhpc makes.

Each child interpreter boots the demo as the browser page does (demo/lhpc_demo/bridge.py) in its own runtime root and refuses
processes, signals, threads and connections as the browser does, so the test process changes no sys.path, os.environ or sys.modules."""
import json
import os
import subprocess
import sys

import pytest
import repo_paths

REPO = repo_paths.REPO

_BOOT = r'''
import copy, json, os, re, shutil, socket, subprocess, sys, threading
from urllib.parse import parse_qs, urljoin, urlsplit

_real_kill = os.kill
def _refuse(*_a, **_k):
    raise OSError(138, "Not supported")
def _kill(pid, sig):                                         # a process may ask after itself, and no more
    return _real_kill(pid, 0) if (pid, sig) == (os.getpid(), 0) else _refuse()
_start = threading.Thread.start
def _no_thread(self):
    raise RuntimeError("can't start new thread")
subprocess.Popen.__init__ = os.fork = os.killpg = socket.socket.connect = _refuse
os.kill = _kill
threading.Thread.start = _no_thread

import htmlq
import lhpc_demo.app as demo_app
from lhpc_demo import bridge

errors, _build = [], demo_app.build_app
def _built(service=None):
    app, svc = _build(service)
    app.config["SESSION_COOKIE_SECURE"] = False
    app.log_exception = lambda info: errors.append(f"{info[0].__name__}: {info[1]}")
    return app, svc
bridge.build_app = _built
bridge.boot()
svc = bridge._svc

def reset():
    global svc
    bridge.reset_state()
    svc = bridge._svc                                        # the box booted again

def ask(method, path, form=None, follow=True):
    """One page or button as the browser asks it: (status, page or None). Without `follow`, a redirect is the answer."""
    if not follow:
        r = bridge._client.post(path, data=form)
        return r.status_code, htmlq.parse(r.get_data(as_text=True)) if r.mimetype == "text/html" else None
    try:
        r = json.loads(bridge.handle(method, path, json.dumps(form) if form else ""))
    except Exception as e:                                   # the page gets no answer at all
        errors.append(f"bridge.handle: {type(e).__name__}: {e}")
        return 500, None
    return r["status"], htmlq.parse(r["body"]) if "html" in r["ctype"] else None

def fields(doc, form):
    """What the browser sends of `form` without a button: its controls, and those elsewhere that name it."""
    here, out = doc.within(form), {}
    named = [e for t in ("input", "select", "textarea") for e in doc.find(t, form=form["id"])] if form["id"] else []
    for e in [e for t in ("input", "select", "textarea") for e in here.find(t)] + named:
        if not e["name"] or e.has_attr("disabled") or e["type"] in ("submit", "button", "file"):
            continue
        if e["type"] in ("checkbox", "radio") and not e.has_attr("checked") and not e.has_attr("required"):
            continue
        out[e["name"]] = (e.text if e.tag == "textarea" else e["value"] if e.tag == "input"
                          else doc.within(e).field_default(e["name"])) or ("on" if e["type"] == "checkbox" else "")
    return out

def buttons(doc):
    """Every button a visitor can press on a page: (action, what it sends)."""
    out = []
    for form in doc.find("form"):
        if (form["method"] or "get").lower() != "post":
            continue
        named = doc.find("button", form=form["id"]) if form["id"] else []
        for b in doc.within(form).find("button") + named:
            if not b.has_attr("disabled") and (b["type"] or "submit") == "submit":
                out.append((b["formaction"] or form["action"] or "", {**fields(doc, form),
                                                                     **({b["name"]: b["value"] or ""} if b["name"] else {})}))
    return out
'''

_CRAWL = _BOOT + r'''
STATE = sys.argv[1]
if STATE == "running":
    for sid, band in (("graywolf", "433"), ("meshcore", "868")):
        assert svc.run_action("start", sid, apply=True, stop_owners=True, band=band).ok
    for part in ("loraham-kiss-serial", "meshcore-webui"):   # an optional part has a Kill button of its own
        assert svc.run_action("start", part, apply=True).ok
elif STATE == "ap":                                          # out of range of its preferred network: it can be retried
    assert svc.network_prefer(uuid=svc._nm.find("demo-wifi")["connection.uuid"], on=True).ok
    svc._nm.up(svc._nm.find("lhpc-ap"))
    svc._net_view_invalidate()

ROWS = ["/stacks/controller/menu/controller-row",
        *(f"/stacks/{s.id}/menu/stackrow-{s.id}" for s in svc.stacks() if s.id != "loraham-pi-control")]

def page_key(url):
    # The page a link opens; None where another page holds its buttons: a menu is on its owner's row page, which the Apps
    # page (/stacks, whatever its query opens) shows too, and a log window is the same for every log.
    u = urlsplit(url)
    if u.path.startswith(("/api/", "/static/")) or "/menu/" in u.path and u.path not in ROWS:
        return None
    if u.path in ("/stacks", "/stacks/menus") or u.path.startswith("/logs/"):
        return re.sub("^/logs/.*", "/logs", u.path), ()
    return u.path, u.query if u.path.startswith("/kill/") else tuple(sorted(parse_qs(u.query)))

def failed(status):
    return status >= 400

todo = ROWS[:1] if STATE == "ap" else ["/", "/stacks", "/hardware", *ROWS]
seen, found, bad = set(), {}, []
while todo:
    url = todo.pop(0)
    key = page_key(url)
    if key is None or key in seen:
        continue
    seen.add(key)
    errors.clear()
    status, doc = ask("GET", url)
    if failed(status):
        bad.append([STATE, "GET", url, status, list(errors)])
    if doc is None:
        continue
    if STATE != "ap":
        todo += [urljoin(url, a["href"]) for a in doc.find("a") if (a["href"] or "").startswith(("/", "?"))]
    for action, sent in buttons(doc):
        same = json.dumps([action.partition("?")[0], {k: v for k, v in sent.items() if k not in ("_csrf", "return", "_slot")}],
                          sort_keys=True)
        found.setdefault(same, (action or url, sent))

root = os.environ["LHPC_RUNTIME_ROOT"]
shutil.copytree(root, root + ".was", symlinks=True)
def files():
    found = {os.path.join(d, n): os.lstat(os.path.join(d, n)) for d, dirs, names in os.walk(root) for n in (*dirs, *names)}
    return {path: (st.st_size, st.st_mtime_ns) for path, st in found.items()}
files_was = files()
def model():
    return svc._demo, svc._nm._profiles, svc._nm._active, svc._nginx_listens, svc._radio_sets
was = copy.deepcopy(model())
with bridge._client.session_transaction() as s:
    session_was = dict(s)
posted = set()
def put_back():
    # The box as the page showed it: its files (settings, hardware list, preferred network), the model, the session.
    if files() != files_was:                                 # not after every button: a rewrite waits for the disk
        shutil.rmtree(root)
        shutil.copytree(root + ".was", root, symlinks=True)
    svc._demo, svc._nm._profiles, svc._nm._active, svc._nginx_listens, svc._radio_sets = copy.deepcopy(was)
    with bridge._client.session_transaction() as s:
        s.clear()
        s.update(session_was)
    svc._invalidate_config()
    svc.invalidate_snapshot()
    svc._net_scan_cache = ((), 0.0)
    svc._net_view_invalidate()

NAMES = {i for s in svc.stacks() for i in (s.id, *(c.id for c in s.components))}
def kind_of(path, sent):
    # An upper-case part is a radio setting's name.
    return "/".join("*" if p in NAMES or p.isupper() else p for p in path.split("/")), sent.get("op"), "confirmed" in sent
followed = set()
def press(action, sent, pressed=()):
    # A kind of button is pressed once as the browser does: from its page, and on to the page it leads to. The same button
    # of another stack or component is only posted, and the redirect is its answer (a page takes about a second).
    path = action.partition("?")[0]
    kind = kind_of(path, sent)
    errors.clear()
    follow = kind not in followed
    if not follow:
        sent = {k: v for k, v in sent.items() if k != "return"}
    status, doc = ask("POST", action, sent, follow)
    followed.add(kind)
    posted.add(path + (" " + sent["op"] if "op" in sent else ""))
    if failed(status):
        bad.append([STATE, "POST", action, {k: v for k, v in sent.items() if k != "_csrf"}, status, list(errors)])
    # A confirm page asks again for the same action; its button goes on to the end.
    for a, s in buttons(doc) if doc is not None and "confirmed" not in sent else ():
        if a.partition("?")[0] == path and "confirmed" in s and (a, len(s)) not in pressed:
            press(a, s, (*pressed, (a, len(s))))
            break

CHANGED = {"idle": "/", "running": ("/action", "/kill/"), "ap": "/network/"}
for action, sent in found.values():
    if not action.startswith(CHANGED[STATE]):
        continue                                             # it does what it does on the idle box
    put_back()
    press(action, sent)
print(json.dumps({"posted": sorted(posted), "bad": bad}))
'''


_VIEWS = _BOOT + r'''
import inspect
from dataclasses import replace
from unittest.mock import create_autospec
from lhpc.core import radios
from lhpc.core.services import ControllerService
from lhpc.core.snapshot_memo import SNAPSHOT_NEUTRAL

out = {}
def part(fn):
    # Each part answers alone: what one cannot do is its own answer, and the others still run.
    try:
        out[fn.__name__] = fn()
    except Exception as e:
        out[fn.__name__] = {"error": f"{type(e).__name__}: {e}"}

def press(action, page="/stacks/controller/menu/controller-row", typed=None, **choose):
    # The button of `page` that sends `choose` to `action`, with what a visitor types, and the one of its confirm page.
    def on(doc):
        return [s for a, s in buttons(doc) if a.partition("?")[0] == action and all(s.get(k) == v for k, v in choose.items())]
    sent = next(iter(on(ask("GET", page)[1])), None)
    if sent is None:
        return "no such button", None
    status, doc = ask("POST", action, {**sent, **(typed or {})})
    again = [s for s in (on(doc) if doc else ()) if "confirmed" in s and "confirmed" not in sent]
    return ask("POST", action, again[0]) if again else (status, doc)

def panel():
    doc = ask("GET", "/stacks/controller/menu/controller-row")[1]
    return doc.within(doc.by_id("controller-network"))

def forms():
    return sorted({a.partition("?")[0] for a, _s in buttons(panel())})

def network():
    def seen():
        v = svc.network_view()
        return [v["mode"], v["active"].get("name"), v["active"].get("address"), (v["preferred"] or {}).get("ssid", ""),
                sorted(c["name"] for c in v["stored"])]
    first = svc.network_view()
    uuid = {c["name"]: c["uuid"] for c in first["stored"]}
    did = {"scan": [press("/network/scan")[0], panel().text]}
    did["connect"] = [press("/network/connect", uuid=uuid["demo-workshop"])[0], seen()]
    did["prefer"] = [press("/network/prefer", uuid=uuid["demo-workshop"])[0], seen()]
    did["ap-cidr"] = [press("/network/ap-cidr", typed={"ap_cidr": "10.55.0.0/24", "confirm_phrase": svc.AP_CIDR_CONFIRM})[0],
                      svc.ap_cidr()]
    did["ap"] = [press("/network/ap")[0], seen()]
    did["warned"] = [svc.ap_firewall_gap()]
    press("/network/prefer", uuid=uuid["demo-wifi"])         # preferred, and the box is on its AP: it can be retried
    did["retry"] = [press("/network/retry")[0], seen()]
    did["forget"] = [press("/network/forget", uuid=uuid["demo-workshop"])[0], seen()]
    reset()
    did["reset"] = svc.network_view() == first
    did["warned"].append(svc.ap_firewall_gap())
    return did

def gates():
    # What lhpc itself checks and changes around a switch: the firewall before the AP, the console's access on a join.
    did = {}
    assert svc.firewall_configure(ap_cidr="10.99.0.0/24").ok     # not the subnet of the AP
    status, doc = press("/network/ap")
    did["ap"] = [status, svc.network_view()["mode"], doc.text]
    for tick in ("1", "0"):
        reset()
        was = svc.config().webserver
        join = next(s for a, s in buttons(panel()) if a == "/network/connect" and "ssid" in s and "uuid" not in s)
        join |= {"ssid": "demo-guest", "allow_console": tick}
        confirm = next(s for a, s in buttons(ask("POST", "/network/connect", join)[1]) if a == "/network/connect")
        ask("POST", "/network/connect", {**confirm, "psk": "a-demo-wifi-key"})
        now = svc.config().webserver
        did["join" + tick] = [svc.network_view()["active"].get("name"), sorted({*now.allowed_cidrs} - {*was.allowed_cidrs}),
                              sorted({*now.ip_sans} - {*was.ip_sans}),
                              [str(f) for f in svc.paths.runtime_root.rglob("*") if f.is_file() and b"a-demo-wifi-key" in f.read_bytes()]]
    reset()                                                      # a console without a login: the red box, and its tick
    assert svc.webserver_configure(access_mode="no-auth", confirm_public=True).ok
    join = next(s for a, s in buttons(panel()) if a == "/network/connect" and "ssid" in s and "uuid" not in s)
    asked = ask("POST", "/network/connect", {**join, "ssid": "demo-guest"})[1]
    confirm = next(s for a, s in buttons(asked) if a == "/network/connect")
    box = asked.by_id("join-without-login")
    ask("POST", "/network/connect", {**confirm, "psk": "x", "allow_console": "1"})
    did["no login"] = [box.text if box else "", confirm.get("allow_console"), svc.network_view()["outcome"].get("without_login")]
    reset()
    nmcli = svc._nmcli
    svc._nmcli = create_autospec(nmcli, side_effect=lambda args, **k:
                                 (4, "", "no such secret") if args[:2] == ["connection", "up"] else nmcli(args, **k))
    failed = svc.network_connect(uuid=svc._nm.find("demo-wifi")["connection.uuid"], allow_console=False, apply=True)
    did["failed"] = [failed.ok, failed.summary]
    reset()
    return did

def records():
    lc = svc._lifecycle()
    return {r["component"]: lc._validate_owned_record(r["launch_id"] + ".json", r) for r in lc.owned_inventory()[0]}

def radio_off():
    # What runs on radio r1 as the hardware list says: with r1 on, off, and on again.
    def on_r1():
        return sorted({r["component"] for r in svc._lifecycle().owned_inventory()[0] if r["rid"] == "r1"})
    rows, did = radios.load(svc._paths).radios, [on_r1()]
    for now in ([replace(r, enabled=r.enabled and r.id != "r1") for r in rows], list(rows)):
        assert radios.save(svc._paths, now) == []
        did.append(on_r1())
    return did

def disk():
    return svc.system_stats()["disk"]

def views():
    def keys(d, at=""):
        # Of a list: the keys its rows have. One that lhpc's answer leaves empty here (the satellites) is not compared.
        rows = d.items() if isinstance(d, dict) else [("[]", v) for v in d] if isinstance(d, list) else ()
        return {k for name, v in rows for k in (at + str(name), *keys(v, at + str(name) + "."))}
    given, found = {"target": "graywolf", "stack_id": "graywolf", "band": "433"}, {}
    for name, fn in vars(type(svc)).items():
        if name not in SNAPSHOT_NEUTRAL or not inspect.isfunction(fn):
            continue
        need = [q.name for q in list(inspect.signature(fn).parameters.values())[1:]
                if q.default is q.empty and q.kind not in (q.VAR_KEYWORD, q.VAR_POSITIONAL)]
        if set(need) - set(given):
            found[name] = "needs " + ", ".join(sorted(set(need) - set(given)))
            continue
        args = [given[n] for n in need]
        mine = fn(svc, *args)
        threading.Thread.start = _start                      # lhpc answers as on a box, which has threads
        try:
            real = getattr(ControllerService, name)(svc, *args)
        finally:
            threading.Thread.start = _no_thread
        if isinstance(mine, dict) or isinstance(real, dict):
            found[name] = sorted(keys(real) - keys(mine or {})) if real else "lhpc's answer is empty on the demo's box"
    return found

def restart():
    status, doc = press("/console/restart", page="/")
    return [status, doc.text if doc else ""]

def kill():
    def alive():
        return sorted({p[3] for p in svc._projection()})
    did = [alive()]
    for sid in ("graywolf", "daemon"):
        svc.start("daemon", apply=True, band="433")
        page = f"/kill/{sid}?radio=r1"
        did.append([ask("GET", page)[0], press(f"/kill/{sid}", page=page)[0], alive()])
    assert svc.run_action("start", "meshcore", apply=True, stop_owners=True, band="868").ok
    assert svc.run_action("start", "meshcore-webui", apply=True).ok
    page = "/kill/meshcore?radio=r2&component=meshcore-webui"
    did.append([alive(), press("/kill/meshcore", page=page)[0], alive()])
    return did

def after_reset():
    # The names MeshCore's start asks for are part of the box a visitor first sees.
    reset()
    return svc.run_action("start", "meshcore", apply=True, stop_owners=True, band="868").ok

part(forms)
part(network)
part(gates)
# With a gpsd set that nobody reaches, lhpc's own monitor has all its fields.
assert svc.set_gps(source="gpsd", host="127.0.0.1", port=2947).ok
assert svc.run_action("start", "graywolf", apply=True, stop_owners=True, band="433").ok
for fn in (records, radio_off, disk, views, restart, kill, after_reset):
    part(fn)
print(json.dumps(out, default=str))
'''


# The buttons a crawl of the box in each state must have met: one that lost its pages meets none of them.
_MET = {
    "idle": {"/action start", "/console/restart",
             *(f"/network/{op}" for op in ("scan", "connect", "prefer", "forget", "ap", "ap-cidr"))},
    "running": {"/action stop", "/action restart", "/kill/kiss", "/kill/meshcore"},
    "ap": {"/network/retry"},
}

# Demo answers that lack a key of lhpc's, or that the comparison cannot make, each with why.
_OTHER_SHAPE = {
    "auto_install_welcome": "None is lhpc's own answer for a box with an install, as the demo's is",
    "daemon_channel": "lhpc's answer is empty without a daemon socket that measures",
    "daemon_channel_scan": "lhpc's answer is empty without a daemon socket that measures",
    "install_blocker": "answers a sentence, no view",
    "is_built": "answers yes or no, no view",
}


def _child(tmp, *argv):
    """The last line a child interpreter prints, as JSON; it runs in its own folders."""
    for d in ("fw", "root", "home", "tmp"):
        (tmp / d).mkdir()
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(str(p) for p in (REPO, REPO / "demo", REPO / "tests")),
           "LHPC_SYSTEM_PROVIDER": "lhpc_demo.provider:build",
           "LHPC_FW_PATH_PREFIX": str(tmp / "fw"), "LHPC_RUNTIME_ROOT": str(tmp / "root"), "HOME": str(tmp / "home"),
           "TMPDIR": str(tmp / "tmp")}
    env.pop("INVOCATION_ID", None)                   # a systemd unit's mark; the browser's Python is in none
    r = subprocess.run([sys.executable, "-B", "-c", *argv], env=env, cwd=tmp, capture_output=True, text=True, check=False,
                       timeout=600)
    assert r.returncode == 0, f"demo child failed (rc {r.returncode}):\n{r.stderr[-3000:]}"
    return json.loads(r.stdout.strip().splitlines()[-1])


@pytest.fixture(scope="module")
def views(tmp_path_factory):
    return _child(tmp_path_factory.mktemp("demo_views"), _VIEWS)


@pytest.mark.parametrize("state", _MET)
def test_no_button_of_the_demo_answers_with_an_error(tmp_path, state):
    crawl = _child(tmp_path, _CRAWL, state)
    assert crawl["bad"] == []
    assert _MET[state] <= set(crawl["posted"])


def test_every_network_button_shows_its_result(views):
    assert views["forms"] == [f"/network/{op}" for op in ("ap", "ap-cidr", "connect", "forget", "prefer", "scan")]
    steps = dict(views["network"])
    assert steps.pop("reset", None) is True
    assert steps.pop("warned") == [None, None]                   # the firewall has the AP's rules: on the set subnet, and reset
    assert {op: s[0] for op, s in steps.items()} == dict.fromkeys(("scan", "connect", "prefer", "forget", "retry", "ap", "ap-cidr"), 200)
    assert "demo-guest" in steps["scan"][1]                      # only in range, never stored
    both = ["demo-wifi", "demo-workshop"]
    assert steps["connect"][1] == ["client", "demo-workshop", "192.168.1.50/24", "", both]
    assert steps["prefer"][1] == ["client", "demo-workshop", "192.168.1.50/24", "demo-workshop", both]
    assert steps["ap-cidr"][1] == "10.55.0.0/24"
    assert steps["ap"][1] == ["ap", "lhpc-ap", "10.55.0.1/24", "", both]         # the set subnet, no preferred network
    assert steps["retry"][1] == ["client", "demo-wifi", "192.168.1.50/24", "demo-wifi", both]
    assert steps["forget"][1] == ["client", "demo-wifi", "192.168.1.50/24", "demo-wifi", ["demo-wifi"]]


def test_a_switch_passes_lhpcs_own_gates(views):
    did = views["gates"]
    assert did["ap"][:2] == [200, "client"] and "10.99.0.0/24" in did["ap"][2]       # refused, and the page says why
    assert did["join1"] == ["demo-guest", ["192.168.1.0/24"], ["192.168.1.50"], []]
    assert did["join0"] == ["demo-guest", [], [], []]                                # last: the files that hold the password
    red, ticked, opened = did["no login"]
    assert "everybody in this Wi-Fi could open the console." in red and ticked is None and opened == ["the console"]
    assert did["failed"][0] is False and "no such secret" in did["failed"][1]


def test_kill_ends_the_processes_it_names(views):
    before, stack, daemon, optional = views["kill"]
    assert before == ["graywolf", "loraham-daemon", "loraham-kiss-tnc"]
    assert stack == [200, 200, ["loraham-daemon", "loraham-kiss-tnc"]]
    assert daemon == [200, 200, []]
    node = ["loraham-daemon", "meshcore-node"]
    assert optional == [[*node, "meshcore-webui"], 200, node]    # an optional part ends alone


def test_a_stack_starts_after_reset(views):
    assert views["after_reset"] is True


def test_the_simulated_processes_follow_the_hardware_list(views):
    on = ["graywolf", "loraham-daemon", "loraham-kiss-tnc"]
    assert views["radio_off"] == [on, [], on]


def test_restart_console_shows_the_restarting_page(views):
    status, text = views["restart"]
    assert status == 200 and "Restarting" in text and "unavailable" not in text


def test_the_simulated_launch_records_pass_lhpcs_own_check(views):
    assert views["records"] and set(views["records"].values()) == {""}


def test_the_disk_row_has_its_level(views):
    assert set(views["disk"]) == {"root"}
    assert views["disk"]["root"].get("level") == "ok" and views["disk"]["root"]["total_inodes"] > 0


def test_a_view_the_demo_makes_has_every_key_of_lhpcs(views):
    other = {name: v for name, v in views["views"].items() if v}
    assert {"gps_monitor", "system_stats"} <= set(views["views"])                # the comparison met the demo's views
    assert {n: v for n, v in other.items() if n not in _OTHER_SHAPE} == {}
    assert set(_OTHER_SHAPE) - set(other) == set()                               # a reason no longer needed goes
