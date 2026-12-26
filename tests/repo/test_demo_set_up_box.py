"""The demo shows its box as set up: the real console over the simulated box (demo/lhpc_demo), seeded as the browser's
boot seeds it, and used through its own pages and forms.

Importing the demo sets LHPC_FW_PATH_PREFIX and installs its shims, so it runs in ONE child interpreter per module, with its
own runtime root, HOME and TMPDIR (as in test_demo_overrides_match_lhpc.py)."""
import json
import os
import subprocess
import sys

import htmlq
import pytest
import repo_paths

REPO = repo_paths.REPO

_CHILD = r'''
import base64, json, re
from unittest.mock import create_autospec
import htmlq
from lhpc.core import service_system
service_system.read_kernel_time_state = lambda: None                    # a browser has no kernel to ask
from lhpc_demo import bridge
from lhpc_demo.app import build_app

app, svc = build_app()
from lhpc.core.lifecycle import current_boot_id
from lhpc.core.service_base import ActionResult
app.config["SESSION_COOKIE_SECURE"] = False
client = app.test_client()
bridge._seed(svc)
svc.seed_all_installed()
out = {"boot_id": current_boot_id()}


def page(path):
    r = client.get(path, follow_redirects=True)
    assert r.status_code == 200, (path, r.status_code)
    return r.get_data(as_text=True)


def post(path, **form):
    """A form's POST with the page's own CSRF token; the page the browser ends on."""
    form["_csrf"] = CSRF
    r = client.post(path, data=form, follow_redirects=True)
    assert r.status_code == 200, (path, r.status_code)
    return r.get_data(as_text=True)


CSRF = re.search(r'name="_csrf" value="([^"]+)"', page("/stacks")).group(1)      # one client, one token


def firewall():
    st = svc.firewall_status()
    return [st["reason"], st["mode"], st["config_ok"] and st["boot_ok"] and st["live_ok"]]


out["home"] = page("/")
out["fw_fresh"] = firewall()
out["fw_ap"] = svc.firewall_settings_view()["ap"]
post("/firewall/configure", switch="off")
out["fw_off"] = firewall()
post("/firewall/configure", switch="on")
out["fw_on"] = firewall()


def listening(port):
    from lhpc.core.webserver import listener_scope
    return listener_scope(svc._system, int(port))


out["cert"] = svc.webserver_cert_issue("phone", "a-demo-passphrase").ok
bridge._client = client


def download(path):
    try:
        return json.loads(bridge.handle("GET", path))["body"]
    except UnicodeDecodeError as e:                                      # the bridge took a file's bytes for a page
        return str(e)


out["download"] = [download("/webserver/cert/phone/download"), download("/webserver/ca.crt")]
# The renewal's own two steps: the confirm page names the old serial; the answer holds the password and, on a box, the file.
renew = {"op": "reissue", "label": "phone", "_csrf": CSRF}
asked = htmlq.parse(json.loads(bridge.handle("POST", "/webserver/cert", json.dumps(renew)))["body"])
serial = asked.find("input", name="serial")[0]["value"]
out["renewed"] = json.loads(bridge.handle("POST", "/webserver/cert", json.dumps({**renew, "confirmed": "yes", "serial": serial})))["body"]
out["renewed_file"] = base64.b64encode(svc.webserver_cert_export_bytes("phone")).decode()
out["renewed_serial"] = [c["serial"] != serial for c in svc.webserver_cert_list().data["certs"] if c["state"] == "active"]
svc.webserver_configure(port=9000)                                       # saved, not applied
out["ws_saved"] = [listening(8443), listening(9000)]
post("/webserver/apply")
out["ws_applied"] = [listening(8443), listening(9000)]
stack = "graywolf"
def save(**form):
    post(f"/stacks/{stack}/webserver", **form)
    rows = [w for w in svc.webserver_monitor().data["stack_proxies"] if w["port"] == 8500]
    return [listening(8500), len(rows), page("/")]
out["ui_local"] = save(mode="local", port="8500")
out["ui_remote"] = save(mode="lan", port="8500", cidrs="192.168.1.0/24", confirm_phrase="enable-remote")
out["ui_off"] = save(mode="local", port="0")
post("/webserver/configure", bind="127.0.0.1")                            # one click offers a port only on this box
out["taken"] = post("/webserver/configure", port="9090")                 # the simulated box's other program holds it
offer = htmlq.parse(out["taken"])
offered, = [f for f in offer.find("form", action="/webserver/configure") if "Use 9091" in f.text]
post("/webserver/configure", **{i["name"]: i["value"] for i in offer.within(offered).find("input") if i["name"] != "_csrf"})
out["ws_offered"] = [listening(9000), listening(9091)]
out["runs"] = [svc.start(stack, apply=True).ok, page("/"), svc.stop(stack, apply=True).ok]


def doctor():
    return [[f["key"], f["severity"], f["text"]] for f in svc.doctor().data["findings"]
            if f["severity"] in ("warn", "err") or f["key"] in ("systemctl", "char-device", "sources")]


def answer(path, **form):
    """What a POST tells the visitor, on the page it leads to."""
    r = client.post(path, data={**form, "_csrf": CSRF})
    assert r.status_code == 302, (path, r.status_code)
    with client.session_transaction() as sess:
        return " ".join(text for _category, text in sess.pop("_flashes", []))


out["doctor"] = doctor()
out["checks"] = {s.id: answer(f"/source-check/{s.id}") for s in svc.stacks() if any(c.source for c in s.components)}
out["upstream"] = answer("/graywolf/upstream-check/graywolf")
out["upstream_state"] = svc.graywolf_upstream_state("graywolf")
gone = ("chat", "meshcom")
for sid in gone:
    svc.uninstall(sid, apply=True)
out["sources_gone"] = sum(1 for s in svc.stacks() if s.id in gone for c in s.components if c.source)
out["doctor_less"] = doctor()
out["check_less"] = answer("/source-check/meshcom")
out["install"] = answer("/auto-install/start", **{"install:meshcom": "yes"})
out["installed"] = [[svc.is_installed(s), svc.is_built(s)] for s in ("meshcom", "chat")]
for step in ("build", "install"):                                         # a failed install, the second one, tries no build
    setattr(svc, step, create_autospec(getattr(svc, step), return_value=ActionResult(False, f"no space to {step}")))
    out[f"{step}_fails"] = [answer("/auto-install/start", **{"install:chat": "yes"}), svc.build.call_count]
del svc.build, svc.install
bridge._svc = svc
svc._radio_sets["r1"] = {"POWER": "5"}                                    # as an acked SET leaves it
out["reset_says"] = [bridge.reset_state()]
svc = bridge._svc
out["reset"] = [listening(8443), listening(9000), svc.config().operator.callsign, firewall(), svc.hardware_setup()]
out["reset_starts"] = [svc.start(s, apply=True, band=b).ok for s, b in (("meshtastic", "433"), ("meshcore", "868"))]
out["client_home"] = json.loads(bridge.handle("GET", "/"))["body"]
out["reset_certs"] = [svc.webserver_cert_list().data["certs"], svc._radio_sets, svc.webserver_cert_issue("phone", "a-demo-passphrase").ok]
# Two steps of the next Reset's set-up fail, one with an exception, one with its result: the page is told, the demo runs on.
for call, fails in (("set_hardware_setup", {"side_effect": OSError("disk full")}),
                    ("firewall_configure", {"return_value": ActionResult(False, "no rules")})):
    setattr(type(svc), call, create_autospec(getattr(type(svc), call), **fails))
out["reset_says"].append(bridge.reset_state())
out["reset_home"] = json.loads(bridge.handle("GET", "/"))["status"]
print(json.dumps(out, default=str))
'''


