"""Why Home's Webserver box is not green: one line per page or port, worst first, each with its link; the same words in
the Webserver panel, a page's own panel and `lhpc webserver status`; and the level of every combination."""

from __future__ import annotations

import dataclasses
import io
import itertools

import pytest
import radios_fixture
from htmlq import parse
from lhpc.adapters.cli.main import main
from lhpc.core import config as cfgmod
from lhpc.core import exposure_hints, webserver
from lhpc.core.paths import Paths
from lhpc.core.probes import backends
from lhpc.core.probes.backends import FakeSystem, Listener, RealProcFs
from lhpc.core.services import ControllerService

HOME, EVERY = ["192.168.0.0/24"], ["0.0.0.0/0"]
REAL_STATUS = ControllerService.firewall_status
REAL_LISTENERS = RealProcFs.tcp_listeners              # at import: the suite blanks it for each test
KISS = ["./loraham-kiss-tnc", "--kiss-port", "8001", "--kiss-host", "0.0.0.0"]
MESHTASTIC = ["/opt/meshtasticd", "-c", "meshtasticd.yaml"]


def _open(*ports):
    return [Listener("ipv4", "0.0.0.0", p, p) for p in ports]


def _fw(*endpoints, ingress=()):
    """A verified secure-default firewall: {port: allowed sources} as endpoints and as nginx's own ports."""
    def scope(port, cidrs):
        return {"id": f"app.tcp-{port}", "proto": "tcp", "family": "dual", "addr": "*", "port": port, "selected": True, "allow_cidrs": cidrs}
    return {"installed": True, "config_ok": True, "live_ok": True, "transitional": False, "level": "ok",
            "line": "Firewall: on", "foreign": False,
            "candidate": {"mode": "secure-default", "endpoints": [scope(*e) for e in endpoints],
                          "proxy_ingress": [scope(*i) for i in ingress], "extra_allow": []}}


def _svc(tmp_path, monkeypatch, listeners, fw=None, cmdlines=None, **fake):
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    system = FakeSystem(listeners=listeners, cmdlines_data=cmdlines or {}, **fake).system
    svc = ControllerService(system=system, paths=Paths(runtime_root=tmp_path))
    if fw is not None:
        monkeypatch.setattr(type(svc), "firewall_status", lambda self: fw)
    return svc


def _applied(svc, console=None, page=None):
    """Save the console's and MeshCom r1's settings and record them as the ones nginx runs (None: not recorded)."""
    paths, record = svc._paths, {"console": {}, "proxies": []}
    if console is not None:
        cfgmod.save_webserver_config(paths, bind="0.0.0.0", port=8443, remote_exposed=True, **console)
        record["console"] = {"bind": "0.0.0.0", "port": 8443, **console}
    if page is not None:
        cfgmod.save_stackweb_config(paths, "meshcom@r1", mode="lan", port=8444, **page)
        svc._invalidate_config()
        record["proxies"] = [webserver.page_policy(svc.config().stackweb["meshcom@r1"])]
    webserver.write_evidence(paths, {"checked_at": "T", "applied_snapshot": record})
    svc._invalidate_config()


def _home(web, svc, **request):
    """(the box's pill, [(level, words, [link target])]) of the lines shown while the box is folded."""
    r = web(service_factory=lambda: svc).get("/", **request)
    assert r.status_code == 200
    doc = parse(r.get_data(as_text=True))
    box = doc.by_id("wsbox")
    pill = [*doc.within(box).find("button", class_="hintpill"),
            *(e for e in doc.within(box).find("span", class_="pill") if e.has_attr("title"))][0]
    folded = [e for e in doc.find("li", class_="wshint") if not box.index < e.index <= box.end]
    opened = [e for e in doc.find("li", class_="wshint") if box.index < e.index <= box.end]
    assert [e.text for e in folded] == [e.text for e in opened]
    out = []
    for e in folded:
        level, = {"warn", "bad"} & {c.removeprefix("wshint-") for c in e.classes}
        text = " ".join(e.text.split()).replace(" ,", ",").replace(" :", ":")        # .text spaces every tag boundary
        out.append((level, text, [a["href"] for a in doc.within(e).find("a")]))
    return pill, out


