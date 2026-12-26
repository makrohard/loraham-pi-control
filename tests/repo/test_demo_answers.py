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
elif STATE == "ap":                                          # its access point runs, and it can look for a network
    assert svc.network_autojoin(svc._nm.find("demo-wifi")["connection.uuid"], True).ok
    svc._nm.up(svc._nm.find("lhpc-ap"))
    svc._net_view_invalidate()
elif STATE in ("pc", "two"):                                 # another box, its access point made and on
    bridge.set_box(STATE)
    svc = bridge._svc
    assert svc.network_ap_now(apply=True, ssid="demo-pc", psk="a-demo-wifi-key").ok and svc.network_view()["mode"] == "ap"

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

NETWORK = STATE in ("ap", "pc", "two")
todo = ROWS[:1] if NETWORK else ["/", "/stacks", "/hardware", *ROWS]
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
    if not NETWORK:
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
    return svc._demo, svc._nm._profiles, svc._nm._on, svc._nginx_listens, svc._radio_sets
was = copy.deepcopy(model())
with bridge._client.session_transaction() as s:
    session_was = dict(s)
posted = set()
def put_back():
    # The box as the page showed it: its files (settings, hardware list), the model, the session.
    if files() != files_was:                                 # not after every button: a rewrite waits for the disk
        shutil.rmtree(root)
        shutil.copytree(root + ".was", root, symlinks=True)
    svc._demo, svc._nm._profiles, svc._nm._on, svc._nginx_listens, svc._radio_sets = copy.deepcopy(was)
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

CHANGED = {"idle": "/", "running": ("/action", "/kill/")}
for action, sent in found.values():
    if not action.startswith(CHANGED.get(STATE, "/network/")):
        continue                                             # it does what it does on the idle box
    put_back()
    press(action, sent)
print(json.dumps({"posted": sorted(posted), "bad": bad}))
'''


_VIEWS = _BOOT + r'''
import inspect
from dataclasses import replace
from unittest.mock import create_autospec
from lhpc.core import radios, webserver
from lhpc.core.services import ControllerService
from lhpc.core.snapshot_memo import SNAPSHOT_NEUTRAL

CAMP = "192.168.7.0/24"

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
    # a field that the confirm page asks for is typed there
    return ask("POST", action, {**again[0], **{k: v for k, v in (typed or {}).items() if again[0].get(k) == ""}}) if again else (status, doc)

def panel():
    doc = ask("GET", "/stacks/controller/menu/controller-row")[1]
    return doc.within(doc.by_id("controller-network"))

def forms():
    return sorted({a.partition("?")[0] for a, _s in buttons(panel())})

def network():
    def seen():
        v = svc.network_view()
        return [v["mode"], v["active"].get("name"), v["active"].get("address"), sorted(c["name"] for c in v["stored"] if c["autoconnect"]),
                sorted(c["name"] for c in v["stored"])]
    first = svc.network_view()
    uuid = {c["name"]: c["uuid"] for c in first["stored"]}
    did = {"scan": [press("/network/scan")[0], panel().text]}
    did["connect"] = [press("/network/connect", uuid=uuid["demo-workshop"])[0], seen()]
    did["autojoin"] = [press("/network/autojoin", uuid=uuid["demo-wifi"])[0], seen()]
    did["autojoin-off"] = [press("/network/autojoin", uuid=uuid["demo-workshop"])[0], seen()]
    did["ap-cidr"] = [press("/network/ap-cidr", typed={"ap_cidr": "10.55.0.0/24", "confirm_phrase": svc.AP_CIDR_CONFIRM})[0],
                      svc.ap_cidr()]
    did["ap"] = [press("/network/ap")[0], seen()]
    did["warned"] = [svc.ap_firewall_gap()]
    press("/network/ap-cidr", typed={"ap_cidr": "10.66.0.0/24", "confirm_phrase": svc.AP_CIDR_CONFIRM})      # the AP is on
    due = panel().by_id("network-ap-restart")
    did["ap-restart"] = [press("/network/ap")[0], due and due.text, seen()[2],
                         [i for i in ("network-ap-cidr", "network-ap-restart") if panel().by_id(i)]]
    question = ask("POST", "/network/look", next(s for a, s in buttons(panel()) if a == "/network/look"))[1].text
    did["look"] = [press("/network/look")[0], seen(), question]        # the box is on its AP, and one network joins by itself
    status, page = press("/network/password", uuid=uuid["demo-wifi"], typed={"psk": "a-demo-wifi-key"})
    did["password"] = [status, page.text if page else ""]
    for op in ("off", "on"):                                 # the access point waits: no question
        did["ap-" + op] = [press("/network/ap-" + op)[0], seen(), svc.network_view()["ap_auto"]]
    did["forget"] = [press("/network/forget", uuid=uuid["demo-workshop"])[0], seen()]
    reset()
    did["reset"] = svc.network_view() == first
    did["warned"].append(svc.ap_firewall_gap())
    return did

