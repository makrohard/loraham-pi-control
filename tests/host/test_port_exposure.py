"""Network exposure for no-auth service ports: the kiss `--bind` / meshcore `wifi.allow`
allow-list settings (their own 'Network exposure' settings block, shown on the settings page AND
the confirm:start panel) and the dashboard 'a line per open port' with its exposure colour."""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from lhpc.core import commands
from lhpc.core.config import Config
from lhpc.core import procident
from lhpc.core.model import emit_param
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem, RealProcFs
from lhpc.core.services import ControllerService
from lhpc.core.webserver import port_exposure


def _svc(tmp_path):
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    return ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))


# --- exposure classification: green local / yellow LAN / red public ------------------------------

@pytest.mark.parametrize("bind,expect", [
    ("127.0.0.1", ("ok", "local")),
    ("127.0.0.0/8", ("ok", "local")),
    ("192.168.0.0/24", ("warn", "LAN")),
    ("10.0.0.5", ("warn", "LAN")),
    ("0.0.0.0/0", ("bad", "public")),
    ("", ("ok", "local")),           # empty -> fail closed to local
    ("::1", ("ok", "local")),        # IPv6 -> fail closed to local (IPv4-only feature)
])
def test_port_exposure(bind, expect):
    assert port_exposure(bind) == expect


# --- the 'Network exposure' settings block (settings page + confirm:start both use this) ----------

@pytest.mark.parametrize("stack", ["kiss", "meshcore"])
def test_network_exposure_is_its_own_settings_block(tmp_path, stack):
    groups = _svc(tmp_path).config_param_groups(stack)
    ne = [g for g in groups if g["name"] == "Network exposure"]
    assert ne, f"{stack} should render its own 'Network exposure' block"
    labels = " ".join(r.get("label", "") for g in ne for r in g["rows"]).lower()
    assert "allow-list" in labels


# --- kiss passes the allow-list to the binary as `--bind` ----------------------------------------

def test_kiss_run_argv_carries_bind_param(tmp_path):
    comp = _svc(tmp_path).stack("kiss").component("loraham-kiss-tnc")
    assert "{param:kiss_bind}" in comp.run_argv
    p = next(x for x in comp.run_params if x.name == "kiss_bind")
    assert p.arg == "--bind" and p.validator == "bind" and p.group == "Network exposure"
    assert emit_param(p, "192.168.0.0/24") == ["--bind", "192.168.0.0/24"]


@pytest.mark.parametrize("values,tail", [
    ({}, ["--bind", "127.0.0.1"]),
    ({"kiss_bind": "10.0.0.0/24", "kiss_host": "127.0.0.1"}, ["--bind", "10.0.0.0/24", "--kiss-host", "127.0.0.1"]),
])
def test_kiss_starts_with_its_bind_host_after_the_allow_list(tmp_path, values, tail):
    """--bind sets the address again, so a typed bind host counts only when it comes after it; empty passes none."""
    svc = _svc(tmp_path)
    assert not values or svc.save_stack_config("kiss", values).ok
    comp = svc.stack("kiss").component("loraham-kiss-tnc")
    argv = commands.expand_argv(comp.run_argv, comp, svc.stack_config(comp.id, comp.band), Config().operator,
                                str(tmp_path), "src", comp.band, inst=commands.Instance("r1"))
    at = argv.index("--bind")
    assert argv[at:at + len(tail)] == tail and ("--kiss-host" in argv) == ("kiss_host" in values), argv


# --- meshcore drives the upstream `wifi.allow` config key ----------------------------------------

def test_meshcore_allow_targets_wifi_allow_key(tmp_path):
    comp = _svc(tmp_path).stack("meshcore").component("meshcore-node")
    p = next(x for x in comp.config_file.params if x.name == "meshcore_allow")
    assert p.key == "allow" and p.section == "companion"
    assert p.validator == "bind" and p.group == "Network exposure"


# --- dashboard: a port line, exposure-coloured pill + a per-service logs link ---------------------

def _dash_body(web, tmp_path, monkeypatch, rows):
    monkeypatch.setattr(ControllerService, "dashboard_webservers", lambda self, **k: rows)
    return web(service_factory=lambda: _svc(tmp_path)).get("/").get_data(as_text=True)


def _port_pill(body):
    """The port line's own pill (the page's security and firewall pills carry the same colour classes)."""
    from htmlq import parse
    pills = parse(body).find("span", class_="wsaddr")
    assert len(pills) == 1, [p.text for p in pills]
    return pills[0]


_CONSOLE = {"kind": "console", "name": "LHPC", "port": "8770", "logs_component": None,
            "posture": {"auth": "open", "iface": "loopback", "sec_level": "ok", "scheme": "https",
                        "auth_level": "ok", "iface_level": "ok", "scheme_level": "ok",
                        "run": "lhpc-web", "run_level": "ok"}}