def _policy(mode, cidrs, scheme="https"):
    return {"access_mode": mode, "allowed_cidrs": cidrs, "scheme": scheme}


# (the applied policy, does the verified firewall limit the page, the level, words of the line, the link's name)
PAGES = {
    "no login": (_policy("no-auth", HOME), False, "bad", ("no login", "firewall doesn't limit"), "login setting"),
    "http": (_policy("no-auth", HOME, "http"), True, "bad", ("not encrypted", "reachable"), "https setting"),
    "no login, limited": (_policy("no-auth", HOME), True, "warn", ("no login", "only your allowed addresses"),
                          "login setting"),
    "open to all": (_policy("auth-everywhere", EVERY), False, "warn", ("login needed", "open to every address"),
                    "allowed addresses"),
    "no range": (_policy("auth-everywhere", []), False, "warn", ("login needed", "no allowed addresses"),
                 "allowed addresses"),
    "not applied": (None, False, "bad", ("reachable", "settings aren't applied yet"), "Apply"),
}


@pytest.mark.parametrize("policy,limited,level,words,link", PAGES.values(), ids=PAGES)
@pytest.mark.parametrize("which", ["console", "page"])
def test_a_page_that_is_not_fine_has_its_line_and_the_panel_and_the_status_say_the_same(
        tmp_path, monkeypatch, web, capsys, which, policy, limited, level, words, link):
    port, name = (8443, "LHPC console") if which == "console" else (8444, "MeshCom (QEMU) @r1")
    svc = _svc(tmp_path, monkeypatch, _open(port), _fw(ingress=[(port, HOME if limited else [])]))
    _applied(svc, **{which: policy or _policy("auth-everywhere", HOME)})
    if policy is None:
        webserver.write_evidence(svc._paths, {"checked_at": "T"})           # an Apply was never proven
    pill, lines = _home(web, svc)
    assert f"pill-{level}" in pill.classes
    assert len(lines) == 1, lines
    [(got, text, [href])] = lines
    assert got == level and text.startswith(f"{name}: ") and all(w in text for w in words) and text.endswith(link), text
    assert href == ("/stacks#webserver-row--lhpc-webgui" if which == "console"
                    else "/stacks?open=meshcom&radio=r1#stack-webserver-meshcom@r1--settings")
    said = text.removesuffix(link).strip()
    page = parse(web(service_factory=lambda: svc).get(href.split("#")[0]).get_data(as_text=True))
    assert page.by_id(href.split("#")[1]) is not None                       # the link's target is there
    panel = page.within(page.by_id("webserver-row--monitor" if which == "console"
                                   else "stack-webserver-meshcom@r1--info"))
    first = panel.find("p", class_="depnote")[0]
    assert first.text == said and f"depnote-{level}" in first.classes
    reds = [p.text for p in panel.find("p", class_="depnote-bad")]
    assert bool(reds) == (level == "bad")                                   # no other colour beside it
    assert not panel.find("p", class_="depnote-ok")
    if which == "console":
        monkeypatch.setattr("lhpc.adapters.cli.main.ControllerService", lambda *a, **k: svc)
        capsys.readouterr()
        assert main(["webserver", "status"]) == 0
        assert f"[{'danger' if level == 'bad' else 'warn'}] {said}" in capsys.readouterr().out


def test_a_safe_page_says_nothing_and_the_box_is_green(tmp_path, monkeypatch, web):
    svc = _svc(tmp_path, monkeypatch, _open(8443, 8444), _fw(ingress=[(8443, HOME), (8444, HOME)]))
    _applied(svc, console=_policy("auth-everywhere", HOME), page=_policy("local-open-remote-auth", HOME))
    pill, lines = _home(web, svc)
    assert (pill.text, lines) == ("secure", [])
    assert [w["level"] for w in svc.webserver_monitor().data["warnings"] if "listener" in w["text"]] == ["ok"]