def boxes():
    # Every box of the demo bar's choice: what its panel shows and offers, and its access point on, off and removed.
    global svc
    out = {"names": json.loads(bridge.boxes())["boxes"]}
    def seen():
        svc._net_view_invalidate()
        v, cells = svc.network_view(), panel()
        rows = cells.within(cells.by_id("network-devices")).find("tr")
        return {"mode": v["mode"], "ap": v["ap"], "forms": forms(), "text": " ".join(cells.text.split()),
                "devices": {cells.within(r).find("th")[0].text: " ".join(cells.within(r).find("td")[0].text.split()) for r in rows}}
    def switch_on(**typed):
        status, page = ask("POST", "/network/ap-on", next(s for a, s in buttons(panel()) if a == "/network/ap-on"))
        asks, answers = page.by_id("network-ap-psk") is not None, [status]
        if asks:
            answers.append(ask("POST", "/network/ap-on", {**next(s for a, s in buttons(page) if a == "/network/ap-on"), **typed})[0])
        if (waits := seen()["mode"]) != "ap":                              # On starts it on a card that is free
            answers.append(press("/network/ap")[0])
        return [answers, asks, seen(), [s["aria-label"] for s in page.find("select")] if asks else [], waits]
    for name in out["names"]:
        assert bridge.set_box(name) == "ok"
        svc = bridge._svc
        out[name] = {"first": seen(), "ap_rules": svc.config().firewall.ap_enabled}
    def home():
        """Home's question about a new network, and its two buttons."""
        page = ask("GET", "/")[1]
        q = page.by_id("new-network-1")
        return page.text, q and q.text, [s for a, s in buttons(page) if a == "/new-network"]
    out["question"] = {}
    for answer in ("later", "open"):
        bridge.set_box("pi-new")
        svc = bridge._svc
        _text, asked, sent = home()
        status = ask("POST", "/new-network", {**next(s for s in sent if s["answer"] == answer)})[0]
        saved = svc.config()
        out["question"][answer] = [asked, status, home()[1],
                                   [CAMP in x.allowed_cidrs for x in (saved.webserver, *saved.stackweb.values())],
                                   webserver.live_config(svc.paths).count(f"allow {CAMP};")]
    for name in ("pc", "two"):
        bridge.set_box(name)
        svc = bridge._svc
        out[name]["on"] = switch_on(ssid="demo-wifi", psk="a-demo-wifi-key")       # also the name of a stored network
        out[name]["stored"] = [c["name"] for c in svc.network_view()["stored"]]
        out[name]["warned"] = ask("POST", "/network/ap-off", next(s for a, s in buttons(panel()) if a == "/network/ap-off"))[1].text
        out[name]["off"] = [press("/network/ap-off")[0], seen()]
        out[name]["again"] = switch_on()
        out[name]["removed"] = [press("/network/ap-remove")[0], seen()]
    bridge.set_box("pi")
    svc = bridge._svc
    out["pi"]["asked"] = ask("POST", "/network/ap", next(s for a, s in buttons(panel()) if a == "/network/ap"))[1].text
    svc._d("kiss")["installed"] = False                          # another box keeps the stacks, a reload keeps the box
    bridge.set_box("pi-cable")
    svc = bridge._svc
    out["pi-cable"]["kiss"] = svc.is_installed("kiss")
    out["pi-cable"]["off"] = [press("/network/ap-off")[0], seen()]
    saved = bridge.dump_state()
    bridge.boot(saved)
    out["reload"] = [json.loads(bridge.boxes())["box"], bridge._svc.is_installed("kiss")]
    reset()
    out["reset"] = [json.loads(bridge.boxes())["box"], svc.is_installed("kiss")]
    return out

