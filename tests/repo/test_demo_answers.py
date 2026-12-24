"""The browser demo answers: its buttons show their result, and what a demo class makes by hand has the shape of what lhpc
makes.

Each child interpreter boots the demo as the browser page does (demo/lhpc_demo/bridge.py) in its own runtime root and refuses
processes, signals and threads as the browser does, so the test process changes no sys.path, os.environ or sys.modules."""
import json
import os
import subprocess
import sys

import pytest
import repo_paths

REPO = repo_paths.REPO

_BOOT = r'''
import json, os, subprocess, threading

_real_kill = os.kill
def _refuse(*_a, **_k):
    raise OSError(138, "Not supported")
def _kill(pid, sig):                                         # a process may ask after itself, and no more
    return _real_kill(pid, 0) if (pid, sig) == (os.getpid(), 0) else _refuse()
_start = threading.Thread.start
def _no_thread(self):
    raise RuntimeError("can't start new thread")
subprocess.Popen.__init__ = os.fork = os.killpg = _refuse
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

def ask(method, path, form=None):
    """One page or button as the browser asks it: (status, page or None)."""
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

_VIEWS = _BOOT + r'''
import inspect
from dataclasses import replace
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
    press("/network/prefer", uuid=uuid["demo-wifi"])         # preferred, and the box is on its AP: it can be retried
    did["retry"] = [press("/network/retry")[0], seen()]
    did["forget"] = [press("/network/forget", uuid=uuid["demo-workshop"])[0], seen()]
    bridge.reset_state()
    did["reset"] = svc.network_view() == first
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
        return {k for name, v in d.items()
                for k in (at + str(name), *(keys(v, at + str(name) + ".") if isinstance(v, dict) else ()))}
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
        real = getattr(ControllerService, name)(svc, *args)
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
    return did

part(forms)
part(network)
# A gpsd on a closed port: lhpc's own monitor then has all its fields, whether or not this machine runs a gpsd.
assert svc.set_gps(source="gpsd", host="127.0.0.1", port=1).ok
assert svc.run_action("start", "graywolf", apply=True, stop_owners=True, band="433").ok
for fn in (records, radio_off, disk, views, restart, kill):
    part(fn)
print(json.dumps(out, default=str))
'''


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
           "LHPC_FW_PATH_PREFIX": str(tmp / "fw"), "LHPC_RUNTIME_ROOT": str(tmp / "root"), "HOME": str(tmp / "home"),
           "TMPDIR": str(tmp / "tmp")}
    r = subprocess.run([sys.executable, "-B", "-c", *argv], env=env, cwd=tmp, capture_output=True, text=True, check=False,
                       timeout=600)
    assert r.returncode == 0, f"demo child failed (rc {r.returncode}):\n{r.stderr[-3000:]}"
    return json.loads(r.stdout.strip().splitlines()[-1])


@pytest.fixture(scope="module")
def views(tmp_path_factory):
    return _child(tmp_path_factory.mktemp("demo_views"), _VIEWS)


def test_every_network_button_shows_its_result(views):
    assert views["forms"] == [f"/network/{op}" for op in ("ap", "ap-cidr", "connect", "forget", "prefer", "scan")]
    steps = dict(views["network"])
    assert steps.pop("reset", None) is True
    assert {op: s[0] for op, s in steps.items()} == dict.fromkeys(("scan", "connect", "prefer", "forget", "retry", "ap", "ap-cidr"), 200)
    assert "demo-guest" in steps["scan"][1]                      # only in range, never stored
    both = ["demo-wifi", "demo-workshop"]
    assert steps["connect"][1] == ["client", "demo-workshop", "192.168.1.50/24", "", both]
    assert steps["prefer"][1] == ["client", "demo-workshop", "192.168.1.50/24", "demo-workshop", both]
    assert steps["ap-cidr"][1] == "10.55.0.0/24"
    assert steps["ap"][1] == ["ap", "lhpc-ap", "10.55.0.1/24", "", both]         # the set subnet, no preferred network
    assert steps["retry"][1] == ["client", "demo-wifi", "192.168.1.50/24", "demo-wifi", both]
    assert steps["forget"][1] == ["client", "demo-wifi", "192.168.1.50/24", "demo-wifi", ["demo-wifi"]]


def test_kill_ends_the_processes_it_names(views):
    before, stack, daemon = views["kill"]
    assert before == ["graywolf", "loraham-daemon", "loraham-kiss-tnc"]
    assert stack == [200, 200, ["loraham-daemon", "loraham-kiss-tnc"]]
    assert daemon == [200, 200, []]


def test_the_simulated_processes_follow_the_hardware_list(views):
    on = ["graywolf", "loraham-daemon", "loraham-kiss-tnc"]
    assert views["radio_off"] == [on, [], on]


def test_restart_console_shows_the_restarting_page(views):
    status, text = views["restart"]
    assert status == 200 and "Restarting" in text and "unavailable" not in text


def test_the_simulated_launch_records_pass_lhpcs_own_check(views):
    assert views["records"] and set(views["records"].values()) == {""}


def test_the_disk_row_has_its_level(views):
    assert views["disk"]["root"].get("level") == "ok" and set(views["disk"]) == {"root"}


def test_a_view_the_demo_makes_has_every_key_of_lhpcs(views):
    other = {name: v for name, v in views["views"].items() if v}
    assert {"gps_monitor", "system_stats"} <= set(views["views"])                # the comparison met the demo's views
    assert {n: v for n, v in other.items() if n not in _OTHER_SHAPE} == {}
    assert set(_OTHER_SHAPE) - set(other) == set()                               # a reason no longer needed goes