@pytest.mark.parametrize("level,label,color", [
    ("ok", "local", "pill-ok"), ("warn", "LAN", "pill-warn"), ("bad", "public", "pill-bad"),
    ("ok", "blocked by firewall", "pill-ok"), ("bad", "public · firewall not verified", "pill-bad")])
def test_dashboard_port_line_colour_and_logs(web, tmp_path, monkeypatch, level, label, color):
    rows = [_CONSOLE,
            {"kind": "port", "name": "KISS TNC", "sid": "kiss", "rid": "", "port": "8001",
             "exposure": {"level": level, "label": label}, "logs_component": "loraham-kiss-tnc"}]
    body = _dash_body(web, tmp_path, monkeypatch, rows)
    pill = _port_pill(body)
    assert pill.classes == {"pill", color, "wsaddr"} and ":8001" in pill.text and label in pill.text, pill.text
    assert 'href="/logs/loraham-kiss-tnc"' in body          # per-service logs link (kiss/meshcore)
    assert 'href="/stacks?open=kiss' in body                # the name links to the stack


def test_dashboard_meshtastic_api_line_is_public_without_logs(web, tmp_path, monkeypatch):
    rows = [_CONSOLE,
            {"kind": "port", "name": "Meshtastic", "sid": "meshtastic", "rid": "", "port": "4403",
             "exposure": {"level": "bad", "label": "public"}, "logs_component": None}]
    body = _dash_body(web, tmp_path, monkeypatch, rows)
    pill = _port_pill(body)
    assert pill.classes == {"pill", "pill-bad", "wsaddr"} and ":4403" in pill.text and "public" in pill.text, pill.text
    assert "/logs/" not in body                             # no logs link on the meshtastic API line


def test_dashboard_loopback_port_shows_127_and_exposed_shows_reached_host(web, tmp_path, monkeypatch):
    # Host is decided from the LIVE listener scope, NOT the saved allow-list `exposure`: a service
    # whose saved policy reads "public" but is actually bound loopback (MeshCom QEMU, no bind knob)
    # must stay 127.0.0.1; only a genuinely exposed live listener uses the reached host.
    rows = [_CONSOLE,
            {"kind": "port", "name": "KISS TNC", "sid": "kiss", "rid": "", "port": "8001",
             "live_scope": "loopback", "exposure": {"level": "bad", "label": "public"},
             "logs_component": "loraham-kiss-tnc"}]
    body = _dash_body(web, tmp_path, monkeypatch, rows)
    assert "127.0.0.1:8001" in body and "localhost:8001" not in body   # live loopback -> 127.0.0.1
    rows[1]["live_scope"] = "exposed"
    body = _dash_body(web, tmp_path, monkeypatch, rows)
    assert "localhost:8001" in body                         # live exposed -> the reached host (test client)


# --- webserver-box port pin: copyable address, viewer-correct host, no dead links ----------------
# Behaviour facts (rendered address VALUES, link TARGETS via htmlq) — not markup/CSS-class strings.

def _dash_body_h(web, tmp_path, monkeypatch, rows, headers):
    # Host defaults to the always-allowed "localhost"; only X-LHPC-Peer varies (local vs remote).
    monkeypatch.setattr(ControllerService, "dashboard_webservers", lambda self, **k: rows)
    return web(service_factory=lambda: _svc(tmp_path)).get("/", headers=headers).get_data(as_text=True)


def _port_row(scope):
    return [_CONSOLE,
            {"kind": "port", "name": "Meshtastic", "sid": "meshtastic", "rid": "", "port": "4403",
             "scheme": "tcp", "live_scope": scope, "exposure": {"level": "bad", "label": "public"},
             "logs_component": None}]


def _hrefs(body):
    from htmlq import parse
    return [a["href"] for a in parse(body).find("a") if a["href"]]


def test_port_pin_is_never_an_inert_tcp_anchor(web, tmp_path, monkeypatch):
    # A tcp:// URL has no browser handler; the address is COPYABLE TEXT, never an <a href="tcp://…">.
    for scope, peer in (("loopback", "remote"), ("exposed", "remote"), ("loopback", "loopback")):
        body = _dash_body_h(web, tmp_path, monkeypatch, _port_row(scope), {"X-LHPC-Peer": peer})
        assert not any(h.startswith("tcp://") for h in _hrefs(body))    # rule-10: absence over a namespace; no value is compared by its prefix; no inert tcp:// link
        assert "4403" in body                                          # the address is still shown


def test_port_pin_remote_loopback_is_local_only_with_stack_link(web, tmp_path, monkeypatch):
    # Remote browser + loopback-only listener: truthful 'local only' address (not a dead 127.0.0.1
    # service link, not a fabricated request-host link); the stack name is the navigable link.
    body = _dash_body_h(web, tmp_path, monkeypatch, _port_row("loopback"), {"X-LHPC-Peer": "remote"})
    assert "127.0.0.1:4403" in body and "local only" in body
    assert any("/stacks?open=meshtastic" in h for h in _hrefs(body))   # stack name links to Settings
    assert "localhost:4403" not in body                                # no fabricated request-host