def wifi_profiles():
    # A stored network's password, Auto-join and the question before the last one is switched off, on the PC's box.
    global svc
    from lhpc.core.wifi_profiles import wifi_details
    assert bridge.set_box("pc") == "ok"
    svc = bridge._svc
    stored = {c["name"]: c["uuid"] for c in svc.network_view()["stored"]}
    home = stored["demo-wifi"]
    svc.network_autojoin(home, True)
    did = {"kept": [d["password"] for d in wifi_details(svc, list(stored.values())).values()],
           "password": svc.network_password(home, "a-demo-wifi-key"), "ask": svc.network_autojoin(home, False, ask=True)}
    svc.network_autojoin(home, False)
    did["joins"] = [c["autoconnect"] for c in svc.network_view()["stored"]]
    did["reboot"] = svc.power_action("reboot")
    did = {k: [v.ok, v.summary, v.data, v.details] if hasattr(v, "ok") else v for k, v in did.items()}
    reset()
    return did

def ap_switch():
    # The access point on without a start, and off, on a PC's box with a network and on a Pi's own one with a cable.
    global svc
    did = {}
    for name in ("pc", "pi-cable"):
        assert bridge.set_box(name) == "ok"
        svc, steps = bridge._svc, []
        def step(res):
            svc._net_view_invalidate()
            view = svc.network_view()
            steps.append([res.ok, res.summary, view["mode"], view["ap_auto"], (view["outcome"] or {}).get("ok")])
        if name == "pc":
            step(svc.network_ap_on(apply=True, ssid="demo-pc", psk="a-demo-wifi-key", allow_console=True))
        step(svc.network_ap_off(apply=True))
        svc._network_watch_tick()
        step(svc.network_ap_on(apply=True))
        did[name] = steps
    reset()
    return did