def test_the_panel_still_warns_about_a_saved_setting_that_is_not_live(tmp_path, monkeypatch):
    # The live console asks for a certificate; the saved change to no-auth waits for its Apply.
    svc = _svc(tmp_path, monkeypatch, _open(8443), _fw(ingress=[(8443, HOME)]))
    _applied(svc, console=_policy("auth-everywhere", HOME))
    cfgmod.save_webserver_config(svc._paths, bind="0.0.0.0", port=8443, remote_exposed=True, **_policy("no-auth", HOME))
    svc._invalidate_config()
    assert svc.security_pill()["level"] == "ok"
    assert [w["level"] for w in svc.webserver_monitor().data["warnings"]
            if "without client authentication" in w["text"]] == ["danger"]


FW_PORTS = "/stacks#firewall-row--configure"
PORTS = {
    "open": (_open(8001), KISS, _fw((8001, [])), {}, "bad", ("LoRaHAM KISS TNC", "port 8001", "no login and open to everyone"),
             "allowed addresses", "#stack-settings-kiss"),
    "open, no list of its own": (_open(4403), MESHTASTIC, _fw((4403, [])), {}, "bad",
                                 ("Meshtastic", "port 4403", "open to everyone"), "Firewall", FW_PORTS),
    "not verified": (_open(4403), MESHTASTIC, None, {}, "bad", ("Meshtastic", "port 4403", "firewall isn't verified"),
                     "Firewall", "/stacks?open=firewall#firewall-row"),
    "limited": (_open(8001), KISS, _fw((8001, HOME)), {}, "warn", ("port 8001", "no login", "only your allowed addresses"),
                "allowed addresses", "#stack-settings-kiss"),
    "no port known": (_open(8770), ["./loraham-kiss-tnc"], None, {}, "warn",
                      ("LoRaHAM KISS TNC", "runs", "can't tell which port"), "restart the app", "#stackrow-kiss"),
    "another program": (_open(8001), ["/usr/bin/other"], None, {"owners": {8001: 70}}, "warn",
                        ("Port 8001 of LoRaHAM KISS TNC", "used by another program"), "Ports", FW_PORTS),
}


@pytest.mark.parametrize("listeners,argv,fw,fake,level,words,link,target", PORTS.values(), ids=PORTS)
def test_an_apps_port_that_is_not_fine_has_its_line(tmp_path, monkeypatch, web, listeners, argv, fw, fake, level, words,
                                                    link, target):
    svc = _svc(tmp_path, monkeypatch, listeners, fw, {70: argv}, **fake)
    pill, lines = _home(web, svc)
    assert f"pill-{level}" in pill.classes
    assert len(lines) == 1, lines
    [(got, text, [href])] = lines
    assert got == level and all(w in text for w in words) and text.endswith(link), text
    assert href.endswith(target)
    monkeypatch.setattr(ControllerService, "firewall_status", REAL_STATUS)  # the panel needs the whole status
    page = parse(web(service_factory=lambda: svc).get(href.split("#")[0]).get_data(as_text=True))
    assert page.by_id(href.split("#")[1]) is not None


def test_the_worst_line_comes_first_and_many_of_a_kind_share_one(tmp_path, monkeypatch, web):
    svc = _svc(tmp_path, monkeypatch, _open(8443, 8444, 8001, 4403, 9443),
               _fw((8001, HOME), (4403, []), (9443, []), ingress=[(8443, HOME), (8444, HOME)]),
               {70: MESHTASTIC, 42: KISS})
    _applied(svc, console=_policy("no-auth", HOME), page=_policy("no-auth", HOME, "http"))
    _pill, lines = _home(web, svc)
    assert [lvl for lvl, _t, _h in lines] == ["bad", "bad", "bad", "warn", "warn"]
    assert [t.split(":")[0] for _l, t, _h in lines] == [
        "MeshCom (QEMU) @r1", "Meshtastic @r1 port 4403", "Meshtastic @r1 port 9443", "LHPC console",
        "LoRaHAM KISS TNC @r1 port 8001"]
    rows = [{**svc.dashboard_webservers()[0], "in_summary": False}]
    rows += [{"kind": "stack", "name": f"App {n}", "sid": f"app{n}", "pid": f"app{n}@r1", "rid": "r1", "in_summary": True,
             "port": 8444 + n, "posture": webserver.posture(local=False, public=False, access_mode="no-auth"),
             "listen_scope": "exposed", "live": True, "enabled": True, "anchor": ""} for n in range(3)]
    monkeypatch.setattr(ControllerService, "dashboard_webservers", lambda self, **k: rows)
    _pill, [(level, text, hrefs)] = _home(web, svc)
    assert level == "bad" and text.startswith("App 0, App 1, App 2: no login")
    assert hrefs == [f"/stacks?open=app{n}&radio=r1#stack-webserver-app{n}@r1--settings" for n in range(3)]