def test_port_pin_remote_exposed_shows_reached_host(web, tmp_path, monkeypatch):
    body = _dash_body_h(web, tmp_path, monkeypatch, _port_row("exposed"), {"X-LHPC-Peer": "remote"})
    assert "localhost:4403" in body                          # live-exposed -> the reached host


def test_port_pin_local_viewer_loopback_shows_127(web, tmp_path, monkeypatch):
    body = _dash_body_h(web, tmp_path, monkeypatch, _port_row("loopback"), {"X-LHPC-Peer": "loopback"})
    assert "127.0.0.1:4403" in body                          # local viewer: the loopback address works


# --- enabled proxy pin: link only where the proxy LIVE-listens (never a dead proxy URL) ----------

def _proxy_row(listen_scope):
    posture = {"auth": "open", "auth_level": "ok", "iface": listen_scope, "iface_level": "ok",
               "scheme": "https", "scheme_level": "ok", "run": "up", "run_level": "ok"}
    return [_CONSOLE,
            {"kind": "stack", "name": "MeshCom", "sid": "meshcom", "rid": "", "enabled": True, "port": 8444,
             "listen_scope": listen_scope, "posture": posture,
             "direct_port": "", "direct_scheme": "", "direct_scope": "absent"}]


def test_proxy_pin_remote_loopback_has_no_request_host_service_link(web, tmp_path, monkeypatch):
    # nginx listens on 127.0.0.1:8444 only; a REMOTE viewer must not get a reached-host proxy link.
    body = _dash_body_h(web, tmp_path, monkeypatch, _proxy_row("loopback"), {"X-LHPC-Peer": "remote"})
    assert not any(":8444" in h for h in _hrefs(body))       # no dead proxy service link
    assert any("/stacks?open=meshcom" in h for h in _hrefs(body))   # internal Settings link instead


def test_proxy_pin_absent_has_no_service_link_even_for_local_viewer(web, tmp_path, monkeypatch):
    # Proxy configured but NOT listening: no service link for anyone (not even 127.0.0.1) — Apply.
    for peer in ("remote", "loopback"):
        body = _dash_body_h(web, tmp_path, monkeypatch, _proxy_row("absent"), {"X-LHPC-Peer": peer})
        assert not any(":8444" in h for h in _hrefs(body))   # no proxy socket link at all
        assert "Apply" in body                                # tells the operator to Apply
        assert any("/stacks?open=meshcom" in h for h in _hrefs(body))


# --- absent listeners are shown as ABSENT, never as a working/loopback address -------------------

def _direct_row(direct_scope):
    return [_CONSOLE,
            {"kind": "stack", "name": "MeshCom", "sid": "meshcom", "rid": "", "enabled": False, "port": None,
             "posture": None, "listen_scope": None,
             "direct_port": "18083", "direct_scheme": "http", "direct_scope": direct_scope}]


def test_direct_web_absent_has_no_service_anchor_even_for_local_viewer(web, tmp_path, monkeypatch):
    # A degraded not-proxied web UI whose listener is DOWN: no clickable http://127.0.0.1:18083 link
    # for anyone (it's ABSENT, not local-only) — an internal 'listener absent' link instead.
    for peer in ("loopback", "remote"):
        body = _dash_body_h(web, tmp_path, monkeypatch, _direct_row("absent"), {"X-LHPC-Peer": peer})
        assert not any(h.startswith("http://127.0.0.1:18083") for h in _hrefs(body))    # rule-10: absence over a namespace; no value is compared by its prefix
        assert "listener absent" in body
        assert any("/stacks?open=meshcom" in h for h in _hrefs(body))


def test_port_pin_absent_labelled_listener_absent_for_both_viewers(web, tmp_path, monkeypatch):
    # A no-auth port whose listener is DOWN reads 'listener absent' — never 'local only' and never a
    # working address — for a local AND a remote viewer.
    for peer in ("loopback", "remote"):
        body = _dash_body_h(web, tmp_path, monkeypatch, _port_row("absent"), {"X-LHPC-Peer": peer})
        assert "listener absent" in body
        assert "local only" not in body
        assert not any(":4403" in h for h in _hrefs(body))   # no service anchor to the dead port