@pytest.fixture(scope="module")
def box(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("demo_set_up")
    for d in ("fw", "root", "home", "tmp"):
        (tmp / d).mkdir()
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(str(p) for p in (REPO, REPO / "demo", REPO / "tests")),
           "LHPC_FW_PATH_PREFIX": str(tmp / "fw"), "LHPC_SYSTEM_PROVIDER": "lhpc_demo.provider:build",
           "LHPC_RUNTIME_ROOT": str(tmp / "root"), "HOME": str(tmp / "home"), "TMPDIR": str(tmp / "tmp")}
    env.pop("INVOCATION_ID", None)                   # a systemd unit's mark; the browser's Python is in none
    r = subprocess.run([sys.executable, "-B", "-c", _CHILD], env=env, cwd=tmp, capture_output=True, text=True, check=False,
                       timeout=120)
    assert r.returncode == 0, f"demo child failed (rc {r.returncode}):\n{r.stderr[-3000:]}"
    return json.loads(r.stdout.strip().splitlines()[-1])


def test_every_demo_app_has_the_simulated_boot_id(box):
    # A browser has no kernel to ask, and lhpc switches no network without a boot id. This box's app is built without the bridge.
    assert box["boot_id"] == "00000000-0000-4000-8000-0000000000d1"


def test_the_firewall_reads_active_and_a_save_is_in_force_at_once(box):
    assert box["fw_fresh"] == ["active", "secure-default", True]
    assert box["fw_ap"] == {"enabled": True, "interface": "wlan0", "cidr": "10.42.0.0/24"}
    home = htmlq.parse(box["home"])
    line, = home.find("div", class_="fwline")
    assert "Active" in line.text and "setup required" not in home.text
    assert box["fw_off"] == ["off", "secure-default", True]
    assert box["fw_on"] == ["active", "secure-default", True]