@pytest.mark.parametrize("lists,words", [
    ([True] * 3, "allowed addresses"), ([False] * 3, "Firewall"), ([True, False, True], "allowed addresses / Firewall")])
def test_a_shared_line_of_ports_names_the_setting_they_have(lists, words):
    rows = [("warn", "port-lan", {"kind": "port", "name": "App", "sid": "app", "port": str(n), "has_bind": own})
            for n, own in enumerate(lists)]
    [line] = exposure_hints.lines(rows)
    assert line["link"] == words and [i["allow_list"] for i in line["items"]] == lists


def test_a_page_nobody_serves_does_not_colour_the_box_but_only_when_that_is_known(tmp_path, monkeypatch, web):
    risky = _policy("no-auth", EVERY, "http")
    svc = _svc(tmp_path, monkeypatch, [Listener("ipv4", "127.0.0.1", 8770, 1)], _fw(), {70: MESHTASTIC})
    _applied(svc, console=risky)
    cfgmod.save_stackweb_config(svc._paths, "meshtastic@r1", mode="lan", port=8445, **risky)
    svc._invalidate_config()
    pill, lines = _home(web, svc)
    assert (pill.text, lines) == ("secure", [])
    doc = parse(web(service_factory=lambda: svc).get("/").get_data(as_text=True))
    box = doc.within(doc.by_id("wsbox"))
    for name, tag in (("LHPC", "span"), ("Meshtastic", "a")):               # each of the two rows says so itself
        [_row] = [r for r in box.find("div", class_="wsline") if r.text.startswith(name) and any(
            p.text.startswith("proxy not active") for p in box.within(r).find(tag, class_="pill"))]
    # nginx answered this very request: the console is served, whatever the list says
    assert svc.security_pill(svc.dashboard_webservers(served_via_nginx=True))["level"] == "bad"
    # no listener list: nothing is proven absent
    pill, lines = _home(web, _svc(tmp_path, monkeypatch, [], _fw(), {70: MESHTASTIC}))
    assert "pill-bad" in pill.classes and lines[0][1].startswith("Can't be read right now")
    for safe in ("console", "page"):                                        # each of the two rows counts, then neither
        if safe == "console":
            cfgmod.save_webserver_config(svc._paths, bind="127.0.0.1", port=8443, remote_exposed=False)
        else:
            cfgmod.save_stackweb_config(svc._paths, "meshtastic@r1", mode="lan", port=8445,
                                        **_policy("auth-everywhere", HOME))
        pill, lines = _home(web, _svc(tmp_path, monkeypatch, [], _fw(), {70: MESHTASTIC}))
        assert (pill.text, [lvl for lvl, _t, _h in lines]) == (
            ("exposed", ["bad"]) if safe == "console" else ("unknown", ["warn"]))


@pytest.mark.parametrize("saved,label,level", [
    (_policy("no-auth", EVERY, "http"), "exposed", "bad"), (_policy("auth-everywhere", EVERY), "review", "warn"),
    (_policy("auth-everywhere", HOME), "unknown", "warn")], ids=["no login", "public range", "nothing unsafe"])