def test_meshcore_config_generation_writes_wifi_allow(tmp_path):
    # The generated meshcore config must carry the operator's allow-list under the dotted
    # device.companion `wifi.allow` key (blank leaves the base default untouched).
    from lhpc.core.config import update_toml
    from lhpc.core.model import FileParam
    base = ('[device.companion]\ninterface = "wifi"\nwifi.allow = "127.0.0.1"\nwifi.port = 5000\n')
    p = FileParam(name="meshcore_allow", key="wifi.allow", section="device.companion",
                  default="127.0.0.1")
    out = update_toml(base, [p], {"meshcore_allow": "192.168.0.0/24"}, lambda s: s)
    assert 'wifi.allow = "192.168.0.0/24"' in out
    assert 'wifi.port = 5000' in out                     # other keys preserved
    unchanged = update_toml(base, [p], {"meshcore_allow": ""}, lambda s: s)
    assert 'wifi.allow = "127.0.0.1"' in unchanged        # blank -> keep the base default


# --- the LIVE port, and what may (and may not) colour it -----------------------------------
#
# `_dashboard_port_row` claims "the live listener is primary", but it read the STATIC manifest
# port and the SAVED allow-list. KISS proves the gap: `kiss_port`/`kiss_host`/`kiss_bind` are all
# start-time parameters and Start-without-saving is supported, so both inputs are desired config.

from lhpc.core.probes.backends import Listener


def _kiss_svc(tmp_path, argv, listeners, fw=None, monkeypatch=None):
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    fake = FakeSystem(cmdlines_data=({42: argv} if argv is not None else {}),
                      listeners=[Listener(**l) for l in listeners])
    svc = ControllerService(system=fake.system, paths=Paths(runtime_root=tmp_path))
    if fw is not None:
        monkeypatch.setattr(type(svc), "firewall_status", lambda self: fw)
    return svc


def _kiss_row(svc, rid=None):
    """kiss's first raw row, or its row of radio `rid` ("": the radio-less row of a process no instance resolves)."""
    return next((r for r in svc.dashboard_webservers()
                 if r["kind"] == "port" and r["sid"] == "kiss" and rid in (None, r["rid"])), None)


def _argv(port="8001", host="127.0.0.1", *, equals=False):
    if equals:
        return ["./loraham-kiss-tnc", f"--kiss-port={port}", f"--kiss-host={host}"]
    return ["./loraham-kiss-tnc", "--kiss-port", port, "--kiss-host", host]


def _fw(*, mode="secure-default", eps=(), ing=(), extra=(), **kw):
    st = {"installed": True, "config_ok": True, "live_ok": True, "transitional": False,
          "candidate": {"mode": mode, "endpoints": list(eps), "proxy_ingress": list(ing),
                        "extra_allow": list(extra)}}
    st.update(kw)
    return st


def _ep(port, **kw):
    return {"proto": "tcp", "family": "dual", "addr": "*", "port": port, **kw}


@pytest.mark.parametrize("equals", [False, True])
def test_the_row_follows_the_live_port_not_the_saved_one(tmp_path, equals):
    # Start-without-saving on a different port and interface: the saved config still says
    # 127.0.0.1:8001, the process is on 0.0.0.0:9001. Reading the static port found nothing there,
    # so the row rendered the SAVED loopback policy — green "local" for a wide-open listener.
    svc = _kiss_svc(tmp_path, _argv("9001", "0.0.0.0", equals=equals),
                    [{"family": "ipv4", "ip": "0.0.0.0", "port": 9001, "inode": 1}])
    row = _kiss_row(svc)
    assert row["port"] == "9001" and row["live_scope"] == "exposed"
    assert row["exposure"] == {"level": "bad", "label": "public · firewall not verified"}


def test_a_saved_allow_list_never_improves_a_running_listener(tmp_path):
    # `kiss_bind` is applied at START. Saving a LAN allow-list changes nothing about the process
    # that is already running, so it must not repaint a red row yellow.
    svc = _kiss_svc(tmp_path, _argv("8001", "0.0.0.0"),
                    [{"family": "ipv4", "ip": "0.0.0.0", "port": 8001, "inode": 1}])
    assert _kiss_row(svc)["exposure"] == {"level": "bad", "label": "public · firewall not verified"}
    assert svc.save_stack_config("kiss", {"kiss_bind": "192.168.0.0/24"}).ok
    assert _kiss_row(svc)["exposure"] == {"level": "bad", "label": "public · firewall not verified"}