def test_the_web_server_is_set_up_and_a_saved_port_waits_for_its_apply(box):
    home = htmlq.parse(box["home"])
    card, = home.find("div", **{"data-card": "card-ws"})
    assert "secure" in card.text and "Not set up yet" not in home.text
    assert box["cert"] is True
    for body in box["download"]:                     # the bundle is binary, the CA text: neither is a page
        assert "hands out no files" in htmlq.parse(body).text
    assert box["ws_saved"] == ["exposed", "absent"]
    assert box["ws_applied"] == ["absent", "exposed"]


def test_a_port_of_another_program_is_refused_with_a_free_one_to_click(box):
    page = htmlq.parse(box["taken"])
    [banner] = [b for b in page.find("div", class_="depnote-bad") if "Port 9090 is in use by another program" in b.text]
    assert "9091 is free" in banner.text
    assert box["ws_offered"] == ["absent", "loopback"]                   # the click saved and applied 9091


def test_a_renewed_certificate_hands_out_no_file(box):
    page = htmlq.parse(box["renewed"])
    assert box["renewed_serial"] == [True] and page.by_id("one-time-passphrase").text
    assert "hands out no files" in page.text
    assert "data:" not in box["renewed"] and box["renewed_file"][:40] not in box["renewed"]


def test_a_stack_web_ui_is_saved_and_applied_through_its_form(box):
    def seen(step):                                  # the port's listener, its proxy rows, the page in Home's web server card
        scope, rows, home = box[step]
        home = htmlq.parse(home)
        group, = home.find("details", id="wsgrp-stopped")                # Graywolf isn't started
        return [scope, rows, "page 8500 · login" in home.within(group).text]
    assert seen("ui_local") == ["loopback", 1, True]
    assert seen("ui_remote") == ["exposed", 1, True]
    assert seen("ui_off") == ["absent", 0, False]


def test_homes_web_server_card_shows_a_running_and_a_stopped_stack(box):
    started, home, stopped = box["runs"]
    assert started and stopped
    home = htmlq.parse(home)
    names = {g["id"]: [n.text for n in home.within(g).find("a", class_="wsname")] for g in home.find("details", class_="wsgrp")}
    assert "Graywolf APRS @r1" in names["wsgrp-running"] and "Meshtastic @r1" in names["wsgrp-stopped"]