def test_a_running_nginx_whose_applied_record_is_lost_is_never_green(tmp_path, monkeypatch, web, saved, label, level):
    # nginx still has the page on 8445 without a login; port 8446 is saved, not applied.
    svc = _svc(tmp_path, monkeypatch, [Listener("ipv4", "127.0.0.1", 8443, 1), *_open(8445)], _fw(), {70: MESHTASTIC})
    cfgmod.save_stackweb_config(svc._paths, "meshtastic@r1", mode="lan", port=8446, **saved)
    svc._invalidate_config()
    served = {"stack_id": "meshtastic@r1", "mode": "lan", "bind": "0.0.0.0", "port": 8445, **_policy("no-auth", EVERY)}
    webserver.write_evidence(svc._paths, {"checked_at": "T", "applied_snapshot": {"console": {}, "proxies": [served]}})
    through_nginx = {"headers": {"X-LHPC-Peer": "192.0.2.7"}}
    pill, lines = _home(web, svc, **through_nginx)                          # the record is there: the page itself is named
    assert (pill.text, len(lines)) == ("exposed", 1)
    assert lines[0][0] == "bad" and all(w in lines[0][1] for w in ("Meshtastic", "no login")), lines
    webserver.write_evidence(svc._paths, {"checked_at": "T"})
    pill, lines = _home(web, svc, **through_nginx)
    assert (pill.text, len(lines)) == (label, 1), lines
    assert (lines[0][0], lines[0][2]) == (level, ["/"]) and "Can't be read right now" in lines[0][1]


@pytest.mark.parametrize("listeners,level", [([], "warn"), ([Listener("ipv4", "127.0.0.1", 8770, 1)], "ok")],
                         ids=["not read", "read"])
def test_saved_local_http_is_green_in_the_panels_only_when_the_listeners_were_read(tmp_path, monkeypatch, web, listeners, level):
    svc = _svc(tmp_path, monkeypatch, listeners, _fw())
    cfgmod.save_webserver_config(svc._paths, bind="127.0.0.1", port=8443, remote_exposed=False, scheme="http",
                                  access_mode="no-auth")
    cfgmod.save_stackweb_config(svc._paths, "meshcom@r1", mode="local", port=8444, scheme="http",
                                 access_mode="no-auth")
    svc._invalidate_config()
    assert [svc.webserver_monitor().data["posture"][k] for k in ("scheme_level", "sec_level")] == [level] * 2
    assert [svc.stack_web_view("meshcom@r1")["posture"][k] for k in ("scheme_level", "sec_level")] == [level] * 2
    pill, lines = _home(web, svc)
    assert (pill.text, [lvl for lvl, _t, _h in lines]) == (("secure", []) if level == "ok" else ("unknown", ["warn"]))


def test_what_cannot_be_read_has_one_line_in_its_worst_colour(tmp_path, monkeypatch, web):
    svc = _svc(tmp_path, monkeypatch, [], _fw(), {70: MESHTASTIC})
    risky = _policy("no-auth", EVERY)
    _applied(svc, console=risky)
    for n, page in enumerate(("meshtastic@r1", "meshcom@r1")):
        cfgmod.save_stackweb_config(svc._paths, page, mode="lan", port=8445 + n, **risky)
    svc._invalidate_config()
    unsafe = [r for r in svc.dashboard_webservers() if r.get("posture") and r["posture"]["sec_level"] == "bad"]
    assert len(unsafe) >= 2
    monkeypatch.setattr(ControllerService, "dashboard_webservers", lambda self, **k: [*unsafe, *unsafe[1:]])
    pill, lines = _home(web, svc)
    assert "pill-bad" in pill.classes
    assert [(lvl, hrefs) for lvl, _t, hrefs in lines] == [("bad", ["/"])]
    assert [h["kind"] for h in svc.security_pill([*unsafe, *unsafe])["hints"]] == ["unread"]


def _proc_tables(monkeypatch, tables):
    """The two real socket tables: {path: [listening port on every address] or the error its read raises}."""
    def _open_table(path, *a, **k):
        if path not in tables:
            return open(path, *a, **k)
        if isinstance(tables[path], OSError):
            raise tables[path]
        zero = "0" * (32 if path.endswith("6") else 8)
        rows = [f" {n}: {zero}:{p:04X} {zero}:0000 0A 0:0 0:0 0 1000 0 {n + 1} 1" for n, p in enumerate(tables[path])]
        return io.StringIO("\n".join(["  sl local_address", *rows]))
    monkeypatch.setattr(backends, "open", _open_table, raising=False)
    monkeypatch.setattr(FakeSystem, "tcp_listeners", REAL_LISTENERS)