@pytest.mark.parametrize("name,fw,expect", [
    ("verified restriction", _fw(eps=[_ep(8001, selected=True, allow_cidrs=["10.42.0.0/24"])]),
     {"level": "warn", "label": "LAN"}),
    ("verified deny", _fw(eps=[_ep(8001, selected=False, deny_default=True, allow_cidrs=[])]),
     {"level": "ok", "label": "blocked by firewall"}),
    ("an unrestricted allow", _fw(eps=[_ep(8001, selected=True, allow_cidrs=[])]),
     {"level": "bad", "label": "public"}),
    ("no covering rule", _fw(eps=[]), {"level": "bad", "label": "public"}),
    ("a transitional ruleset", _fw(eps=[_ep(8001, selected=False, deny_default=True,
                                            allow_cidrs=[])], transitional=True),
     {"level": "ok", "label": "blocked by firewall"}),
    ("a transitional restriction", _fw(eps=[_ep(8001, selected=True, allow_cidrs=["10.42.0.0/24"])],
                                       transitional=True),
     {"level": "bad", "label": "public"}),
    ("firewall absent", _fw(eps=[_ep(8001, selected=False, deny_default=True, allow_cidrs=[])], installed=False),
     {"level": "bad", "label": "public · firewall not verified"}),
    ("changes pending", _fw(eps=[_ep(8001, selected=False, deny_default=True, allow_cidrs=[])], config_ok=False),
     {"level": "bad", "label": "public · firewall not verified"}),
    ("live not verified", _fw(eps=[_ep(8001, selected=False, deny_default=True, allow_cidrs=[])], live_ok=False),
     {"level": "bad", "label": "public · firewall not verified"}),
])
def test_only_a_verified_firewall_may_colour_a_live_wildcard_listener(tmp_path, monkeypatch,
                                                                      name, fw, expect):
    svc = _kiss_svc(tmp_path, _argv("8001", "0.0.0.0"),
                    [{"family": "ipv4", "ip": "0.0.0.0", "port": 8001, "inode": 1}], fw, monkeypatch)
    assert _kiss_row(svc)["exposure"] == expect, name


def test_a_live_loopback_listener_is_local(tmp_path):
    svc = _kiss_svc(tmp_path, _argv("8001", "127.0.0.1"),
                    [{"family": "ipv4", "ip": "127.0.0.1", "port": 8001, "inode": 1}])
    row = _kiss_row(svc)
    assert row["live_scope"] == "loopback"
    assert row["exposure"] == {"level": "ok", "label": "local"}


@pytest.mark.parametrize("name,argv", [
    ("the port flag is absent", ["./loraham-kiss-tnc", "--config", "kiss.conf"]),
    ("a non-numeric port value", ["./loraham-kiss-tnc", "--kiss-port", "$PORT"]),
])
def test_an_unresolvable_live_port_is_unverified_never_green(tmp_path, name, argv):
    # The component IS running, so this is not "absent"; the port is in doubt, so it is not safe.
    # Falling back to the static port would have attached a firewall verdict to a socket that may
    # not be the one this process opened. (No hardware list: the process has no radio; the socket on r1's :8001
    # also gets r1's row, G2-UIU3-R3; the process's own row stays unverified, and the status is not green.)
    svc = _kiss_svc(tmp_path, argv, [{"family": "ipv4", "ip": "127.0.0.1", "port": 8001,
                                      "inode": 1}])
    row = _kiss_row(svc, rid="")
    assert row is not None and row["live_scope"] == "unverified", name
    assert row["exposure"] == {"level": "warn", "label": "unverified"}, name
    assert svc.security_pill(svc.dashboard_webservers())["level"] != "ok", name


def test_disagreeing_live_pids_are_unverified(tmp_path):
    # Two live PIDs of the same component naming different ports: there is no single answer, and
    # picking one would be a guess dressed as evidence.
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    fake = FakeSystem(cmdlines_data={42: _argv("8001"), 43: _argv("9001")},
                      listeners=[Listener(family="ipv4", ip="127.0.0.1", port=8001, inode=1)])
    svc = ControllerService(system=fake.system, paths=Paths(runtime_root=tmp_path))
    row = _kiss_row(svc, rid="")                                    # the processes' own row (no hardware list)
    assert row["live_scope"] == "unverified" and row["exposure"]["level"] == "warn"
    assert svc.security_pill(svc.dashboard_webservers())["level"] != "ok"


def test_an_absent_listener_does_not_make_the_dashboard_claim_exposure(tmp_path):
    # The service is running but its TCP listener is DOWN, while the SAVED allow-list is
    # LAN-shaped. The row rightly shows that saved policy, but nothing is reachable — so the box
    # must not read "Exposure present".
    # Another listener is there: an empty list means the listeners were not read.
    svc = _kiss_svc(tmp_path, _argv("8001", "0.0.0.0"), [{"family": "ipv4", "ip": "127.0.0.1", "port": 8770, "inode": 9}])
    assert svc.save_stack_config("kiss", {"kiss_bind": "192.168.0.0/24"}).ok
    rows = svc.dashboard_webservers()
    row = _kiss_row(svc)
    assert row["live_scope"] == "absent" and row["exposure"]["level"] == "warn"
    pill = svc.security_pill(rows)
    assert pill["level"] == "ok" and "Exposure" not in pill["title"]