def gates():
    # What lhpc itself checks and changes around a switch: the firewall before the AP, the console's access on a join.
    did = {}
    assert svc.firewall_configure(ap_cidr="10.99.0.0/24").ok     # not the subnet of the AP
    status, doc = press("/network/ap")
    did["ap"] = [status, svc.network_view()["mode"], doc.text]
    for tick in ("1", "0"):
        reset()
        assert svc.webserver_expose(["10.9.0.0/24"], confirm=True).ok and svc.webserver_apply().ok
        was = svc.config().webserver
        join = next(s for a, s in buttons(panel()) if a == "/network/connect" and "ssid" in s and "uuid" not in s)
        join |= {"ssid": "demo-guest", **({"hidden": "1"} if tick == "1" else {})}
        confirm = next(s for a, s in buttons(ask("POST", "/network/connect", join)[1]) if a == "/network/connect")
        ask("POST", "/network/connect", {**confirm, "psk": "a-demo-wifi-key", **({"allow_console": "1"} if tick == "1" else {})})
        now = svc.config().webserver
        did["hidden" + tick] = svc._nm.find("demo-guest").get("802-11-wireless.hidden", "no")
        did["join" + tick] = [svc.network_view()["active"].get("name"), sorted({*now.allowed_cidrs} - {*was.allowed_cidrs}),
                              sorted({*now.ip_sans} - {*was.ip_sans}),
                              [str(f) for f in svc.paths.runtime_root.rglob("*") if f.is_file() and b"a-demo-wifi-key" in f.read_bytes()]]
    reset()                                                      # a console without a login: the red box, and its tick
    assert svc.webserver_configure(access_mode="no-auth", confirm_public=True).ok and svc.webserver_apply().ok
    join = next(s for a, s in buttons(panel()) if a == "/network/connect" and "ssid" in s and "uuid" not in s)
    asked = ask("POST", "/network/connect", {**join, "ssid": "demo-guest"})[1]
    confirm = next(s for a, s in buttons(asked) if a == "/network/connect")
    box = asked.by_id("without-login")
    ask("POST", "/network/connect", {**confirm, "psk": "x", "allow_console": "1"})
    did["no login"] = [box.text if box else "", confirm.get("allow_console"), svc.network_view()["outcome"].get("without_login")]
    reset()
    nmcli = svc._nmcli
    svc._nmcli = create_autospec(nmcli, side_effect=lambda args, **k:
                                 (4, "", "no such secret") if args[:2] == ["connection", "up"] else nmcli(args, **k))
    failed = svc.network_connect(uuid=svc._nm.find("demo-workshop")["connection.uuid"], allow_console=False, apply=True)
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
part(boxes)
part(wifi_profiles)
part(ap_switch)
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
             *(f"/network/{op}" for op in ("scan", "connect", "autojoin", "password", "forget", "ap", "ap-off", "ap-cidr"))},
    "running": {"/action stop", "/action restart", "/kill/kiss", "/kill/meshcore"},
    "ap": {"/network/look"},
    "pc": {f"/network/{op}" for op in ("ap-off", "ap-remove", "ap-cidr", "connect", "forget")},
    "two": {f"/network/{op}" for op in ("ap-off", "ap-remove", "scan", "connect", "forget")},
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
    assert views["forms"] == [f"/network/{op}" for op in ("ap", "ap-cidr", "ap-off", "autojoin", "connect", "forget", "password", "scan")]
    steps = dict(views["network"])
    assert steps.pop("reset", None) is True
    assert steps.pop("warned") == [None, None]                   # the firewall has the AP's rules: on the set subnet, and reset
    assert {op: s[0] for op, s in steps.items()} == dict.fromkeys(("scan", "connect", "autojoin", "autojoin-off", "forget", "look", "ap", "ap-cidr",
                                                                 "ap-restart", "password", "ap-off", "ap-on"), 200)
    assert "demo-guest" in steps["scan"][1]                      # only in range, never stored
    both = ["demo-wifi", "demo-workshop"]
    assert steps["connect"][1] == ["client", "demo-workshop", "192.168.7.50/24", ["demo-workshop"], both]    # a joined network joins by itself
    assert steps["autojoin"][1] == ["client", "demo-workshop", "192.168.7.50/24", both, both]
    assert steps["autojoin-off"][1] == ["client", "demo-workshop", "192.168.7.50/24", ["demo-wifi"], both]
    assert steps["ap-cidr"][1] == "10.55.0.0/24"
    assert steps["ap"][1] == ["ap", "lhpc-ap", "10.55.0.1/24", ["demo-wifi"], both]         # the set subnet
    # a subnet changed while the AP is on: the panel says so and restarts it there
    assert "10.55.0.0/24" in steps["ap-restart"][1] and steps["ap-restart"][2:] == ["10.66.0.1/24", ["network-ap-cidr"]]
    assert steps["look"][1] == ["client", "demo-wifi", "192.168.1.50/24", ["demo-wifi"], both]
    assert "Look for your networks now?" in steps["look"][2] and "demo-wifi" in steps["look"][2]
    assert "The password of 'demo-wifi' is changed" in " ".join(steps["password"][1].split())
    assert steps["ap-off"][1:] == [steps["look"][1], False] and steps["ap-on"][1:] == [steps["look"][1], True]      # nothing is cut
    assert steps["forget"][1] == ["client", "demo-wifi", "192.168.1.50/24", ["demo-wifi"], ["demo-wifi"]]


def test_the_demos_stored_networks_take_a_new_password_and_auto_join(views):
    got = views["wifi_profiles"]
    assert got["kept"] == ["system", "system"] and got["password"][0] is True
    assert got["ask"][0] and got["ask"][2] == {"ask": True} and "Without a cable" in got["ask"][3][0]
    assert got["joins"] == [False, False]
    assert got["reboot"][0] and any("does not join demo-wifi by itself" in line for line in got["reboot"][3])         # the product's own warning


def test_the_demos_access_point_goes_on_without_a_start_and_off(views):
    waits, off, on = views["ap_switch"]["pc"]
    assert (waits[0], waits[2:]) == (True, ["client", True, True]) and "starts by itself" in waits[1]     # demo-wifi stays
    assert (off[0], off[2:]) == (True, ["client", False, True]) and (on[0], on[2:4]) == (True, ["client", True])
    off, on = views["ap_switch"]["pi-cable"]
    assert (off[0], off[2:]) == (True, ["off", False, True])
    assert (on[0], on[2:4]) == (True, ["ap", True])                                          # its card is free