@pytest.mark.parametrize("v4,v6,kind", [
    ([8444], [22], "page-noauth"), ([8444], FileNotFoundError(), "page-noauth"),
    (PermissionError(), [22], "unread"), ([8444], PermissionError(), "unread")],
    ids=["both read", "IPv6 off", "IPv4 not read", "IPv6 not read"])
def test_half_a_listener_list_never_makes_the_box_green(tmp_path, monkeypatch, v4, v6, kind):
    _proc_tables(monkeypatch, {"/proc/net/tcp": v4, "/proc/net/tcp6": v6})
    svc = _svc(tmp_path, monkeypatch, [], _fw())
    _applied(svc, page=_policy("no-auth", EVERY))
    pill = svc.security_pill()
    assert (pill["level"], [h["kind"] for h in pill["hints"]]) == ("bad", [kind])


def test_unread_listeners_never_say_that_remote_access_is_closed(tmp_path, monkeypatch, capsys):
    svc = _svc(tmp_path, monkeypatch, [], _fw())
    _applied(svc, console=_policy("no-auth", EVERY), page=_policy("no-auth", EVERY))
    assert svc.webserver_disable_remote().ok                                 # saved, not applied: nginx still listens
    cfgmod.save_stackweb_config(svc._paths, "meshcom@r1", mode="local", port=8444, **_policy("no-auth", HOME))
    svc._invalidate_config()
    mon, page = svc.webserver_monitor().data, svc.stack_web_view("meshcom@r1")
    assert mon["effective"]["remote_listener"] == mon["effective"]["listener_scope"] == "unknown"
    for view, port in ((mon, "8443"), (page, "8444")):
        assert view["posture"]["sec_level"] == "warn"
        assert not [w for w in view["warnings"] if "loopback only" in w["text"]]
        assert [w["level"] for w in view["warnings"] if port in w["text"] and "can't be read" in w["text"]] == ["warn"]
    monkeypatch.setattr("lhpc.adapters.cli.main.ControllerService", lambda *a, **k: svc)
    capsys.readouterr()
    assert main(["webserver", "status"]) == 0
    said = capsys.readouterr().out
    assert "remote_listener=unknown" in said and "loopback only" not in said


@pytest.mark.parametrize("listeners,level", [([], "warn"), ([Listener("ipv4", "127.0.0.1", 8770, 1)], "ok")],
                         ids=["not read", "read"])
def test_safe_saved_settings_of_open_pages_are_green_only_when_the_listeners_were_read(tmp_path, monkeypatch, web, listeners,
                                                                                       level):
    svc = _svc(tmp_path, monkeypatch, listeners, _fw())
    _applied(svc, console=_policy("no-auth", EVERY), page=_policy("no-auth", EVERY))
    cfgmod.save_webserver_config(svc._paths, bind="0.0.0.0", port=8443, remote_exposed=True, **_policy("auth-everywhere", HOME))
    cfgmod.save_stackweb_config(svc._paths, "meshcom@r1", mode="lan", port=8444, **_policy("auth-everywhere", HOME))
    svc._invalidate_config()                                                 # saved, not applied: no login runs
    for posture in (svc.webserver_monitor().data["posture"], svc.stack_web_view("meshcom@r1")["posture"]):
        assert (posture["sec_level"], posture["iface_level"]) == (level, level)
    monkeypatch.setattr(ControllerService, "firewall_status", REAL_STATUS)  # the panel needs the whole status
    page = parse(web(service_factory=lambda: svc).get("/stacks?open=meshcom&radio=r1").get_data(as_text=True))
    [says] = [s.text for s in page.within(page.by_id("stack-webserver-meshcom@r1--info")).find("strong") if "8444" in s.text]
    assert ("not listening" in says, "can't be read" in says) == ((True, False) if level == "ok" else (False, True))


@pytest.mark.parametrize("listeners,level", [([], "bad"), ([Listener("ipv4", "127.0.0.1", 8770, 1)], "ok")],
                         ids=["not read", "read"])