@pytest.mark.parametrize("ip,fw,expect", [
    ("127.0.0.1", None, {"level": "ok", "label": "local"}),
    ("0.0.0.0", None, {"level": "bad", "label": "public · firewall not verified"}),
    ("192.168.1.5", None, {"level": "bad", "label": "public · firewall not verified"}),
    ("0.0.0.0", _fw(), {"level": "bad", "label": "public"}),
])
def test_reticulums_client_port_is_red_while_open_to_the_network(tmp_path, monkeypatch, ip, fw, expect):
    svc = _kiss_svc(tmp_path, None, [{"family": "ipv4", "ip": ip, "port": 4242, "inode": 1}], fw, monkeypatch)
    row = next(r for r in svc.dashboard_webservers()
               if r["kind"] == "port" and r["sid"] == "reticulum" and r["port"] == "4242")
    assert row["exposure"] == expect


# --- whose socket it is: another program on a stack's port is never LHPC's own exposure ------------

_REAL_SOCKET_OWNERS, _REAL_OWNER_PID = RealProcFs.socket_owners, RealProcFs.owner_pid     # at import: the suite stubs both
_OTHER = ["/usr/bin/other-service", "--port", "8792"]        # matches no LHPC component
_MESHTASTICD = ["/usr/sbin/meshtasticd", "-c", "r4.yaml"]


def _held(tmp_path, *listeners, cmdlines=None, owners=None, **fake):
    """A service on a box where `listeners` ((port, ip, pid or None[, uid])) listen; a pid is that socket's owner."""
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    socks, held = [], {}
    for inode, (port, ip, pid, *uid) in enumerate(listeners, 1):
        socks.append(Listener("ipv4", ip, port, inode, *(uid or [os.getuid()])))
        held.update({inode: pid} if pid else {})
    return ControllerService(system=FakeSystem(listeners=socks, owners=held, cmdlines_data=cmdlines or {}, **fake).system,
                             paths=Paths(runtime_root=tmp_path))


def _seen(svc, sid="meshtastic"):
    """{(radio, port): (level, label)} of `sid`'s raw rows that something listens on, and the box summary."""
    rows = svc.dashboard_webservers()
    return ({(r["rid"], r["port"]): (r["exposure"]["level"], r["exposure"]["label"]) for r in rows
             if r["kind"] == "port" and r["sid"] == sid and r["live_scope"] != "absent"}, svc.security_pill(rows))


def _whose(svc) -> str:
    """Whose socket the row of port 8792 says it is."""
    [row] = [r for r in svc.dashboard_webservers() if r["kind"] == "port" and r["port"] == "8792"]
    return "other" if row["foreign"] else "unknown" if row["owner_unknown"] else "ours"


def test_another_programs_open_port_is_yellow_and_does_not_turn_the_box_red(tmp_path):
    # 8792 is the port Meshtastic would use on a 34th radio; the box has no such radio
    rows, pill = _seen(_held(tmp_path, (8792, "0.0.0.0", 777), cmdlines={777: _OTHER}))
    assert rows == {("r34", "8792"): ("warn", "held by another process, bound publicly")}
    assert pill["level"] == "warn" and "another process" in pill["title"]


def test_another_users_service_on_the_port_is_another_process(tmp_path):
    # its process cannot be looked up from here; the socket's user tells
    rows, pill = _seen(_held(tmp_path, (8792, "0.0.0.0", None, os.getuid() + 1)))
    assert rows == {("r34", "8792"): ("warn", "held by another process, bound publicly")} and pill["level"] == "warn"


@pytest.mark.parametrize("name,listener,cmdlines,fake", [
    ("another LHPC component", (8792, "0.0.0.0", 777), {777: ["./loraham-kiss-tnc", "--kiss-port", "8792"]}, {}),
    ("the owner is not found", (8792, "0.0.0.0", None), {}, {}),
    ("the lookup did not end", (8792, "0.0.0.0", 777), {777: _OTHER}, {"owner_incomplete": {99}}),
    ("its command line cannot be read", (8792, "0.0.0.0", 777), {}, {}),
])
def test_an_open_port_stays_red_unless_it_is_shown_to_be_another_programs(tmp_path, name, listener, cmdlines, fake):
    svc = _held(tmp_path, listener, cmdlines=cmdlines, **fake)
    rows, pill = _seen(svc)
    assert rows == {("r34", "8792"): ("bad", "public · firewall not verified")} and pill["level"] == "bad", name
    row = next(r for r in svc.dashboard_webservers() if r["kind"] == "port" and r["port"] == "8792")
    assert row["owner_unknown"] is (name != "another LHPC component")


@pytest.mark.parametrize("broken", ["state/owned/x.json", "state/owned"], ids=["a-record", "their-folder"])
def test_launch_records_that_cannot_be_read_leave_the_owner_unknown(tmp_path, broken):
    svc = _held(tmp_path, (8792, "0.0.0.0", 777), cmdlines={777: _OTHER})
    (tmp_path / broken).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / broken).write_text("{")
    assert _seen(svc)[1]["level"] == "bad" and _whose(svc) == "unknown"