def test_every_box_of_the_demo_shows_its_network_panel(views):
    got = views["boxes"]
    assert list(got["names"]) == ["pi", "pi-cable", "pi-new", "pc", "pc-cable", "two", "not-allowed"]
    first = {name: got[name]["first"] for name in got["names"]}
    assert [name for name in got["names"] if got[name]["ap_rules"]] == ["pi", "pi-cable", "pi-new"]      # the boxes with their own AP
    assert {n: (f["mode"], f["ap"]) for n, f in first.items()} == {
        "pi": ("client", "lhpc-ap"), "pi-cable": ("ap", "lhpc-ap"), "pi-new": ("client", "lhpc-ap"), "pc": ("client", ""), "pc-cable": ("off", ""),
        "two": ("client", ""), "not-allowed": ("client", "")}
    assert first["pc-cable"]["devices"]["Cable"] == "connected · 192.168.1.23/24 · eth0"
    assert first["pc-cable"]["devices"]["Wi-Fi"] == "no Wi-Fi card found" and first["pc-cable"]["forms"] == []
    assert first["two"]["devices"]["Wi-Fi card 2"] == "demo-wifi · 192.168.1.50/24 · wlan1"
    for answer, opened in (("later", False), ("open", True)):
        asked, status, after, lists, served = got["question"][answer]
        assert "New network demo-workshop (192.168.7.0/24)" in asked and "Reticulum (RNS) @r2, each with its login" in " ".join(asked.split())
        assert (status, after, lists, served) == (200, None, [opened] * 3, 3 * opened), answer
    assert first["not-allowed"]["forms"] == [] and "49-lhpc-network.rules" in first["not-allowed"]["text"]
    assert all("not set up yet" in first[name]["text"] and "/network/ap-on" in first[name]["forms"] for name in ("pc", "two"))
    asked = " ".join(got["pi"]["asked"].split())
    assert "this cuts demo-wifi, the only connection" in asked and "also reach the networks this box is in" in asked
    assert got["pi-cable"]["off"][0] == 200 and got["pi-cable"]["off"][1]["mode"] == "off"


@pytest.mark.parametrize("box, card, asks, wifi_1, wifi_2", [
    ("pc", "Wi-Fi", False, "demo-wifi · 192.168.1.50/24 · wlan0", ""),
    ("two", "Wi-Fi card 1", True, "not connected · wlan0", "demo-wifi · 192.168.1.50/24 · wlan1")])
def test_the_demos_other_boxes_make_and_remove_an_access_point(views, box, card, asks, wifi_1, wifi_2):
    got = views["boxes"][box]
    answers, asked, on, dropdowns, waits = got["on"]
    assert "name demo-wifi" in on["text"] and got["stored"] == ["demo-wifi", "demo-workshop"]
    assert answers == [200] * (2 if asks else 3) and dropdowns == (["Wi-Fi card"] if asks else []) and (asked, waits) == (True, "ap" if asks else "client")
    assert (on["mode"], on["ap"], on["devices"][card]) == ("ap", "lhpc-hotspot", "used by the access point · wlan0")
    warned = " ".join(got["warned"].split())
    assert ("unless demo-wifi is in range" in warned and "To get back in, run lhpc network --ap start" in warned) is (box == "pc")
    assert got["off"][0] == 200 and (got["off"][1]["ap"], got["off"][1]["devices"][card]) == ("lhpc-hotspot", wifi_1)
    assert got["again"][:2] == [[200] * (1 if asks else 2), False] and got["again"][2]["mode"] == "ap"
    assert got["removed"][0] == 200 and (got["removed"][1]["ap"], got["removed"][1]["devices"][card]) == ("", wifi_1)
    for step in (on, got["off"][1], got["removed"][1]):
        assert step["devices"].get("Wi-Fi card 2", "") == wifi_2


def test_the_chosen_box_stays_over_a_reload_and_reset_shows_the_first_one(views):
    assert views["boxes"]["pi-cable"]["kiss"] is False                               # taken off before the box was chosen
    assert views["boxes"]["reload"] == ["pi-cable", False] and views["boxes"]["reset"] == ["pi", True]


def test_a_switch_passes_lhpcs_own_gates(views):
    did = views["gates"]
    assert did["ap"][:2] == [200, "client"] and "10.99.0.0/24" in did["ap"][2]       # refused, and the page says why
    assert did["join1"] == ["demo-guest", ["172.20.5.0/24"], ["172.20.5.50"], []]
    assert (did["hidden1"], did["hidden0"]) == ("yes", "no")                         # the tick beside the typed name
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