def test_a_stopped_apps_saved_page_counts_while_the_listeners_are_not_read(tmp_path, monkeypatch, listeners, level):
    svc = _svc(tmp_path, monkeypatch, listeners, _fw())                      # nginx serves a page without its app
    cfgmod.save_stackweb_config(svc._paths, "meshcom@r1", mode="lan", port=8444, **_policy("no-auth", EVERY))
    svc._invalidate_config()
    assert svc.security_pill()["level"] == level


def test_a_live_page_of_a_radio_not_in_use_links_to_the_consoles_apply(tmp_path, monkeypatch, web):
    svc = _svc(tmp_path, monkeypatch, _open(8444), _fw())
    _applied(svc, page=_policy("no-auth", EVERY))
    radios_fixture.write(tmp_path, (dataclasses.replace(radios_fixture.R1, enabled=False),))
    svc._invalidate_config()
    _pill, [(level, text, [href])] = _home(web, svc)
    assert level == "bad" and "MeshCom" in text and "radio" in text and text.endswith("Apply")
    page = parse(web(service_factory=lambda: svc).get(href.split("#")[0]).get_data(as_text=True))
    panel = page.within(page.by_id(href.split("#")[1]))
    assert "Apply" in [b.text for b in panel.find("button")]


def test_what_cannot_be_read_is_never_green_and_a_red_row_stays_red(tmp_path, monkeypatch, web):
    def broken(self, *a, **k):
        raise OSError("unreadable")
    monkeypatch.setattr(ControllerService, "firewall_status", broken)
    pill, [(level, text, hrefs)] = _home(web, _svc(tmp_path, monkeypatch, _open(8770)))
    assert (pill.text, level, hrefs) == ("unknown", "warn", ["/"]) and "Can't be read right now" in text
    pill, lines = _home(web, _svc(tmp_path, monkeypatch, _open(4403), cmdlines={70: MESHTASTIC}))
    assert "pill-bad" in pill.classes and [lvl for lvl, _t, _h in lines] == ["bad", "warn"]
    monkeypatch.setattr(ControllerService, "firewall_status", REAL_STATUS)
    monkeypatch.setattr(ControllerService, "dashboard_webservers", broken)
    pill, [(level, text, _hrefs)] = _home(web, _svc(tmp_path, monkeypatch, _open(8770), _fw()))
    assert (pill.text, level) == ("unknown", "warn") and "Can't be read right now" in text


@pytest.mark.parametrize("port,ip,argv,fw,level", [
    (9443, "0.0.0.0", MESHTASTIC, None, "bad"),
    (9443, "0.0.0.0", MESHTASTIC, _fw((9443, HOME)), "warn"),
    (18083, "127.0.0.1", ["/x"], None, "ok"),
    (18083, "0.0.0.0", ["/x"], None, "bad"),
], ids=["https open", "https limited", "http local", "http open"])
def test_the_link_to_an_apps_own_page_has_the_colour_of_its_port(tmp_path, monkeypatch, web, port, ip, argv, fw, level):
    svc = _svc(tmp_path, monkeypatch, [Listener("ipv4", ip, port, 1)], fw, {70: argv})
    doc = parse(web(service_factory=lambda: svc).get("/").get_data(as_text=True))
    link, = [a for a in doc.find("a", class_="iface-web") if (a["href"] or "").endswith(f":{port}") and a.has_class("wsurl")]
    pill = max((e for e in doc.find("span", class_="pill") if e.index < link.index <= e.end), key=lambda e: e.index)
    assert f"pill-{level}" in pill.classes


@pytest.mark.parametrize("scope,ports,level", [
    ("exposed", ["ok", "bad", "warn"], "bad"), ("exposed", ["warn"], "warn"), ("loopback", ["ok"], "ok"),
    ("loopback", [], "ok"), ("exposed", [], "warn"),
])
def test_the_link_takes_the_worst_row_of_its_port_and_is_not_green_without_one(scope, ports, level):
    page = {"kind": "stack", "component": "app", "rid": "r1", "live": False, "direct_port": "9000", "direct_scope": scope,
            "posture": None}
    rows = [page] + [{"kind": "port", "component": "app", "rid": "", "port": "9000", "bind": "", "live_scope": "exposed",
                      "exposure": {"level": lvl, "label": lvl}} for lvl in ports]
    [row] = [r for r in webserver.home_rows(rows, None) if r["kind"] == "stack"]
    assert row["direct_level"] == level