def test_a_process_lhpc_launched_is_its_own_whatever_its_command_line(tmp_path, monkeypatch):
    with subprocess.Popen([sys.executable, "-c", "import signal; signal.pause()"], start_new_session=True) as p:
        try:
            foreign = p.pid + 1

            def box(pid=p.pid):                              # a fresh service: the records are read once per request
                return _held(tmp_path, (8792, "0.0.0.0", pid), cmdlines={p.pid: _OTHER, foreign: _OTHER})
            svc = box()
            stack = svc.stack("meshtastic")
            assert _whose(svc) == "other"
            assert svc._lifecycle().record_launch(stack, stack.component(stack.main), p.pid, band="433", extra={"rid": "r4"})
            assert _whose(box()) == "ours" and _seen(box())[1]["level"] == "bad"

            real = procident.proc_identity
            for seen, whose in (({"sid": foreign}, "other"),  # the launch runs, the port is another process's
                                ({"sid": p.pid}, "ours"),    # a child of the launch
                                (None, "unknown")):          # not identified: it may be the launch's child
                with monkeypatch.context() as m:
                    m.setattr(procident, "proc_identity", lambda pid, seen=seen: seen if pid == foreign else real(pid))
                    assert _whose(box(foreign)) == whose
            later = box()                                    # the launch verifies, then its identity cannot be read again
            later._request_memo(("launched-sids",), lambda: {p.pid})
            monkeypatch.setattr(procident, "proc_identity", lambda pid: None)
            assert _whose(later) == "ours"
        finally:
            p.kill()


def test_a_launch_that_ended_holds_no_port(tmp_path):
    """Its pid is another process's now: the recorded start time is not that process's."""
    svc = _held(tmp_path, (8792, "0.0.0.0", 777), cmdlines={777: _OTHER})
    with subprocess.Popen([sys.executable, "-c", "import signal; signal.pause()"], start_new_session=True) as p:
        try:
            stack = svc.stack("meshtastic")
            assert svc._lifecycle().record_launch(stack, stack.component(stack.main), p.pid, band="433", extra={"rid": "r4"})
            [record] = (tmp_path / "state" / "owned").glob("*.json")
            old = json.loads(record.read_text())
            record.write_text(json.dumps({**old, "starttime": old["starttime"] - 1}))
            assert _whose(svc) == "other"
            assert _whose(_held(tmp_path, (8792, "0.0.0.0", p.pid), cmdlines={p.pid: _OTHER})) == "other"
        finally:
            p.kill()


def test_one_socket_of_lhpcs_own_keeps_the_port_red(tmp_path):
    svc = _held(tmp_path, (8792, "127.0.0.1", 777), (8792, "0.0.0.0", 42), cmdlines={777: _OTHER, 42: _MESHTASTICD})
    assert _seen(svc)[0] == {("r34", "8792"): ("bad", "public · firewall not verified")}


def test_the_running_stacks_own_open_port_stays_red_beside_another_programs(tmp_path):
    import radios_fixture
    from lhpc.core import radios
    radios_fixture.write(tmp_path, (radios.Radio("r4", "a", "uputronics", "433", ce="ce1"),))
    rows, pill = _seen(_held(tmp_path, (4802, "0.0.0.0", 42), (8792, "0.0.0.0", 777),
                             cmdlines={42: _MESHTASTICD, 777: _OTHER}))
    assert rows[("r4", "4802")] == ("bad", "public · firewall not verified")
    assert rows[("r34", "8792")] == ("warn", "held by another process, bound publicly") and pill["level"] == "bad"


def test_another_programs_loopback_port_names_the_stacks_own_wider_bind(tmp_path):
    svc = _held(tmp_path, (8001, "127.0.0.1", 777), cmdlines={777: _OTHER})
    rows, without = _seen(svc, "kiss")
    assert list(rows.values()) == [("ok", "held by another process")] and without["level"] == "ok"
    assert svc.save_stack_config("kiss", {"kiss_host": "0.0.0.0"}).ok
    rows, pill = _seen(_held(tmp_path, (8001, "127.0.0.1", 777), cmdlines={777: _OTHER}), "kiss")
    assert list(rows.values()) == [("warn", "held by another process; its own bind is LAN")]
    assert pill == without                                   # nothing more is reachable than before


@pytest.mark.parametrize("fw,expect,level", [
    (_fw(eps=[_ep(8792, selected=False, deny_default=True, allow_cidrs=[])]), ("ok", "held by another process"), "ok"),
    (_fw(eps=[_ep(8792, selected=True, allow_cidrs=["10.42.0.0/24"])]), ("warn", "held by another process"), "warn"),
])
def test_a_verified_firewall_colours_another_programs_port_as_before(tmp_path, monkeypatch, fw, expect, level):
    svc = _held(tmp_path, (8792, "0.0.0.0", 777), cmdlines={777: _OTHER})
    monkeypatch.setattr(type(svc), "firewall_status", lambda self: fw)
    rows, pill = _seen(svc)
    assert rows == {("r34", "8792"): expect} and pill["level"] == level
    assert "no-auth" not in pill["title"]                     # nothing is known of the other program's own login