def test_doctor_finds_a_set_up_box_and_counts_a_missing_source(box):
    ok = [["systemctl", "ok"], ["char-device", "ok"], ["char-device", "ok"]]
    assert [[key, severity] for key, severity, _text in box["doctor"]] == [*ok, ["sources", "ok"]]
    assert [[key, severity] for key, severity, _text in box["doctor_less"]] == [*ok, ["sources", "warn"]]
    assert "provided by a binary artifact" in box["doctor"][-1][2] and "missing" not in box["doctor"][-1][2]
    assert box["sources_gone"] and box["doctor_less"][-1][2].endswith(f", {box['sources_gone']} missing")


def test_an_update_check_answers_as_simulated(box):
    assert box["checks"]
    for sid, text in box["checks"].items():
        assert "up to date" in text and "(simulated)" in text and "could not" not in text, sid
    assert "up to date" in box["upstream"] and "(simulated)" in box["upstream"]
    state = box["upstream_state"]
    assert state["latest"] == state["installed"] != "" and not state["error"]
    assert box["check_less"].startswith("No installed/comparable sources could be checked for 'meshcom'")      # as on a box


def test_install_stacks_installs_the_selected_stacks_only(box):
    assert "meshcom" in box["install"] and "chat" not in box["install"] and "(simulated)" in box["install"]
    assert box["installed"] == [[True, True], [False, False]]
    for step in ("build", "install"):
        page, builds = box[f"{step}_fails"]
        assert f"no space to {step}" in page and "Installed" not in page and builds == 1, step


def test_reset_sets_the_box_up_again(box):
    assert box["reset"] == ["exposed", "absent", "DL0DEM", ["active", "secure-default", True], "loraham"]
    assert box["reset_starts"] == [True, True]       # both node names are there again
    steps, = htmlq.parse(box["client_home"]).find("div", class_="cconnect")               # Meshtastic's web client
    assert "loses your messages" in steps.text
    assert box["reset_certs"] == [[], {}, True]      # a certificate of the same name can be issued again


def test_a_reset_says_which_steps_failed_and_the_demo_runs_on(box):
    assert box["reset_says"] == ["ok", "radio board: disk full; firewall: no rules"]
    assert box["reset_home"] == 200


_LINK_CHILD = r'''
import json, os
from lhpc_demo import shims


def behaviour(name):
    """What os.link answers in a folder of its own: the second name's content and mode, a taken name, an absent source."""
    os.mkdir(name)
    fd = os.open(name, os.O_RDONLY)
    with open(os.open("a", os.O_WRONLY | os.O_CREAT, 0o600, dir_fd=fd), "wb") as f:
        f.write(b"\x00key")
    out = []
    for src, dst in (("a", "b"), ("a", "b"), ("absent", "c")):
        try:
            os.link(src, dst, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
            with open(os.path.join(name, dst), "rb") as f:
                out.append([f.read().hex(), oct(os.stat(dst, dir_fd=fd).st_mode)])
        except (OSError, AttributeError) as e:
            out.append(type(e).__name__)
    return [*out, sorted(os.listdir(name))]


real = behaviour("real")
del os.link
shims.install()
print(json.dumps([real, behaviour("shim")]))
'''


def test_the_browsers_hard_link_shim_answers_as_the_real_function(tmp_path):
    r = subprocess.run([sys.executable, "-B", "-c", _LINK_CHILD], cwd=tmp_path, env={**os.environ, "PYTHONPATH": str(REPO / "demo")},
                       capture_output=True, text=True, timeout=60, check=False)
    assert r.returncode == 0, r.stderr[-2000:]
    real, shim = json.loads(r.stdout)
    assert real[1:] == ["FileExistsError", "FileNotFoundError", ["a", "b"]] and shim == real