# ---- the level of every combination --------------------------------------------------------------------------------

def _level_before(local, public, mode, has_cidrs, scheme, limited):
    """The level of a page before this rule set (0.17.1), kept here as the reference."""
    authed = mode in ("local-open-remote-auth", "auth-everywhere")
    if local:
        return "ok" if scheme == "https" else "warn"
    if scheme != "https" or (not authed and not (limited and not public and has_cidrs)):
        return "bad"
    return "ok" if authed and has_cidrs and not public else "warn"


SAVED = list(itertools.product([True, False], ["no-auth", "local-open-remote-auth", "auth-everywhere", "typo"],
                               [(), tuple(HOME), tuple(EVERY)], ["https", "http"]))
APPLIED = [None, *itertools.product(["no-auth", "local-open-remote-auth", "auth-everywhere", "typo"],
                                    [(), tuple(HOME), tuple(EVERY)], ["https", "http"])]


def _combinations():
    """(case, the level before, the page's row now) of every saved setting x applied setting x listener x firewall."""
    for (local, mode, cidrs, scheme), applied, scope, limited in itertools.product(
            SAVED, APPLIED, ["exposed", "loopback", "absent", None], [True, None]):
        ap = applied and dict(zip(("access_mode", "allowed_cidrs", "scheme"), applied))
        desired = {"local": local, "public": cidrs == tuple(EVERY), "access_mode": mode, "has_cidrs": bool(cidrs),
                   "scheme": scheme}
        if scope == "loopback":
            before = _level_before(True, False, mode, True, (ap or desired)["scheme"], limited)
        elif scope == "exposed":
            before = "bad" if not ap else _level_before(False, ap["allowed_cidrs"] == tuple(EVERY), ap["access_mode"],
                                                        bool(ap["allowed_cidrs"]), ap["scheme"], limited)
        else:
            before = _level_before(local, desired["public"], mode, bool(cidrs), scheme, limited)
        posture = webserver.posture_for(desired, ap, scope, firewall_contained=limited)
        yield ((local, mode, cidrs, scheme, applied, scope, limited), before,
               {"kind": "stack", "name": "App", "posture": posture, "listen_scope": scope, "in_summary": scope != "absent"})


def test_only_a_page_of_this_box_alone_and_a_page_nobody_serves_got_greener(tmp_path, monkeypatch):
    svc, seen, changed = _svc(tmp_path, monkeypatch, _open(8770)), 0, set()
    for case, before, row in _combinations():
        scope, seen = case[-2], seen + 1
        now = svc.security_pill([row])["level"]
        if now != before:
            changed.add((scope, before, now))
        if scope == "absent":                       # counted when the listeners were not read: its saved colour stays
            now = svc.security_pill([{**row, "in_summary": True}])["level"]
            assert now == before or (case[0] and case[3] == "http" and (before, now) == ("warn", "ok")), case
    assert seen == len(SAVED) * len(APPLIED) * 8
    assert changed == {("loopback", "warn", "ok"), ("absent", "warn", "ok"), ("absent", "bad", "ok"), (None, "ok", "warn")}


def test_every_combination_has_a_line_in_its_colour_or_none_when_green(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch, _open(8770))
    for case, _before, row in _combinations():
        pill = svc.security_pill([row])
        assert [h["level"] for h in pill["hints"]] == ([] if pill["level"] == "ok" else [pill["level"]]), case
        said = {w["level"] for w in webserver.exposure_warnings(
            remote=True, access_mode="auth-everywhere", allowed_cidrs=HOME, bind="0.0.0.0", port=8444,
            live_scope=case[-2], posture=row["posture"], name="App")}
        if case[-2] == "exposed":                   # the panel: the same worst colour
            worst = "bad" if "danger" in said else "warn" if "warn" in said else "ok"
            assert worst == pill["level"], case