def test_home_says_whose_port_it_is(web, tmp_path):
    svc = _held(tmp_path, (8792, "0.0.0.0", 777), cmdlines={777: _OTHER})
    body = web(service_factory=lambda: svc).get("/").get_data(as_text=True)
    pill = _port_pill(body)
    assert "still listens" not in body                        # the stack's page does not: another program does
    assert pill.classes == {"pill", "pill-warn", "wsaddr"} and "held by another process, bound publicly" in pill.text
    assert "Meshtastic" in pill.attrs["title"] and "r34" in pill.attrs["title"]
    svc = _held(tmp_path, (8792, "0.0.0.0", None))
    pill = _port_pill(web(service_factory=lambda: svc).get("/").get_data(as_text=True))
    assert "pill-bad" in pill.classes and "LHPC cannot tell which program holds this port." in pill.attrs["title"]


def test_home_looks_up_the_sockets_owners_once_for_all_ports(web, tmp_path, monkeypatch):
    from htmlq import parse
    walks, real = [], FakeSystem.socket_owners
    monkeypatch.setattr(FakeSystem, "socket_owners", lambda self, budget_s: walks.append(1) or real(self, budget_s))
    svc = _held(tmp_path, (8792, "0.0.0.0", 777), (8001, "0.0.0.0", 777), cmdlines={777: _OTHER})
    ports = parse(web(service_factory=lambda: svc).get("/").get_data(as_text=True)).find("span", class_="wsaddr")
    shown = [p.text.strip().split(" · ") for p in ports]
    assert sorted(s[0] for s in shown) == [":8001", ":8792"]              # no address of a service a client could use
    assert all("another process" in s[1] for s in shown) and len(walks) == 1


def test_one_process_open_sockets_are_read_or_told_as_not_read(monkeypatch):
    import errno
    import socket
    with socket.socket() as s:
        assert os.fstat(s.fileno()).st_ino in RealProcFs().open_sockets(os.getpid())
        assert RealProcFs().open_sockets(4194999) is None                       # no such process: above pid_max
        gone, denied = OSError(errno.ENOENT, "closed since"), OSError(errno.EACCES, "another user namespace")

        def readlink(path):
            if path.endswith("/3"):
                raise fault
            return "socket:[7]"
        monkeypatch.setattr(os, "listdir", lambda path: ["3", "4"])
        monkeypatch.setattr(os, "readlink", readlink)
        fault = gone
        assert RealProcFs().open_sockets(777) == {7}
        fault = denied                                                          # as the console's unit reads nginx
        assert RealProcFs().open_sockets(777) is None


def test_the_socket_table_names_each_sockets_user_and_one_walk_its_processes(monkeypatch):
    import socket
    from lhpc.core.probes import backends
    from lhpc.core.probes.backends import parse_proc_net_tcp
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        with open("/proc/net/tcp") as fh:
            mine = [x for x in parse_proc_net_tcp(fh.read(), "ipv4") if x.port == s.getsockname()[1]]
        assert [x.uid for x in mine] == [os.getuid()]
        assert os.getpid() in _REAL_SOCKET_OWNERS(None, 30)[mine[0].inode]
        assert _REAL_OWNER_PID(None, mine[0].inode, 30) == (os.getpid(), False)
    assert _REAL_SOCKET_OWNERS(None, -1) == {} and _REAL_OWNER_PID(None, 1, -1) == (None, True)

    def clock(*times):
        it = iter(times)
        monkeypatch.setattr(backends.time, "monotonic", lambda: next(it, times[-1]))

    monkeypatch.setattr(os, "listdir", lambda path: ["777", "778"] if path == "/proc" else ["3", "4"])
    links = {"3": "socket:[1]", "4": "socket:[2]"}
    monkeypatch.setattr(os, "readlink", lambda path: links[path.rsplit("/", 1)[1]])
    clock(0)
    assert _REAL_SOCKET_OWNERS(None, 1) == {1: {777, 778}, 2: {777, 778}}
    for late in range(1, 7):                                 # out of time before the process, at a descriptor
        clock(*[0] * late, 2)
        assert _REAL_SOCKET_OWNERS(None, 1) == {}, late

    def cut(budget_s):
        yield 1, 777
        raise TimeoutError
    monkeypatch.setattr(backends, "_open_sockets", cut)      # a walk that ran out of time gives no part of the answer
    assert _REAL_SOCKET_OWNERS(None, 1) == {}
