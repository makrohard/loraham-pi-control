"""Web console: apply/config/nginx/evidence/gui/service/serve/blockers/corrections/hardening/cli."""


from __future__ import annotations
import base64
import dataclasses
import fcntl
import ipaddress
import json
import os
import pytest
import re
import sys
import threading
from lhpc.core import webserver, pki, proxy_rerender, reslock, runtime_fs, validators, config, service_selfupdate, webserver_restart
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import CommandResult, FakeSystem, Listener, CommandResult as CR
from lhpc.core.service_base import ActionResult
from lhpc.core.services import ControllerService
from lhpc.adapters.web.app import run_server
from pathlib import Path
from lhpc.adapters.cli.main import main
from lhpc.core.config import ConfigError, WebserverConfig, load_config, save_webserver_config
from lhpc.adapters.web import app as webapp
from lhpc.adapters.web.oneshot import OneShot
import nginx_fixture
from htmlq import parse


def _svc(tmp_path, fake=None):
    return ControllerService(system=(fake or FakeSystem()).system,
                             paths=Paths(runtime_root=tmp_path))


def _conf(paths):
    return str(paths.under(*webserver.NGINX_CONF))            # live (reload target)


def _staged(paths):
    return str(paths.under(*webserver.NGINX_CONF_STAGED))     # nginx -t validates the staged file


def test_apply_repair_required_when_no_master(tmp_path):
    svc0 = _svc(tmp_path)
    assert svc0.webserver_init(dns_sans=["pi.local"]).ok
    fake = FakeSystem(commands={
        ("nginx", "-v"): CommandResult(0, "", "nginx/1.24"),
        ("nginx", "-t", "-c", _staged(svc0._paths)): CommandResult(0, "", "successful"),
    })
    svc = ControllerService(system=fake.system, paths=svc0._paths)
    r = svc.webserver_apply()
    assert not r.ok and "not active" in r.summary and "repair it" in r.summary, r.summary   # no pidfile -> never starts
    # web path must not have attempted `systemctl` or an nginx start
    assert not any("systemctl" in " ".join(c) for c in fake.calls)
    assert not any(c[:2] == ["nginx", "-s"] and "reload" not in c for c in fake.calls)


def test_apply_reloads_running_master(tmp_path):
    svc0 = _svc(tmp_path)
    assert svc0.webserver_init(dns_sans=["pi.local"]).ok
    paths = svc0._paths
    # Simulate a live LHPC-owned master: pidfile -> this (alive) test process.
    from lhpc.core import runtime_fs
    runtime_fs.mkdir(paths, "state", "run")
    runtime_fs.write_marker(paths, paths.under(*webserver.NGINX_PID), str(os.getpid()))
    conf = _conf(paths)
    fake = FakeSystem(commands={
        ("nginx", "-v"): CommandResult(0, "", "nginx/1.24"),
        ("nginx", "-t", "-c", _staged(paths)): CommandResult(0, "", "successful"),
        ("nginx", "-s", "reload", "-c", conf): CommandResult(0, "", ""),
    }, listeners=[Listener("ipv4", "127.0.0.1", 8443, 1)])  # live loopback console (exact scope)
    svc = ControllerService(system=fake.system, paths=paths)
    r = svc.webserver_apply()
    assert r.ok and "reloaded" in r.summary
    assert ["nginx", "-s", "reload", "-c", conf] in fake.calls


_OTHER_PID = 4194999                # above pid_max: a program that is not nginx's master


_MAPPED = "0000000000000000ffff0000"        # ::ffff:a.b.c.d in /proc/net/tcp6, the IPv4 address after it


@pytest.mark.parametrize("bind, held, taken", [
    ("127.0.0.1", ("ipv4", "127.0.0.1"), "is"),
    ("127.0.0.1", ("ipv4", "0.0.0.0"), "is"),                   # a wildcard on either side takes the port
    ("0.0.0.0", ("ipv4", "127.0.0.1"), "is"),
    ("127.0.0.1", ("ipv4", "127.0.0.2"), ""),                   # another address: nginx binds beside it
    ("127.0.0.1", ("ipv6", "::"), "may be"),                    # IPv6 only, or IPv4 too
    ("0.0.0.0", ("ipv6", "::"), "may be"),
    ("127.0.0.1", ("ipv6", "0" * 24 + "01000000"), ""),         # ::1
    ("127.0.0.1", ("ipv6", _MAPPED + "0100007f"), "is"),        # an IPv4 address through an IPv6 socket
    ("0.0.0.0", ("ipv6", _MAPPED + "0100007f"), "is"),
    ("127.0.0.1", ("ipv6", _MAPPED + "00000000"), "is"),
    ("127.0.0.1", ("ipv6", _MAPPED + "0200007f"), ""),
])
def test_port_taken_goes_by_address_and_a_wildcard_on_either_side(bind, held, taken):
    theirs = [Listener(*held, 8444, 2)]
    assert webserver.port_taken(bind, 8444, theirs, {1}) == taken
    assert webserver.port_taken(bind, 8445, theirs, {1}) == ""                  # another port
    assert webserver.port_taken(bind, 8444, theirs, {1, 2}) == ""               # nginx's own socket


@pytest.mark.parametrize("console", [False, True], ids=["shell", "console"])
@pytest.mark.parametrize("holder, uid, known_as, taken", [
    (_OTHER_PID, None, "", True),                       # a program of this user on a port nginx was never told
    ("nginx", None, "config", False),                   # nginx's own socket
    ("nginx", None, "record", False),                   # its own from the last Apply; the config file has moved on
    (_OTHER_PID, 1, "config", True),                    # nginx's port, held by another user's program
])
def test_a_port_is_another_programs_unless_nginx_holds_it(tmp_path, console, holder, uid, known_as, taken):
    # From the console's unit nginx's sockets cannot be read; there it holds what its config or the record names.
    paths = _svc(tmp_path)._paths
    _live_master(paths)
    if known_as == "config":
        _live(tmp_path).parent.mkdir(parents=True, exist_ok=True)
        _live(tmp_path).write_text("    server {\n        listen 0.0.0.0:8444 ssl;\n")
    if known_as == "record":
        webserver.write_evidence(paths, {"applied_snapshot": {"console": {"port": 8443}, "proxies": [{"port": 8444}]}})
    held = Listener("ipv4", "127.0.0.1", 8444, 2, uid=None if uid is None else os.getuid() + uid)
    fake = FakeSystem(listeners=[held], owners={2: os.getpid() if holder == "nginx" else holder},
                      owner_incomplete={2} if console else set())
    hit = webserver.port_in_use(fake.system, paths, WebserverConfig(port=8444), (), dict)
    assert (hit is not None) is taken


def test_without_a_running_nginx_a_program_on_its_port_is_another_one(tmp_path):
    # The console cannot read sockets, and nginx's config still names the port: nginx does not run, so it holds nothing.
    paths = _svc(tmp_path)._paths
    _live(tmp_path).parent.mkdir(parents=True, exist_ok=True)
    _live(tmp_path).write_text("    server {\n        listen 0.0.0.0:8444 ssl;\n")
    fake = FakeSystem(listeners=[Listener("ipv4", "127.0.0.1", 8444, 2)], owners={2: _OTHER_PID}, owner_incomplete={2})
    assert webserver.port_in_use(fake.system, paths, WebserverConfig(port=8444), (), dict) is not None


def _apply_with_a_stack_page_on_8444(tmp_path, holder_of_8444, fake_cls=FakeSystem, held=("ipv4", "127.0.0.1")):
    """Apply with a saved stack page on 0.0.0.0:8444 while a process `holder_of_8444` listens on 8444 (`held`) and
    nginx (its master: this process) holds the console's port. Returns (result, fake, paths)."""
    svc0 = _svc(tmp_path)
    assert svc0.webserver_init(dns_sans=["pi.local"]).ok
    paths = svc0._paths
    _live_master(paths)
    _seed_meshcom_public(paths)
    fake = fake_cls(commands=_apply_cmds(paths),
                    listeners=[Listener("ipv4", "127.0.0.1", 8443, 1), Listener(*held, 8444, 2)],
                    owners={1: os.getpid(), 2: holder_of_8444})
    return ControllerService(system=fake.system, paths=paths).webserver_apply(), fake, paths


def test_apply_refuses_a_port_another_program_listens_on_before_it_changes_anything(tmp_path):
    # nginx cannot bind a port that another program holds, and a reload then keeps its whole old config while it
    # reports success. So Apply refuses first and names the port: nothing is promoted, reloaded or restarted.
    r, fake, paths = _apply_with_a_stack_page_on_8444(tmp_path, _OTHER_PID)
    assert not r.ok and r.next_commands == [r.data["command"]]
    assert [r.data[k] for k in ("reason", "port", "held", "page", "free")] == ["port-in-use", 8444, "is", "meshcom@r1", 8445]
    assert "8444" in r.summary and any("8445" in d for d in r.details)                   # what the CLI prints
    assert not Path(_conf(paths)).exists()
    assert not [c for c in fake.calls if c[:2] in (["nginx", "-s"], ["nginx", "-t"]) or c[0] == "systemctl"]


@pytest.mark.parametrize("address, says", [("::", "may be"), (_MAPPED + "0100007f", "is")])
def test_apply_refuses_a_port_that_an_ipv6_socket_holds(tmp_path, address, says):
    # A `::` listener can take IPv4 too or not, which /proc does not tell: the refusal claims no more.
    r, _fake, _paths = _apply_with_a_stack_page_on_8444(tmp_path, _OTHER_PID, held=("ipv6", address))
    assert not r.ok and (r.data["port"], r.data["held"]) == (8444, says) and says in r.summary


def test_apply_moves_a_port_that_nginx_itself_holds_on_the_other_side(tmp_path):
    # The same listener, but nginx's own (a page that goes from this box only to the network): no clash, Apply restarts.
    r, fake, paths = _apply_with_a_stack_page_on_8444(tmp_path, os.getpid(), _StackRestartFlipsFake)
    assert r.ok, r.summary
    assert ["systemctl", "--user", "restart", "lhpc-nginx.service"] in fake.calls


class _RestartFlipsFake(FakeSystem):
    """Effective console listener stays loopback until the nginx UNIT is restarted, then flips to
    0.0.0.0 — models the reload-cannot-rebind-a-held-socket reality behind F3."""
    def tcp_listeners(self):
        restarted = ["systemctl", "--user", "restart", "lhpc-nginx.service"] in self.calls
        ip = "0.0.0.0" if restarted else "127.0.0.1"
        return [Listener(family="ipv4", ip=ip, port=8443, inode=1)]


def _seed_exposed(svc):
    from lhpc.core import config as cfgmod
    cfgmod.save_webserver_config(svc._paths, bind="0.0.0.0", remote_exposed=True,
                                 allowed_cidrs=["192.168.0.0/24"], access_mode="auth-everywhere")


def _live_master(paths):
    from lhpc.core import runtime_fs
    runtime_fs.mkdir(paths, "state", "run")
    runtime_fs.write_marker(paths, paths.under(*webserver.NGINX_PID), str(os.getpid()))


def _apply_cmds(paths):
    return {
        ("nginx", "-v"): CommandResult(0, "", "nginx/1.24"),
        ("nginx", "-t", "-c", _staged(paths)): CommandResult(0, "", "successful"),
        ("nginx", "-s", "reload", "-c", _conf(paths)): CommandResult(0, "", ""),
        ("systemctl", "--user", "restart", "lhpc-nginx.service"): CommandResult(0, "", ""),
    }


def _reloaded(fake, paths):
    return ["nginx", "-s", "reload", "-c", _conf(paths)] in fake.calls


def _seed_applied(paths, console_bind="127.0.0.1", proxies=()):
    """The last Apply's snapshot: OUR listeners as nginx serves them now (C07's proof of ownership)."""
    webserver.write_evidence(paths, {"applied_snapshot": {
        "console": {"bind": console_bind, "port": 8443, "scheme": "https"},
        "proxies": [{"stack_id": sid, "bind": bind, "port": port} for sid, bind, port in proxies]}})


class _NoProcFake(FakeSystem):
    def tcp_listeners(self):
        raise OSError("/proc/net/tcp unreadable")


@pytest.mark.parametrize("case", ["no master", "no listener yet", "unreadable /proc", "no snapshot"])
def test_apply_keeps_the_reload_when_no_held_listener_is_proven(tmp_path, case):
    # C07: only a listener the master HOLDS on the wrong side skips the reload; every doubt keeps
    # today's reload (and today's result for it).
    svc0 = _svc(tmp_path)
    assert svc0.webserver_init(dns_sans=["pi.local"]).ok
    paths = svc0._paths
    _seed_exposed(svc0)
    held = [Listener(family="ipv4", ip="127.0.0.1", port=8443, inode=1)]
    if case != "no snapshot":
        _seed_applied(paths)                    # the console WAS ours on loopback:8443
    if case == "no master":
        fake = nginx_fixture.NotStarted(commands=_apply_cmds(paths), listeners=held)
    else:
        _live_master(paths)
        fake = (FakeSystem(commands=_apply_cmds(paths)) if case == "no listener yet"
                else _NoProcFake(commands=_apply_cmds(paths)) if case == "unreadable /proc"
                else FakeSystem(commands=_apply_cmds(paths), listeners=held))
    r = ControllerService(system=fake.system, paths=paths).webserver_apply()
    if case == "no master":
        assert not r.ok and "not active" in r.summary and "repair it" in r.summary, r.summary   # the reload's own answer
        assert not any(c[:1] == ["systemctl"] for c in fake.calls)
    else:
        assert _reloaded(fake, paths)


def test_apply_bind_change_restarts_when_reload_leaves_loopback(tmp_path):
    svc0 = _svc(tmp_path)
    assert svc0.webserver_init(dns_sans=["pi.local"]).ok
    paths = svc0._paths
    _seed_exposed(svc0)
    _live_master(paths)
    _seed_applied(paths)                        # nginx serves the console on loopback:8443
    fake = _RestartFlipsFake(commands=_apply_cmds(paths))
    r = ControllerService(system=fake.system, paths=paths).webserver_apply()
    # the master holds the console on loopback -> apply restarts the unit and re-verifies exposed
    assert r.ok and "restarted" in r.summary
    assert not _reloaded(fake, paths)          # a reload could not rebind it: never tried (C07)
    assert ["systemctl", "--user", "restart", "lhpc-nginx.service"] in fake.calls
    assert r.data["effective"]["remote_listener"] is True


def test_apply_bind_change_fails_closed_when_restart_does_not_rebind(tmp_path):
    svc0 = _svc(tmp_path)
    assert svc0.webserver_init(dns_sans=["pi.local"]).ok
    paths = svc0._paths
    _seed_exposed(svc0)
    _live_master(paths)
    # restart returns rc0 but the listener STAYS loopback (bind never widened) -> fail closed
    fake = FakeSystem(commands=_apply_cmds(paths),
                      listeners=[Listener(family="ipv4", ip="127.0.0.1", port=8443, inode=1)])
    r = ControllerService(system=fake.system, paths=paths).webserver_apply()
    assert not r.ok and "did not take effect" in r.summary
    assert ["systemctl", "--user", "restart", "lhpc-nginx.service"] in fake.calls
    assert r.data["effective"]["remote_listener"] is False       # never a false OK


class _StackRestartFlipsFake(FakeSystem):
    """Console loopback:8443 (desired loopback, matching). The meshcom PROXY listener :8444 stays on
    the OLD loopback bind until the nginx UNIT restarts, then flips to 0.0.0.0 — models the
    reload-cannot-rebind-a-held-socket reality for a local -> public proxy transition."""
    def tcp_listeners(self):
        restarted = ["systemctl", "--user", "restart", "lhpc-nginx.service"] in self.calls
        ip = "0.0.0.0" if restarted else "127.0.0.1"
        return [Listener(family="ipv4", ip="127.0.0.1", port=8443, inode=1),
                Listener(family="ipv4", ip=ip, port=8444, inode=2)]


def _seed_meshcom_public(paths):
    from lhpc.core import config as cfgmod
    cfgmod.save_stackweb_config(paths, "meshcom@r1", mode="public", port=8444)


def test_apply_stack_proxy_public_transition_restarts_automatically(tmp_path):
    # loopback -> public on the meshcom proxy: reload leaves :8444 on loopback; apply must detect
    # the mismatch on the PROXY listener (console matches fine), restart the unit AUTOMATICALLY (no
    # operator action), re-verify, and only then report success.
    svc0 = _svc(tmp_path)
    assert svc0.webserver_init(dns_sans=["pi.local"]).ok
    paths = svc0._paths                                          # console stays loopback-desired
    _seed_meshcom_public(paths)
    _live_master(paths)
    _seed_applied(paths, proxies=[("meshcom@r1", "127.0.0.1", 8444)])   # meshcom was local on :8444
    fake = _StackRestartFlipsFake(commands=_apply_cmds(paths))
    r = ControllerService(system=fake.system, paths=paths).webserver_apply()
    assert r.ok and "restarted" in r.summary, r.summary
    assert ["systemctl", "--user", "restart", "lhpc-nginx.service"] in fake.calls
    assert not _reloaded(fake, paths)          # the held proxy listener: restart only (C07)
    assert r.data["checks"]["stack_listener_matches"] == "ok"
    mesh = [p for p in r.data["stack_proxies"] if p["stack_id"] == "meshcom@r1"][0]
    assert mesh["listener_scope"] == "exposed" and mesh["listener_matches"] == "ok"


def test_apply_reloads_when_a_new_proxy_port_is_held_by_someone_else(tmp_path):
    # C07's guard: the master runs and :8444 is held on the wrong side, but the last Apply never
    # served meshcom there, so it is not OUR listener flipping: the reload is still attempted.
    svc0 = _svc(tmp_path)
    assert svc0.webserver_init(dns_sans=["pi.local"]).ok
    paths = svc0._paths
    _seed_meshcom_public(paths)
    _live_master(paths)
    _seed_applied(paths)                        # the console only; no proxy was ever applied
    fake = _StackRestartFlipsFake(commands=_apply_cmds(paths))
    assert ControllerService(system=fake.system, paths=paths).webserver_apply().ok
    assert _reloaded(fake, paths)


def test_apply_web_context_without_hatch_units_falls_back_typed(tmp_path, monkeypatch):
    # Web context (INVOCATION_ID) on a deployment WITHOUT the canonical nginx-restart hatch units
    # (old install / tampered): apply must NOT attempt a doomed bus restart NOR write a request
    # nobody consumes — it returns the typed boundary message with both remedies.
    svc0 = _svc(tmp_path)
    assert svc0.webserver_init(dns_sans=["pi.local"]).ok
    paths = svc0._paths
    _seed_meshcom_public(paths)
    _live_master(paths)
    monkeypatch.setenv("INVOCATION_ID", "abc123")             # we ARE the managed web unit
    fake = FakeSystem(commands=_apply_cmds(paths),
                      listeners=[Listener(family="ipv4", ip="127.0.0.1", port=8443, inode=1),
                                 Listener(family="ipv4", ip="127.0.0.1", port=8444, inode=2)])
    r = ControllerService(system=fake.system, paths=paths).webserver_apply()
    assert not r.ok and "console cannot" in r.summary and "restart watcher" in r.summary, r.summary
    assert "could not be verified" in r.summary and "lhpc self-update --repair-integration" in r.summary, r.summary
    assert "lhpc self-update --repair-integration" in (r.next_commands or [])
    assert "lhpc webserver apply" in (r.next_commands or [])
    assert not any(c[:1] == ["systemctl"] for c in fake.calls)   # the doomed restart is never tried
    from lhpc.core import updater_units as U
    assert not paths.under(*U.NGINX_RESTART_REQUEST_REL).exists()   # no orphan request written


def _seed_hatch_units(tmp_path, monkeypatch, paths):
    """A tmp HOME whose user-unit dir carries the CANONICAL nginx-restart units for THIS root —
    the precondition for the web branch to use the escape hatch."""
    from lhpc.core import updater_units as U
    home = tmp_path / "home"
    ud = home / ".config" / "systemd" / "user"
    ud.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    root = str(paths.runtime_root)
    _, checkout, venv = U.deployment_paths(root)
    for k in (U.RESTART_UNIT, U.RESTART_PATH_UNIT):
        (ud / k).write_text(U.render(k, root, checkout, venv))
    return paths.under(*U.NGINX_RESTART_REQUEST_REL)


def _watcher(monkeypatch, req_path, *, on_claim=None, after_polls=0):
    """The 'path unit': claims (deletes) the request marker and runs `on_claim` (e.g. flip the fake's
    listeners). By default the moment apply writes it, so the claim is in place before apply's first
    poll and no thread races apply's wait. With `after_polls=N` the claim comes late, as the real
    unit's does: from another thread, once apply has slept N polls and found the request still there
    (apply's clock counts its polls; an event per poll, no timing guess)."""
    real = runtime_fs.open_marker_excl

    def claim():
        req_path.unlink()
        if on_claim:
            on_claim()

    if after_polls:
        import time

        from lhpc.core import service_webserver as SW
        polls = threading.Semaphore(0)
        real_sleep = time.sleep

        def counting_sleep(s):                     # apply imports time inside the call, so it sleeps through this
            real_sleep(s)
            if s == SW._RESTART_WATCH_POLL_S:      # only the watch's polls count
                polls.release()

        monkeypatch.setattr(time, "sleep", counting_sleep)

        def late():
            if all(polls.acquire(timeout=5) for _ in range(after_polls)):   # bounded: no claim -> apply fails
                claim()

    def write_then_claim(paths, path, text, *a, **k):
        marker = real(paths, path, text, *a, **k)
        if path == req_path:
            if after_polls:
                threading.Thread(target=late, daemon=True).start()
            else:
                claim()
        return marker

    monkeypatch.setattr(runtime_fs, "open_marker_excl", write_then_claim)


class _FlippableFake(FakeSystem):
    """Listeners stay loopback until `.flipped` is set (by the fake watcher's on_claim) — models
    the declarative stop/start rebinding the proxy listener."""
    flipped = False
    def tcp_listeners(self):
        ip = "0.0.0.0" if self.flipped else "127.0.0.1"
        return [Listener(family="ipv4", ip="127.0.0.1", port=8443, inode=1),
                Listener(family="ipv4", ip=ip, port=8444, inode=2)]


@pytest.mark.parametrize("after_polls", [0, 2], ids=["claimed-at-once", "claimed-after-two-polls"])
def test_apply_web_context_completes_via_restart_watcher(tmp_path, monkeypatch, after_polls):
    # The full hatch happy path: web-context apply writes the request; the (simulated) path unit
    # claims it and the fresh nginx rebinds; apply re-verifies and reports the watcher success —
    # never touching systemctl. Claimed at once, or late from another thread after apply has looked
    # twice and found it still there (G2-TESTSB B3: the late claim had lost its case).
    from lhpc.core import service_webserver as SW
    svc0 = _svc(tmp_path)
    assert svc0.webserver_init(dns_sans=["pi.local"]).ok
    paths = svc0._paths
    _seed_meshcom_public(paths)
    _live_master(paths)
    req = _seed_hatch_units(tmp_path, monkeypatch, paths)
    _seed_applied(paths, proxies=[("meshcom@r1", "127.0.0.1", 8444)])   # meshcom was local on :8444
    monkeypatch.setenv("INVOCATION_ID", "abc123")
    monkeypatch.setattr(SW, "_RESTART_WATCH_WAIT_S", 5.0)
    monkeypatch.setattr(SW, "_RESTART_WATCH_POLL_S", 0.05)
    fake = _FlippableFake(commands=_apply_cmds(paths))
    _watcher(monkeypatch, req, on_claim=lambda: setattr(fake, "flipped", True), after_polls=after_polls)
    r = ControllerService(system=fake.system, paths=paths).webserver_apply()
    assert r.ok, r.summary
    assert "restart watcher" in r.summary
    assert not req.exists()                                       # consumed
    assert not any(c[:1] == ["systemctl"] for c in fake.calls)    # no bus, ever
    assert not _reloaded(fake, paths)                             # the watcher does it (C07)
    mesh = [p for p in r.data["stack_proxies"] if p["stack_id"] == "meshcom@r1"][0]
    assert mesh["listener_matches"] == "ok"


@pytest.mark.slow
def test_apply_web_context_timeout_unclaimed_names_the_watcher(tmp_path, monkeypatch):
    # Timeout split (a): the request is NEVER claimed -> the WATCHER is dead/not enabled. The stale
    # request is removed and the failure points at the integration remedies, not at nginx.
    from lhpc.core import service_webserver as SW
    svc0 = _svc(tmp_path)
    assert svc0.webserver_init(dns_sans=["pi.local"]).ok
    paths = svc0._paths
    _seed_meshcom_public(paths)
    _live_master(paths)
    req = _seed_hatch_units(tmp_path, monkeypatch, paths)
    monkeypatch.setenv("INVOCATION_ID", "abc123")
    monkeypatch.setattr(SW, "_RESTART_WATCH_WAIT_S", 0.8)
    monkeypatch.setattr(SW, "_RESTART_WATCH_POLL_S", 0.05)
    fake = FakeSystem(commands=_apply_cmds(paths),
                      listeners=[Listener(family="ipv4", ip="127.0.0.1", port=8443, inode=1),
                                 Listener(family="ipv4", ip="127.0.0.1", port=8444, inode=2)])
    r = ControllerService(system=fake.system, paths=paths).webserver_apply()
    assert not r.ok and "never picked up the request" in r.summary
    assert "lhpc self-update --repair-integration" in (r.next_commands or [])
    assert not req.exists()                                       # OUR stale request was removed
    assert "lhpc-nginx-restart.log" not in r.summary              # integration remedy, not nginx's


@pytest.mark.slow
def test_apply_web_context_timeout_claimed_names_nginx_evidence(tmp_path, monkeypatch):
    # Timeout split (b): the request WAS claimed but the listeners never came good -> the
    # integration worked; the failure points at the nginx-side evidence and removes nothing.
    from lhpc.core import service_webserver as SW
    svc0 = _svc(tmp_path)
    assert svc0.webserver_init(dns_sans=["pi.local"]).ok
    paths = svc0._paths
    _seed_meshcom_public(paths)
    _live_master(paths)
    req = _seed_hatch_units(tmp_path, monkeypatch, paths)
    monkeypatch.setenv("INVOCATION_ID", "abc123")
    monkeypatch.setattr(SW, "_RESTART_WATCH_WAIT_S", 1.0)
    monkeypatch.setattr(SW, "_RESTART_WATCH_POLL_S", 0.05)
    fake = FakeSystem(commands=_apply_cmds(paths),                # listeners NEVER flip
                      listeners=[Listener(family="ipv4", ip="127.0.0.1", port=8443, inode=1),
                                 Listener(family="ipv4", ip="127.0.0.1", port=8444, inode=2)])
    _watcher(monkeypatch, req)                                    # watcher claims, nginx stays bad
    r = ControllerService(system=fake.system, paths=paths).webserver_apply()
    assert not r.ok and "lhpc-nginx-restart.log" in r.summary
    assert "restart watcher ran" in r.summary
    assert "repair-integration" not in " ".join(r.next_commands or [])   # NOT an integration remedy


class _MovingFake(FakeSystem):
    """nginx keeps `held` ({port: address}) until `.flipped`; then it listens as the saved settings say. `others`: the
    ports that another user's program holds."""
    flipped, held, root, others = False, {}, None, ()

    def tcp_listeners(self):
        ports = self.held
        if self.flipped or ["systemctl", "--user", "restart", "lhpc-nginx.service"] in self.calls:
            cfg = load_config(self.root)
            ports = {cfg.webserver.port: "0.0.0.0" if cfg.webserver.remote_exposed else "127.0.0.1",
                     **{c.port: "0.0.0.0" if c.remote else "127.0.0.1" for c in cfg.stackweb.values() if c.enabled}}
        return [Listener(family="ipv4", ip=ip, port=port, inode=port) for port, ip in ports.items()] + [
            Listener(family="ipv4", ip="127.0.0.1", port=port, inode=port, uid=os.getuid() + 1) for port in self.others]


VIA_NGINX = {"X-LHPC-Peer": "loopback"}
PUBLIC = {"mode": "public", "scheme": "https", "access_mode": "auth-everywhere", "cidrs": "0.0.0.0/0",
          "confirm_phrase": "enable-remote-danger"}


@pytest.fixture
def moving(tmp_path, monkeypatch, web):
    """The managed console behind a running nginx that holds meshcom's proxy on loopback:8444. `post(path, fields)`
    presses an Apply; `deferred` holds the calls left for after the answer."""
    from types import SimpleNamespace

    from lhpc.core import service_webserver as SW
    svc0 = _svc(tmp_path)
    assert svc0.webserver_init(dns_sans=["pi.local"]).ok
    paths = svc0._paths
    config.save_stackweb_config(paths, "meshcom@r1", mode="local", port=8444)
    _live_master(paths)
    req = _seed_hatch_units(tmp_path, monkeypatch, paths)
    _seed_applied(paths, proxies=[("meshcom@r1", "127.0.0.1", 8444)])
    monkeypatch.setenv("INVOCATION_ID", "abc123")
    monkeypatch.setattr(SW, "_RESTART_WATCH_WAIT_S", 0.3)
    monkeypatch.setattr(SW, "_RESTART_WATCH_POLL_S", 0.01)
    fake = _MovingFake(commands=_apply_cmds(paths))
    fake.root, fake.held = paths, {8443: "127.0.0.1", 8444: "127.0.0.1"}
    deferred = []
    monkeypatch.setattr(webapp, "_defer", lambda delay, fn: deferred.append((delay, fn)))
    client = web(service_factory=lambda: ControllerService(system=fake.system, paths=paths))

    def post(path, fields=None, headers=VIA_NGINX):
        form = parse(client.get("/stacks", headers=headers).get_data(as_text=True))
        token = next(i["value"] for i in form.find("input", name="_csrf"))     # its cookie is this Host's
        r = client.post(path, data={"_csrf": token, **(fields or {})}, headers=headers)
        r.get_data()
        r.close()                                                 # the WSGI close, as waitress does
        return r
    return SimpleNamespace(client=client, paths=paths, req=req, fake=fake, deferred=deferred, post=post,
                           watcher=lambda **kw: _watcher(monkeypatch, req, **kw))


def _return_button(page):
    assert page.status_code == 200, page.headers.get("Location")     # a redirect carries no page
    [link] = [a["href"] for a in parse(page.get_data(as_text=True)).find("a")
              if a.text.startswith("Return to the console")]
    return link


@pytest.mark.parametrize("path,fields,back", [
    ("/webserver/apply", {}, "/stacks#firewall-row"),
    ("/webserver/configure", {}, "/stacks#webserver-row"),
    ("/webserver/stacks", PUBLIC, "/stacks?wsg=1#ws-stackwebs"),
    ("/stacks/meshcom/webserver", {**PUBLIC, "page": "meshcom@r1", "port": "8444"},
     "/stacks?open=meshcom&radio=r1#stack-webserver-meshcom@r1"),
], ids=["firewall-panel", "console", "all-stacks", "one-stack"])
def test_an_apply_that_restarts_nginx_answers_first_and_shows_its_result_afterwards(moving, path, fields, back):
    """nginx's restart cuts the browser's own connection: a redirect after it met no listener ("Unable to connect")."""
    if fields is not PUBLIC and "page" not in fields:             # these two forms apply what is saved
        _seed_meshcom_public(moving.paths)
    moving.watcher(on_claim=lambda: setattr(moving.fake, "flipped", True))
    page = moving.post(path, fields)
    assert page.status_code == 200 and "Restarting" in page.get_data(as_text=True)
    assert not moving.req.exists() and not moving.fake.flipped     # nothing restarts before the answer
    assert [delay for delay, _fn in moving.deferred] == [1.0]
    button = _return_button(page)
    early = moving.client.get(button, headers=VIA_NGINX)
    assert early.status_code == 200 and _return_button(early) == button   # not done yet: the same page again
    moving.deferred[0][1]()                                        # the deferred call
    assert moving.fake.flipped
    done = moving.client.get(button, headers=VIA_NGINX)
    assert done.status_code == 302 and done.headers["Location"] == back
    shown = moving.client.get(back, headers=VIA_NGINX).get_data(as_text=True)
    assert "nginx restarted via the restart watcher" in shown
    again = moving.client.get(button, headers=VIA_NGINX)           # shown once; then the button is a plain way back
    assert again.status_code == 302 and again.headers["Location"] == "/stacks#webserver-row"


def _in_use_banner(moving, path, fields):
    """(its element's document, its text) of the banner that a refused port shows on the page the Apply leads to."""
    sent = moving.post(path, fields)
    assert sent.status_code == 302, sent.status_code
    page = parse(moving.client.get(sent.headers["Location"], headers=VIA_NGINX).get_data(as_text=True))
    [box] = [b for b in page.find("div", class_="depnote-bad") if "is in use by another program" in b.text]
    return page.within(box), " ".join(box.text.split())


MESHCOM = "/stacks/meshcom/webserver"
MESHCOM_LOCAL = {"page": "meshcom@r1", "mode": "local", "scheme": "http", "access_mode": "no-auth"}


@pytest.mark.parametrize("path, fields", [
    ("/webserver/configure", {"access_mode": "auth-everywhere"}),
    (MESHCOM, MESHCOM_LOCAL),
], ids=["console", "stack-page"])
def test_a_port_in_use_is_followed_by_one_click_to_the_next_free_one(moving, path, fields):
    # The banner names the next free port; its one button saves that port and applies it, every other value as sent.
    moving.fake.others = (9000, 9001)
    banner, text = _in_use_banner(moving, path, {**fields, "port": "9000"})
    assert "Port 9000 is in use by another program" in text and "nothing was applied" in text and "9002 is free" in text
    assert "https://" not in text and "http://" not in text             # no address on a port that is not served
    [form], [button] = banner.find("form", method="post"), banner.find("button", type="submit")
    assert form["action"] == path and button.text == "Use 9002"
    assert form.has_attr("data-busy-form") and button.has_attr("data-busy-label")      # it applies: no second click
    assert not Path(_conf(moving.paths)).exists()                       # the refusal promoted nothing
    moving.fake.flipped = True                                          # nginx reloads and listens as saved
    sent = {i["name"]: i["value"] for i in banner.find("input", type="hidden") if i["name"] != "_csrf"}
    done = moving.post(path, sent)
    saved = load_config(moving.paths)
    got = saved.webserver if path != MESHCOM else saved.stackweb["meshcom@r1"]
    assert (got.port, got.access_mode) == (9002, fields["access_mode"])
    if path == MESHCOM:
        shown = parse(moving.client.get(done.headers["Location"], headers=VIA_NGINX).get_data(as_text=True))
        [result] = [b for b in shown.find("div", class_="depnote-ok") if "is on port 9002 now" in b.text]
        assert [a["href"] for a in shown.within(result).find("a")] == ["http://127.0.0.1:9002/"]
        assert "lhpc webserver apply" not in result.text                # it is applied: nothing is left to run
    else:
        assert done.status_code == 200 and ":9002" in done.get_data(as_text=True)      # the "Restarting" page's address


@pytest.mark.parametrize("path, fields, phrase", [
    (MESHCOM, {**PUBLIC, "page": "meshcom@r1"}, "enable-remote-danger"),
    (MESHCOM, {"page": "meshcom@r1", "mode": "lan", "scheme": "https", "access_mode": "auth-everywhere",
               "cidrs": "192.168.1.0/24", "confirm_phrase": "enable-remote"}, "enable-remote"),
    ("/webserver/configure", {"bind": "0.0.0.0", "access_mode": "auth-everywhere", "cidrs": "192.168.1.0/24",
                              "confirm_phrase": "enable-remote"}, "enable-remote"),
], ids=["public-page", "lan-page", "console"])
def test_a_port_in_use_on_the_network_is_put_into_the_form_and_its_confirmation_stays_asked(moving, path, fields, phrase):
    # The button posts nothing: it names the form that banners.js fills, and the phrase is still to be typed there.
    moving.fake.others = (9000,)
    sent = moving.post(path, {**fields, "port": "9000"})
    if path != MESHCOM:                                                      # its certificate gets this box's address first
        asked = parse(sent.get_data(as_text=True))
        sent = moving.post(path, {**fields, "port": "9000", "replacement_digest": asked.field_default("replacement_digest")})
    page = parse(moving.client.get(sent.headers["Location"], headers=VIA_NGINX).get_data(as_text=True))
    [box] = [b for b in page.find("div", class_="depnote-bad") if "is in use by another program" in b.text]
    banner, [button] = page.within(box), page.within(box).find("button", **{"data-use-port": "9001"})
    assert "9001 is free" in box.text and [c.text for c in banner.find("code")] == [phrase]
    assert button.text == "Use 9001" and button.has_attr("hidden") and not banner.find("form")    # shown by the script
    [form] = [f for f in page.find("form", action=button["data-form"]) if page.within(f).find("input", name="port")
              and [i["value"] for i in page.within(f).find("input", name="page")] == [p for p in [button["data-page"]] if p]]
    inside = page.within(form)
    assert inside.find("input", name="confirm_phrase")
    assert inside.field_default("cidrs") == fields["cidrs"]                  # the typed values stay
    moving.post(path, {k: v for k, v in {"page": fields.get("page"), "port": "9001"}.items() if v})
    saved = load_config(moving.paths)                                        # a port alone does not get around the phrase
    assert (saved.stackweb["meshcom@r1"] if path == MESHCOM else saved.webserver).port == 9000


def test_another_computers_browser_gets_no_link_to_an_address_of_the_box_alone(moving):
    remote = {"X-LHPC-Peer": "remote"}
    config.save_webserver_config(moving.paths, bind="0.0.0.0", remote_exposed=True, access_mode="auth-everywhere",
                                 allowed_cidrs=["192.168.1.0/24"])
    _seed_applied(moving.paths, console_bind="0.0.0.0", proxies=[("meshcom@r1", "127.0.0.1", 8444)])
    moving.fake.held, moving.fake.flipped = {8443: "0.0.0.0", 8444: "127.0.0.1"}, True
    done = moving.post(MESHCOM, {**MESHCOM_LOCAL, "port": "9002", "offered": "1"}, headers=remote)
    shown = parse(moving.client.get(done.headers["Location"], headers=remote).get_data(as_text=True))
    [result] = [b for b in shown.find("div", class_="depnote-ok") if "is on port 9002 now" in b.text]
    assert "http://127.0.0.1:9002/" in result.text and not shown.within(result).find("a")


def test_a_port_in_use_with_none_free_near_it_offers_no_button(moving):
    moving.fake.others = tuple(range(9000, 9021))
    banner, text = _in_use_banner(moving, MESHCOM, {**MESHCOM_LOCAL, "port": "9000"})
    assert "No port from 9001 to 9020 is free" in text and "Type another port" in text
    assert not banner.find("form")


def test_the_command_that_saves_the_free_port_is_the_whole_one(moving):
    moving.fake.others = (9000,)

    def refused(**kw):
        config.save_stackweb_config(moving.paths, "meshcom@r1", port=9000, **kw)
        return ControllerService(system=moving.fake.system, paths=moving.paths).webserver_apply().next_commands
    assert refused(mode="public", allowed_cidrs=("0.0.0.0/0",)) == [
        "lhpc webserver proxy meshcom@r1 --port 9001 --confirm-phrase enable-remote-danger"]
    assert refused(mode="local") == ["lhpc webserver proxy meshcom@r1 --port 9001"]
    config.save_webserver_config(moving.paths, port=9000)
    config.save_stackweb_config(moving.paths, "meshcom@r1", port=9001)                # not offered: LHPC's own
    r = ControllerService(system=moving.fake.system, paths=moving.paths).webserver_apply()
    assert r.next_commands == ["lhpc webserver configure --port 9002"]


@pytest.mark.parametrize("path, fields", [
    ("/webserver/apply", {}), ("/webserver/stacks", {"mode": "local", "scheme": "http", "access_mode": "no-auth"}),
], ids=["firewall-panel", "all-stacks"])
def test_an_apply_from_another_form_says_whose_port_is_in_use(moving, path, fields):
    config.save_stackweb_config(moving.paths, "meshcom@r1", mode="local", port=9000)
    moving.fake.others = (9000,)
    banner, text = _in_use_banner(moving, path, fields)
    assert "meshcom@r1 web page" in text and "http://" not in text             # no address on a port that is not served
    assert [f["action"] for f in banner.find("form", method="post")] == [MESHCOM]   # the button goes to that page's form


def test_a_restart_that_fails_after_the_answer_is_shown_by_the_button(moving):
    _seed_meshcom_public(moving.paths)
    moving.watcher()                                               # claimed, but the listener never moves
    button = _return_button(moving.post("/webserver/apply"))
    moving.deferred[0][1]()
    page = moving.client.get(button, headers=VIA_NGINX, follow_redirects=True).get_data(as_text=True)
    assert "logs/lhpc-nginx-restart.log" in page


@pytest.mark.parametrize("place", ["row", "level"])
def test_the_result_after_a_restart_returns_to_the_page_and_place_of_the_form(moving, place):
    _seed_meshcom_public(moving.paths)
    level = "/stacks/controller/menu/webserver-row--lhpc-webgui"
    doc = parse(moving.client.get(level, headers=VIA_NGINX).get_data(as_text=True))
    form = doc.within(next(f for f in doc.find("form") if f["action"] == "/webserver/configure"))
    fields = {c["name"]: form.field_default(c["name"]) or "" for tag in ("input", "select") for c in form.find(tag)
              if c["name"] and c["type"] != "checkbox" and c["name"] != "_csrf"}
    assert fields["return"] == level
    if place == "row":
        fields["_slot"] = next(b["value"] for b in form.find("button", name="_slot"))
    moving.watcher(on_claim=lambda: setattr(moving.fake, "flipped", True))
    button = _return_button(moving.post("/webserver/configure", fields))
    moving.deferred[0][1]()
    done = moving.client.get(button, headers=VIA_NGINX)
    assert done.headers["Location"].partition("#")[0] == level
    with moving.client.session_transaction() as kept:
        [(category, text)] = kept["_flashes"]
    assert "nginx restarted via the restart watcher" in text
    assert category == "ok @" + fields.get("_slot", "webserver-row--lhpc-webgui")


def test_a_console_outside_the_managed_unit_restarts_nginx_after_its_answer(moving, monkeypatch):
    monkeypatch.delenv("INVOCATION_ID")
    _seed_meshcom_public(moving.paths)
    restart = ["systemctl", "--user", "restart", "lhpc-nginx.service"]
    button = _return_button(moving.post("/webserver/apply"))
    assert restart not in moving.fake.calls
    moving.deferred[0][1]()
    assert restart in moving.fake.calls
    page = moving.client.get(button, headers=VIA_NGINX, follow_redirects=True).get_data(as_text=True)
    assert "nginx restarted to move the listener" in page


def test_a_restart_that_breaks_off_is_shown_and_logged(moving, monkeypatch, capsys):
    _seed_meshcom_public(moving.paths)
    button = _return_button(moving.post("/webserver/apply"))

    def broken(paths):
        raise RuntimeError("no pid file today")
    moving.watcher()
    monkeypatch.setattr(webserver, "nginx_master_active", broken)
    moving.deferred[0][1]()
    assert "WARN" in (err := capsys.readouterr().err) and "no pid file today" in err
    page = moving.client.get(button, headers=VIA_NGINX, follow_redirects=True).get_data(as_text=True)
    assert "no pid file today" in page


def test_the_firewalls_note_is_on_the_result_after_the_restart(moving, monkeypatch):
    monkeypatch.setattr(ControllerService, "firewall_gate_activation",
                        lambda self, ports: (True, "the firewall scripts are out of date", []))
    _seed_meshcom_public(moving.paths)
    moving.watcher(on_claim=lambda: setattr(moving.fake, "flipped", True))
    button = _return_button(moving.post("/webserver/apply"))
    moving.deferred[0][1]()
    page = moving.client.get(button, headers=VIA_NGINX, follow_redirects=True).get_data(as_text=True)
    assert "nginx restarted via the restart watcher" in page and "the firewall scripts are out of date" in page


def _restart_limit():
    """(starts, seconds) that systemd allows the restart helper, from its unit."""
    from lhpc.core import updater_units as U
    unit = U.render(U.RESTART_UNIT, "/r", "/r/src", "/r/venv")
    return tuple(int(re.search(rf"^{key}=(\d+)$", unit, re.MULTILINE)[1]) for key in ("StartLimitBurst", "StartLimitIntervalSec"))


def _systemd(moving, monkeypatch, clock):
    """The restart units as systemd runs them: each request starts the real helper, then nginx listens as saved. A start
    over the unit's limit fails its watcher, which serves no request any more. Returns the times of the starts. The limit
    here counts the starts of any 60 s; systemd's own window begins at its first start, so it allows no fewer."""
    from lhpc.core import service_webserver as SW
    monkeypatch.setattr(SW, "time", clock)
    monkeypatch.setattr(webserver_restart, "time", clock)
    burst, interval = _restart_limit()
    starts, failed, real = [], [], runtime_fs.open_marker_excl

    def written(paths, path, text, *a, **k):
        marker = real(paths, path, text, *a, **k)
        if path == moving.req and not failed:
            if sum(clock.now - t < interval for t in starts) >= burst:
                failed.append(clock.now)
                return marker
            starts.append(clock.now)
            assert ControllerService(system=moving.fake.system, paths=paths).webserver_run_restart_service().ok
            moving.fake.flipped = True
            moving.fake.held = {listener.port: listener.ip for listener in moving.fake.tcp_listeners()}
            moving.fake.flipped = False
        return marker
    monkeypatch.setattr(runtime_fs, "open_marker_excl", written)
    return starts


def test_every_apply_of_a_busy_minute_moves_its_listener(moving, monkeypatch, fake_clock):
    """The fourth restart within a minute tripped the unit's start limit: the watcher failed, and a page that was set to
    local stayed open to the network."""
    starts = _systemd(moving, monkeypatch, fake_clock)
    for n in range(6):
        remote = n % 2 == 0
        config.save_stackweb_config(moving.paths, "meshcom@r1", mode="public" if remote else "local", port=8444)
        moving.post("/webserver/apply")
        moving.deferred.pop()[1]()                                 # the restart after the answer
        assert moving.fake.held[8444] == ("0.0.0.0" if remote else "127.0.0.1"), n
        fake_clock.advance(5)
    assert len(starts) == 6
    assert starts[2] - starts[0] < 60                              # the first three do not wait


def test_a_restart_that_another_process_makes_during_the_wait_counts_too(moving, monkeypatch, fake_clock):
    starts = _systemd(moving, monkeypatch, fake_clock)
    for at in (1000.0, 1040.0, 1050.0):
        fake_clock.now = at
        webserver_restart.leave_request(moving.paths)

    def sleep(s):
        fake_clock.advance(s - 0.5)
        if len(starts) == 3:                                       # the first start is over 60 s ago: systemd allows it
            _note_starts(moving, [1040.0, 1050.0, fake_clock.now])
            runtime_fs.open_marker_excl(moving.paths, moving.req, "restart\n").close()
        fake_clock.advance(0.5)
    monkeypatch.setattr(fake_clock, "sleep", sleep)
    _seed_meshcom_public(moving.paths)
    moving.post("/webserver/apply")
    moving.deferred.pop()[1]()
    assert moving.fake.held[8444] == "0.0.0.0" and len(starts) == 5


@pytest.mark.parametrize("noted", [None, "", "[1, 2", "{}", "7", "[null, 1, 2]", "[999, 998]", "[5000, 6000, 7000]",
                                   "[1, 2, 3]"])
def test_a_restart_waits_for_nothing_but_three_starts_of_the_last_minute(moving, monkeypatch, fake_clock, noted):
    """No note, a damaged one, two starts, times of an earlier boot (ahead of this boot's clock), or old ones."""
    starts = _systemd(moving, monkeypatch, fake_clock)
    if noted is not None:
        (moving.paths.runtime_root / "state" / "nginx-restart.times").write_text(noted)
    _seed_meshcom_public(moving.paths)
    moving.post("/webserver/apply")
    moving.deferred.pop()[1]()
    assert starts == [1000.0] and moving.fake.held[8444] == "0.0.0.0"


def _meanwhile(monkeypatch, module, name, other):
    """At the first call of `module.name`, `other` runs in its own thread, as another process would: until it is done or
    waits for a lock that is held here. Returns the thread."""
    moved_on, flock, real = threading.Event(), fcntl.flock, getattr(module, name)

    def run():
        try:
            other()
        finally:
            moved_on.set()
    thread = threading.Thread(target=run, daemon=True)

    def seen_flock(fh, how):
        if threading.current_thread() is thread and not how & (fcntl.LOCK_NB | fcntl.LOCK_UN):
            try:
                return flock(fh, how | fcntl.LOCK_NB)
            except BlockingIOError:
                moved_on.set()
        return flock(fh, how)

    def first_call(*a, **k):
        if thread.ident is None:
            thread.start()
            assert moved_on.wait(20)
        return real(*a, **k)
    monkeypatch.setattr(fcntl, "flock", seen_flock)
    monkeypatch.setattr(module, name, first_call)
    return thread


def _note_starts(moving, times):
    (moving.paths.runtime_root / "state" / "nginx-restart.times").write_text(json.dumps(times))


def test_two_processes_that_ask_at_once_share_the_last_start_of_the_minute(moving, monkeypatch, fake_clock):
    """The second one asks while the first has decided and not yet noted its start: it does not decide on the same
    two starts."""
    starts = _systemd(moving, monkeypatch, fake_clock)
    for at in (1000.0, 1010.0):
        fake_clock.now = at
        webserver_restart.leave_request(moving.paths)
    second = _meanwhile(monkeypatch, runtime_fs, "atomic_write", lambda: webserver_restart.leave_request(moving.paths))
    webserver_restart.leave_request(moving.paths)
    second.join(10)
    assert len(starts) == 4 and starts[3] - starts[0] >= 60


def test_the_restart_that_a_console_start_asks_for_counts_and_waits_its_turn(moving, monkeypatch, fake_clock):
    starts = _systemd(moving, monkeypatch, fake_clock)
    monkeypatch.setattr(service_selfupdate, "time", fake_clock)
    svc = ControllerService(system=moving.fake.system, paths=moving.paths)
    monkeypatch.setattr(svc, "self_update_incomplete", lambda: ("units-stale", ""))
    webserver_restart.leave_request(moving.paths)
    fake_clock.now = 1020.0
    svc.self_update_request_repair()
    fake_clock.now = 1030.0
    webserver_restart.leave_request(moving.paths)
    webserver_restart.leave_request(moving.paths)                  # the fourth waits for the first to be a minute old
    assert starts[:3] == [1000.0, 1020.0, 1030.0] and starts[3] >= 1060.0
    assert "asked for one nginx restart" in svc.self_update_request_repair()
    assert len(starts) == 5 and starts[4] - starts[1] >= 60


def test_a_unit_repair_done_during_the_pause_needs_no_restart(moving, monkeypatch, fake_clock):
    """Each start of nginx starts the repair, also the three that made the pause due."""
    starts = _systemd(moving, monkeypatch, fake_clock)
    monkeypatch.setattr(service_selfupdate, "time", fake_clock)
    svc = ControllerService(system=moving.fake.system, paths=moving.paths)
    monkeypatch.setattr(svc, "self_update_incomplete", lambda: ("units-stale" if fake_clock.now < 1030 else "", ""))
    _note_starts(moving, [998.0, 999.0, 1000.0])
    assert svc.self_update_request_repair() == ""
    assert starts == [] and not moving.req.exists()


def test_starts_that_cannot_be_read_are_not_forgotten(moving, monkeypatch, fake_clock):
    """A failed read looked like "no start yet": the next note then dropped the earlier starts, and a fourth one ran."""
    starts = _systemd(moving, monkeypatch, fake_clock)
    _note_starts(moving, [998.0, 999.0])
    real = runtime_fs.read_text_regular

    def unread(paths, path, **k):
        if path.name == "nginx-restart.times":
            raise OSError("input/output error")
        return real(paths, path, **k)
    monkeypatch.setattr(runtime_fs, "read_text_regular", unread)
    with pytest.raises(OSError, match="input/output"):
        webserver_restart.leave_request(moving.paths)
    assert starts == [] and not moving.req.exists()
    monkeypatch.setattr(runtime_fs, "read_text_regular", real)
    webserver_restart.leave_request(moving.paths)
    webserver_restart.leave_request(moving.paths)                  # the fourth waits for the first to be a minute old
    assert starts[0] < 1001 and starts[1] >= 1058


def test_a_start_that_cannot_be_noted_is_not_asked_for(moving, monkeypatch, fake_clock):
    """A start nobody counts lets a later one trip the limit. The helper's own note may fail: the first one counts."""
    starts = _systemd(moving, monkeypatch, fake_clock)
    real = runtime_fs.atomic_write
    failing = [True]

    def write(paths, path, *a, **k):
        if failing and path.name == "nginx-restart.times":
            raise OSError("no space left")
        return real(paths, path, *a, **k)
    monkeypatch.setattr(runtime_fs, "atomic_write", write)
    _seed_meshcom_public(moving.paths)
    moving.post("/webserver/apply")
    result = moving.deferred.pop()[1]
    result()
    assert starts == [] and not moving.req.exists() and moving.fake.held[8444] == "127.0.0.1"

    failing.clear()
    note = ControllerService.webserver_run_restart_service

    def helper_without_space(self):
        failing.append(True)
        try:
            return note(self)
        finally:
            failing.clear()
    monkeypatch.setattr(ControllerService, "webserver_run_restart_service", helper_without_space)
    for _ in range(4):
        webserver_restart.leave_request(moving.paths)
    assert len(starts) == 4 and starts[3] - starts[0] >= 60


def test_a_switched_radio_does_not_wait_when_another_restart_takes_the_last_start_meanwhile(moving, monkeypatch, fake_clock):
    """The page follows the radio inside a web request, which nginx cuts off after a minute."""
    starts = _systemd(moving, monkeypatch, fake_clock)
    _note_starts(moving, [990.0, 995.0])
    _seed_meshcom_public(moving.paths)
    svc = ControllerService(system=moving.fake.system, paths=moving.paths)
    webserver.record_applied(moving.paths, svc._ws_policy(svc._stack_web_proxies(), svc.config()))
    promote = webserver.promote_config

    def another_restart(paths, conf):
        _note_starts(moving, [990.0, 995.0, 1000.0])
        return promote(paths, conf)
    monkeypatch.setattr(webserver, "promote_config", another_restart)
    assert proxy_rerender.follow(svc) == proxy_rerender.PRESS_APPLY_LATER
    assert starts == [] and not moving.req.exists() and fake_clock.now < 1002


def _press(moving, mode, **settings):
    """An Apply of meshcom's page: its restart is still to run."""
    config.save_stackweb_config(moving.paths, "meshcom@r1", mode=mode, port=8444, **settings)
    moving.post("/webserver/apply")
    return moving.deferred.pop()[1]


def _recorded(moving):
    return [(p["bind"], p["access_mode"]) for p in webserver.read_applied(moving.paths).get("proxies", [])]


@pytest.mark.parametrize("order", ["in order", "the newer one first"])
@pytest.mark.parametrize("meanwhile", ["nothing", "the first one's settings saved again"])
def test_two_applies_that_wait_for_their_restart_record_what_nginx_loads(moving, order, meanwhile):
    """nginx starts with the config file of the newer Apply, also when the older one's settings are saved again."""
    moving.watcher(on_claim=lambda: setattr(moving.fake, "flipped", True))
    first = _press(moving, "public", access_mode="auth-everywhere")
    second = _press(moving, "public", access_mode="no-auth")
    if meanwhile != "nothing":
        config.save_stackweb_config(moving.paths, "meshcom@r1", access_mode="auth-everywhere")
    for restart in (first, second) if order == "in order" else (second, first):
        restart()
    assert _recorded(moving) == [("0.0.0.0", "no-auth")]


def test_settings_only_saved_during_a_restart_do_not_change_its_record(moving):
    moving.watcher(on_claim=lambda: setattr(moving.fake, "flipped", True))
    restart = _press(moving, "public", access_mode="auth-everywhere")
    config.save_stackweb_config(moving.paths, "meshcom@r1", access_mode="no-auth")       # the same listeners
    restart()
    assert _recorded(moving) == [("0.0.0.0", "auth-everywhere")]                          # what nginx loaded


def test_a_restart_with_another_applys_config_leaves_no_record_of_its_own(moving):
    """The newer Apply is not proven yet, so neither the older one nor the record from before both holds."""
    moving.watcher(on_claim=lambda: setattr(moving.fake, "flipped", True))
    first = _press(moving, "public", access_mode="auth-everywhere")
    _press(moving, "public", access_mode="no-auth")
    first()
    assert _recorded(moving) == []


def _apply_no_auth(moving):
    """Another process saves meshcom's page without a login and applies it; the listeners are the same."""
    config.save_stackweb_config(moving.paths, "meshcom@r1", access_mode="no-auth")
    assert ControllerService(system=moving.fake.system, paths=moving.paths).webserver_apply().ok


@pytest.mark.parametrize("step", ["record_applied", "write_evidence", "drop_applied"])
def test_an_older_apply_or_a_verify_never_replaces_a_newer_record(moving, monkeypatch, step):
    """Another process's Apply comes between the look at nginx's config file, or at the record, and the write."""
    moving.watcher(on_claim=lambda: setattr(moving.fake, "flipped", True))
    older = _press(moving, "public", access_mode="auth-everywhere")
    if step == "drop_applied":                                     # the older one finds another config file
        newer = _press(moving, "public", access_mode="no-auth")
        other = _meanwhile(monkeypatch, webserver, step, newer)
    else:
        if step == "write_evidence":                               # a verify stores its result
            older()
            older = ControllerService(system=moving.fake.system, paths=moving.paths).webserver_verify
        other = _meanwhile(monkeypatch, webserver, step, lambda: _apply_no_auth(moving))
    older()
    other.join(20)
    assert other.ident and not other.is_alive()
    assert _recorded(moving) == [("0.0.0.0", "no-auth")]


def test_an_apply_that_ends_later_keeps_the_record_of_the_newer_one(moving, monkeypatch):
    """A whole second Apply right after the first one put its config file in place: its record is not the one from before."""
    moving.fake.held = {8443: "127.0.0.1", 8444: "0.0.0.0"}                # as saved: nginx only reloads
    promote, newer = webserver.promote_config, []

    def apply(mode):
        config.save_stackweb_config(moving.paths, "meshcom@r1", mode="public", port=8444, access_mode=mode)
        return ControllerService(system=moving.fake.system, paths=moving.paths).webserver_apply()

    def promote_then_a_newer_one(paths, conf):
        before = promote(paths, conf)
        if not newer:
            newer.append(None)
            newer[0] = apply("no-auth")
        return before
    monkeypatch.setattr(webserver, "promote_config", promote_then_a_newer_one)
    assert apply("auth-everywhere").ok and newer[0].ok
    assert _recorded(moving) == [("0.0.0.0", "no-auth")]


@pytest.mark.parametrize("meanwhile, ok", [("older settings", True), ("gone", True), ("disk full", False)])
def test_an_apply_puts_the_config_in_place_that_it_checked(moving, monkeypatch, meanwhile, ok):
    """Every Apply and every verify writes the same draft file; another one comes between this Apply's check and its write."""
    moving.fake.held = {8443: "127.0.0.1", 8444: "0.0.0.0"}                # as saved: nginx only reloads

    def rendered(mode):
        config.save_stackweb_config(moving.paths, "meshcom@r1", mode="public", port=8444, access_mode=mode)
        svc = ControllerService(system=moving.fake.system, paths=moving.paths)
        return svc, webserver.render_nginx_config(moving.paths, svc.config().webserver, svc._stack_web_proxies())
    draft, promote = moving.paths.under(*webserver.NGINX_CONF_STAGED), webserver.promote_config
    (_, older), (svc, wanted) = rendered("no-auth"), rendered("auth-everywhere")
    live = moving.paths.under(*webserver.NGINX_CONF)
    live.parent.mkdir(exist_ok=True)
    live.write_text("# the config from before\n")
    record = webserver.read_applied(moving.paths)

    def later(*args):
        if meanwhile == "disk full":
            raise OSError(28, "No space left on device")
        draft.unlink() if meanwhile == "gone" else draft.write_text(older)
        return promote(*args)
    monkeypatch.setattr(webserver, "promote_config", later)
    res = svc.webserver_apply()
    assert res.ok is ok and live.read_text() == (wanted if ok else "# the config from before\n") and wanted != older
    if ok:
        assert _recorded(moving) == [("0.0.0.0", "auth-everywhere")]
    else:
        assert "No space left" in res.summary and webserver.read_applied(moving.paths) == record


def test_nginx_checks_the_applys_own_draft_and_not_the_one_of_another_apply(moving, monkeypatch):
    """A second Apply with a good config comes while nginx is about to read the first one's, which it refuses."""
    paths, cfg, render = moving.paths, config.load_config(moving.paths).webserver, webserver.render_nginx_config
    texts, others, at_the_lock, lock = ["# refused\n", "# good\n"], [], threading.Event(), reslock.operation_lock
    monkeypatch.setattr(webserver, "render_nginx_config", lambda *a, **k: render(*a, **k) + texts.pop(0))
    monkeypatch.setattr(reslock, "operation_lock", lambda *a, **k: (others and at_the_lock.set(), lock(*a, **k))[1])

    def check(system, path):
        if not others:
            others.append(threading.Thread(target=webserver.stage_and_validate, args=(system, paths, cfg), daemon=True))
            others[0].start()
            assert at_the_lock.wait(10)
            others[0].join(0.5)                                             # ends only when nothing holds it back
        return "refused" not in Path(path).read_text(), "nginx's answer"
    monkeypatch.setattr(webserver, "validate_config", check)
    ok, _msg, conf = webserver.stage_and_validate(moving.fake.system, paths, cfg)
    others[0].join(10)
    assert not others[0].is_alive() and not ok and conf.endswith("# refused\n")
    assert paths.under(*webserver.NGINX_CONF_STAGED).read_text().endswith("# good\n")          # its turn came


def test_an_unreadable_config_file_leaves_no_record(moving, monkeypatch):
    """The record from before would name listeners that nginx no longer has."""
    moving.watcher(on_claim=lambda: setattr(moving.fake, "flipped", True))
    restart = _press(moving, "public", access_mode="auth-everywhere")
    assert webserver.read_applied(moving.paths)["proxies"]

    def unreadable(paths):
        raise OSError("input/output error")
    monkeypatch.setattr(webserver, "live_config", unreadable)
    restart()
    assert _recorded(moving) == []


_RESULT_PATH = re.compile(r"/webserver/applied/[\w-]+")


@pytest.mark.parametrize("fields,address", [
    ({"port": "9443"}, "https://localhost:9443"), ({"scheme": "http", "access_mode": "no-auth"}, "http://localhost:8443")],
    ids=["port", "scheme"])
@pytest.mark.parametrize("record", ["recorded", "no record"])
def test_an_apply_that_moves_the_console_links_its_new_address(moving, fields, address, record):
    """nginx only reloads for a new port or scheme, but the page's own address is gone after it."""
    if record == "no record":
        webserver.write_evidence(moving.paths, {"checked_at": "T"})
    moving.fake.held = {8443: "127.0.0.1", 9443: "127.0.0.1", 8444: "127.0.0.1"}
    page = moving.post("/webserver/configure", fields)
    assert page.status_code == 200 and moving.deferred == []       # applied already, no restart
    link = _return_button(page)
    path = link.removeprefix(address)
    assert link == address + path and _RESULT_PATH.fullmatch(path), link
    shown = moving.client.get(path, headers=VIA_NGINX, follow_redirects=True)
    assert "webserver configuration applied and nginx reloaded" in shown.get_data(as_text=True)


def test_a_result_shown_by_another_request_is_not_shown_twice(moving, monkeypatch):
    _seed_meshcom_public(moving.paths)
    moving.watcher(on_claim=lambda: setattr(moving.fake, "flipped", True))
    button = _return_button(moving.post("/webserver/apply"))
    moving.deferred[0][1]()
    peek = OneShot.peek

    def taken_right_after(self, nonce):
        entry = peek(self, nonce)
        self.take(nonce)
        return entry
    monkeypatch.setattr(OneShot, "peek", taken_right_after)
    second = moving.client.get(button, headers=VIA_NGINX)
    assert second.status_code == 302 and second.headers["Location"] == "/stacks#webserver-row"
    with moving.client.session_transaction() as kept:
        assert not kept.get("_flashes")


def test_an_apply_that_closes_the_console_to_this_browser_names_the_boxs_own_address(moving, capsys, monkeypatch):
    """Until the restart is done the console is still open to the LAN: the page must not say that it is closed, also not
    one that is made while the restart fails."""
    lan = {"X-LHPC-Peer": "remote", "Host": "192.168.0.5"}
    config.save_webserver_config(moving.paths, bind="0.0.0.0", remote_exposed=True, allowed_cidrs=["192.168.0.0/24"],
                                 access_mode="auth-everywhere", ip_sans=["192.168.0.5"])
    _seed_applied(moving.paths, console_bind="0.0.0.0", proxies=[("meshcom@r1", "127.0.0.1", 8444)])
    moving.fake.held = {8443: "0.0.0.0", 8444: "127.0.0.1"}
    page = moving.post("/webserver/configure", {"bind": "127.0.0.1"},
                       lan)
    text = page.get_data(as_text=True)
    [new] = [a["href"] for a in parse(text).find("a") if a.text == "https://127.0.0.1:8443"]
    assert "SSH tunnel" in text
    assert "address after the restart is" in " ".join(text.split()) and "address is now" not in text   # not done yet
    here = _return_button(page)
    assert _RESULT_PATH.fullmatch(here) and new == "https://127.0.0.1:8443" + here   # this address tells whether it worked
    url_for = webapp.url_for

    def fails_meanwhile(endpoint, **values):
        if endpoint == "webserver_applied":
            moving.deferred[0][1]()                                # nobody claims the request: still open to the LAN
        return url_for(endpoint, **values)
    with monkeypatch.context() as now:
        now.setattr(webapp, "url_for", fails_meanwhile)
        early = moving.client.get(here, headers=lan)
    text = early.get_data(as_text=True)
    assert _return_button(early) == here and "address is now" not in text
    assert "never picked up the request" in capsys.readouterr().err
    shown = moving.client.get(here, headers=lan, follow_redirects=True)
    assert shown.status_code == 200 and "never picked up the request" in shown.get_data(as_text=True)


@pytest.mark.parametrize("fields,headers,new", [
    ({"scheme": "http", "access_mode": "no-auth"}, {}, "http://127.0.0.1:8443"),
    ({"scheme": "http", "access_mode": "no-auth", "port": "9443"}, {}, ""), ({}, {}, ""),
    ({"scheme": "http", "access_mode": "no-auth"}, {"X-LHPC-Peer": "remote", "Host": "192.168.0.5"}, "")],
    ids=["http", "http on another port", "still https", "http, closed to this browser"])
@pytest.mark.parametrize("works", [True, False], ids=["works", "fails"])
def test_the_button_during_a_restart_opens_an_address_that_can_tell_the_result(moving, fields, headers, new, works):
    """The console closes to the box itself, which restarts nginx. Its old https address is dead once http is in force, and
    nginx on https sends http on: the same address with http opens the console in both cases."""
    lan = {**VIA_NGINX, "Host": "127.0.0.1", **headers}            # nginx passes the Host without its port
    config.save_webserver_config(moving.paths, bind="0.0.0.0", remote_exposed=True, allowed_cidrs=["192.168.0.0/24"],
                                 access_mode="auth-everywhere", ip_sans=["192.168.0.5"])
    _seed_applied(moving.paths, console_bind="0.0.0.0", proxies=[("meshcom@r1", "127.0.0.1", 8444)])
    moving.fake.held = {8443: "0.0.0.0", 8444: "127.0.0.1"}
    if works:
        moving.watcher(on_claim=lambda: setattr(moving.fake, "flipped", True))
    page = moving.post("/webserver/configure", {"bind": "127.0.0.1", **fields}, lan)
    button = _return_button(page)
    path = button.removeprefix(new)
    assert button == new + path and _RESULT_PATH.fullmatch(path), button
    assert ("if this address still opens the console" in page.get_data(as_text=True)) is bool(fields and not new)
    assert _return_button(moving.client.get(path, headers=lan)) == button     # pressed before the restart is done
    moving.deferred[0][1]()
    shown = moving.client.get(path, headers=lan, follow_redirects=True).get_data(as_text=True)
    assert ("nginx restarted via the restart watcher" in shown) is works
    assert ("never picked up the request" in shown) is not works


@pytest.mark.parametrize("case", ["only a reload", "refused", "firewall pending", "restart units missing", "not through nginx"])
def test_an_apply_that_cuts_nothing_off_still_redirects_with_its_result(moving, monkeypatch, case):
    fields, headers, result = {}, VIA_NGINX, "webserver configuration applied and nginx reloaded"
    if case == "refused":
        fields, result = {"port": "x"}, "is not a number"
    elif case == "firewall pending":
        monkeypatch.setattr(ControllerService, "firewall_gate_activation",
                            lambda self, ports: (False, "Firewall changes pending", []))
        result = "Firewall changes pending"
    elif case != "only a reload":
        _seed_meshcom_public(moving.paths)
        if case == "restart units missing":
            for unit in (moving.paths.runtime_root / "home/.config/systemd/user").iterdir():
                unit.unlink()
            result = "the restart watcher could not be verified"
        else:                                                      # the console's own port: nginx carries nothing here
            headers, result = {}, "nginx restarted via the restart watcher"
            moving.watcher(on_claim=lambda: setattr(moving.fake, "flipped", True))
    r = moving.post("/webserver/configure", fields, headers)
    assert r.status_code == 302 and r.headers["Location"] == "/stacks#webserver-row"
    assert moving.deferred == []
    assert result in moving.client.get("/stacks").get_data(as_text=True)


@pytest.mark.parametrize("settings", ["", "[operator\n"], ids=["read", "do not read"])
def test_restart_claim_consumes_request_once_and_refuses_stray(tmp_path, settings):
    # Startup-recovery + claim discipline: a (possibly stale) request is consumed exactly once —
    # the declarative restart then proceeds; a second start with no request is a clean stray no-op.
    # Also while the settings do not read: a request that stays starts the unit again and again.
    from lhpc.core import updater_units as U
    svc = _svc(tmp_path)
    local = tmp_path / "config" / "local.toml"
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_text(settings)
    paths = svc._paths
    req = paths.under(*U.NGINX_RESTART_REQUEST_REL)
    req.parent.mkdir(parents=True, exist_ok=True)
    req.write_text("restart\n")                                   # stale request (crash survivor)
    r = svc.webserver_run_restart_service()
    assert r.ok and r.data.get("consumed") is True
    assert not req.exists()
    assert not paths.under(*U.NGINX_RESTART_INFLIGHT_REL).exists()   # breadcrumb cleaned
    r2 = svc.webserver_run_restart_service()                      # stray start
    assert r2.ok and r2.data.get("noop") is True


def test_restart_claim_recovers_a_stale_inflight_breadcrumb(tmp_path):
    # A crashed prior restart run left an in-flight breadcrumb: unlike self-update (multi-step, needs
    # recovery) a restart is idempotent — the stale breadcrumb is cleared and the claim retried.
    from lhpc.core import updater_units as U
    svc = _svc(tmp_path)
    paths = svc._paths
    req = paths.under(*U.NGINX_RESTART_REQUEST_REL)
    inflight = paths.under(*U.NGINX_RESTART_INFLIGHT_REL)
    req.parent.mkdir(parents=True, exist_ok=True)
    req.write_text("restart\n")
    inflight.write_text("crashed\n")
    r = svc.webserver_run_restart_service()
    assert r.ok and r.data.get("consumed") is True
    assert not req.exists() and not inflight.exists()


def test_apply_stack_proxy_stuck_listener_fails_closed_naming_stack(tmp_path):
    # Even the automatic restart cannot rebind (listener pinned to loopback) -> apply must FAIL,
    # name the stuck stack, and never report the exposure as effective.
    svc0 = _svc(tmp_path)
    assert svc0.webserver_init(dns_sans=["pi.local"]).ok
    paths = svc0._paths
    _seed_meshcom_public(paths)
    _live_master(paths)
    fake = FakeSystem(commands=_apply_cmds(paths),
                      listeners=[Listener(family="ipv4", ip="127.0.0.1", port=8443, inode=1),
                                 Listener(family="ipv4", ip="127.0.0.1", port=8444, inode=2)])
    r = ControllerService(system=fake.system, paths=paths).webserver_apply()
    assert not r.ok and "did not take effect" in r.summary
    assert "meshcom@r1" in r.summary                                # the stuck listener is NAMED
    assert ["systemctl", "--user", "restart", "lhpc-nginx.service"] in fake.calls
    assert r.data["checks"]["stack_listener_matches"] == "failed"


def test_apply_no_restart_when_scope_already_matches(tmp_path):
    svc0 = _svc(tmp_path)
    assert svc0.webserver_init(dns_sans=["pi.local"]).ok
    paths = svc0._paths                                          # loopback desired (default)
    _live_master(paths)
    fake = FakeSystem(commands=_apply_cmds(paths),
                      listeners=[Listener(family="ipv4", ip="127.0.0.1", port=8443, inode=1)])
    r = ControllerService(system=fake.system, paths=paths).webserver_apply()
    assert r.ok and "reloaded" in r.summary
    assert not any(c[:1] == ["systemctl"] for c in fake.calls)    # reload sufficed, no restart


def test_restart_primitive_calls_systemctl(tmp_path):
    paths = Paths(runtime_root=tmp_path)
    ok = FakeSystem(commands={
        ("systemctl", "--user", "restart", "lhpc-nginx.service"): CommandResult(0, "", "")})
    assert webserver.restart(ok.system, paths)[0] == "restarted"
    assert ["systemctl", "--user", "restart", "lhpc-nginx.service"] in ok.calls
    bad = FakeSystem(commands={
        ("systemctl", "--user", "restart", "lhpc-nginx.service"): CommandResult(1, "", "boom")})
    assert webserver.restart(bad.system, paths)[0] == "failed"
    # Live-found: under sudo/root the user bus answers EPERM and the generic advice misled — the
    # failure must name the actual remedy (re-run as the operator, without sudo).
    eperm = FakeSystem(commands={
        ("systemctl", "--user", "restart", "lhpc-nginx.service"): CommandResult(
            1, "", "Failed to connect to user scope bus via local transport: Operation not permitted")})
    state, msg = webserver.restart(eperm.system, paths)
    assert state == "failed" and "not sudo/root, not the web console" in msg


def test_restart_without_output_names_the_reason_and_the_resulting_state(tmp_path):
    """A silent systemctl failure used to print the literal "restart failed", so our own expired
    budget looked like an nginx fault and sent the operator to the nginx log (live-found on a
    Zero). Name which of the two happened, and what the unit ended up as."""
    timed = FakeSystem(commands={
        ("systemctl", "--user", "restart", "lhpc-nginx.service"):
            CommandResult(124, "", "", timed_out=True),
        ("systemctl", "--user", "is-active", "lhpc-nginx.service"): CommandResult(0, "active\n", "")})
    state, msg = webserver.restart(timed.system, Paths(runtime_root=tmp_path))
    assert state == "failed"
    assert "budget of 120s expired" in msg and "the unit is now active" in msg
    assert "lhpc webserver apply" in msg               # active -> a retry proves the listener

    quiet = FakeSystem(commands={
        ("systemctl", "--user", "restart", "lhpc-nginx.service"): CommandResult(3, "", ""),
        ("systemctl", "--user", "is-active", "lhpc-nginx.service"): CommandResult(3, "failed\n", "")})
    state, msg = webserver.restart(quiet.system, Paths(runtime_root=tmp_path))
    assert state == "failed"
    assert "exited 3 without a message" in msg and "the unit is now failed" in msg
    assert "lhpc webserver apply" not in msg           # not active -> no misleading retry hint


def test_apply_refuses_invalid_config(tmp_path):
    svc0 = _svc(tmp_path)
    assert svc0.webserver_init(dns_sans=["pi.local"]).ok
    fake = FakeSystem(commands={
        ("nginx", "-v"): CommandResult(0, "", "nginx/1.24"),
        ("nginx", "-t", "-c", _staged(svc0._paths)): CommandResult(1, "", "emerg: bad"),
    })
    svc = ControllerService(system=fake.system, paths=svc0._paths)
    r = svc.webserver_apply()
    assert not r.ok and "previous proven configuration remains active" in r.summary
    assert not any(c[:3] == ["nginx", "-s", "reload"] for c in fake.calls)   # never reloaded


def test_apply_refuses_when_nginx_not_installed(tmp_path):
    svc0 = _svc(tmp_path)
    assert svc0.webserver_init(dns_sans=["pi.local"]).ok
    # FakeSystem with no nginx command mapping -> `nginx -v` returns not_found.
    svc = ControllerService(system=FakeSystem().system, paths=svc0._paths)
    r = svc.webserver_apply()
    assert not r.ok and "nginx is not installed" in r.summary
    assert any("sudo apt install -y nginx" in d for d in r.details)
    assert "sudo apt install -y nginx" in " ".join(r.next_commands)


def test_monitor_lists_nginx_as_system_dependency(tmp_path):
    svc0 = _svc(tmp_path)
    assert svc0.webserver_init(dns_sans=["pi.local"]).ok
    # before verify -> status unknown; nginx declared as a system dep with its install command
    mon = svc0.webserver_monitor().data
    deps = {d["name"]: d for d in mon["system_deps"]}
    assert deps["nginx"]["install"] == "sudo apt install -y nginx"
    assert deps["nginx"]["status"] == "unknown"
    # after a verify that finds nginx absent -> status 'absent' + a warning
    svc = ControllerService(system=FakeSystem().system, paths=svc0._paths)   # no nginx
    assert svc.webserver_verify().data["checks"]["nginx_present"] == "failed"
    mon2 = svc.webserver_monitor().data
    assert {d["name"]: d["status"] for d in mon2["system_deps"]}["nginx"] == "absent"
    assert any("nginx" in w["text"] and "apt install" in w["text"] for w in mon2["warnings"])


def test_controller_component_isolation(tmp_path):
    # correction #10: controller is NOT a managed stack, and every generic verb refuses it.
    svc = _svc(tmp_path)
    stack_ids = {s.id for s in svc.stacks()}
    assert "loraham-pi-control" not in stack_ids            # not in the managed set
    for verb in ("install", "update", "uninstall", "clean", "build", "test", "start", "stop"):
        r = getattr(svc, verb)("loraham-pi-control")
        assert not r.ok and "self-update" in " ".join(r.next_commands)


@pytest.mark.contract
@pytest.mark.safety("exposure-fail-closed")
def test_configure_apply_remote_no_auth_needs_elevated_confirmation(tmp_path):
    # Single Apply must STILL refuse remote no-auth without the elevated typed confirmation, and save
    # nothing (the safety invariant survives the Save+Apply merge).
    svc = _svc(tmp_path)
    r = svc.webserver_configure_apply(bind="0.0.0.0", access_mode="no-auth",
                                      allowed_cidrs=["0.0.0.0/0"])          # no confirmation
    assert not r.ok and "elevated confirmation" in r.summary
    assert svc.config().webserver.remote_exposed is False                  # nothing written


def test_configure_apply_saves_remote_with_elevated_confirmation(tmp_path):
    # WITH the elevated confirmation it saves ALL fields in one write (incl. remote_exposed derived
    # from bind + allowed_cidrs), then applies (apply itself may repair-require without nginx here).
    svc = _svc(tmp_path)
    assert not svc.webserver_configure_apply(bind="0.0.0.0", access_mode="no-auth", allowed_cidrs=["0.0.0.0/0"],
                                          confirm=True, confirm_public=True).ok   # saved; no nginx to apply
    cfg = svc.config().webserver
    assert cfg.bind == "0.0.0.0" and cfg.remote_exposed is True and cfg.access_mode == "no-auth"
    assert list(cfg.allowed_cidrs) == ["0.0.0.0/0"]


@pytest.mark.contract
@pytest.mark.safety("exposure-fail-closed")
def test_configure_apply_loopback_needs_no_confirmation(tmp_path):
    # A loopback config derives remote_exposed=False and applies with no confirmation gate: the
    # non-default port is saved and the apply goes on to its nginx dependency (absent here).
    svc = _svc(tmp_path)
    res = svc.webserver_configure_apply(bind="127.0.0.1", port=8444)
    assert not res.ok and res.next_commands == ["sudo apt install -y nginx"]
    cfg = svc.config().webserver
    assert (cfg.bind, cfg.port, cfg.remote_exposed) == ("127.0.0.1", 8444, False)


def test_plan_exposure_elevates_and_flags_cleartext_http():
    from lhpc.core.config import WebserverConfig
    p = webserver.plan_exposure(WebserverConfig(bind="0.0.0.0", remote_exposed=True,
                                                allowed_cidrs=("192.168.0.0/24",),
                                                scheme="http", access_mode="no-auth"))
    assert p["remote"] and p["danger"] == "elevated" and p["cleartext"] is True


def test_monitor_view_exposes_live_scope(tmp_path):
    from lhpc.core.config import WebserverConfig
    v = webserver.monitor_view(Paths(runtime_root=tmp_path), WebserverConfig(),
                               live_listener_scope="loopback")
    assert v["live_scope"] == "loopback" and v["pending"] is False


def test_posture_security_is_tri_state():
    def sec(local, public, mode):
        return webserver.posture(local=local, public=public, access_mode=mode)["sec_level"]
    # Loopback is ALWAYS green — even with no-auth (nothing remote reaches it).
    assert sec(True, False, "no-auth") == "ok"
    assert sec(True, False, "local-open-remote-auth") == "ok"
    # Off-loopback + no-auth = RED (unauthenticated remote), whether LAN- or public-scoped.
    assert sec(False, False, "no-auth") == "bad"
    assert sec(False, True, "no-auth") == "bad"
    # Off-loopback + auth, restricted to a LAN (not public) = GREEN.
    assert sec(False, False, "auth-everywhere") == "ok"
    assert sec(False, False, "local-open-remote-auth") == "ok"
    # Off-loopback + auth but PUBLIC (all source addresses, 0.0.0.0/0) = YELLOW.
    assert sec(False, True, "auth-everywhere") == "warn"
    assert sec(False, True, "local-open-remote-auth") == "warn"
    # An UNKNOWN access mode off loopback is treated as UNAUTHENTICATED (fail-closed) — never a green pill.
    assert sec(False, False, "bogus-mode") == "bad"
    assert sec(True, False, "bogus-mode") == "ok"          # loopback stays green (nothing remote reaches it)
    # Off-loopback + auth but NO allowed CIDRs at all is an UNAPPLIABLE desired state -> YELLOW + iface
    # "unset", so the pill AGREES with the "no allowed source CIDR" warning shown right below it.
    nocidr = webserver.posture(local=False, public=False, access_mode="auth-everywhere", has_cidrs=False)
    assert nocidr["sec_level"] == "warn" and nocidr["iface"] == "unset"
    withcidr = webserver.posture(local=False, public=False, access_mode="auth-everywhere", has_cidrs=True)
    assert withcidr["sec_level"] == "ok" and withcidr["iface"] == "LAN"      # a real CIDR -> LAN-green
    # Labels unchanged.
    p = webserver.posture(local=False, public=True, access_mode="local-open-remote-auth")
    assert p["iface"] == "All interfaces" and p["auth"] == "remote-auth"


def test_posture_scheme_indicator_and_worst_wins():
    from lhpc.core import webserver
    # scheme is echoed for the leading indicator; https default keeps the existing colours.
    assert webserver.posture(local=True, public=False, access_mode="auth-everywhere")["scheme"] == "https"
    # http on loopback -> GREEN (only this box reaches it); http off loopback (remote cleartext) -> RED; https -> stays green.
    assert webserver.posture(local=True, public=False, access_mode="auth-everywhere", scheme="http")["sec_level"] == "ok"
    assert webserver.posture(local=False, public=False, access_mode="auth-everywhere", scheme="http")["sec_level"] == "bad"
    assert webserver.posture(local=True, public=False, access_mode="auth-everywhere", scheme="https")["sec_level"] == "ok"
    # worst-wins: an already-RED auth posture (remote no-auth) is NOT downgraded by an https scheme.
    assert webserver.posture(local=False, public=False, access_mode="no-auth", scheme="https")["sec_level"] == "bad"


def test_posture_per_item_levels_for_individual_pills():
    from lhpc.core import webserver
    # Each summary item is coloured on its OWN dimension (auth / iface / scheme), so a green item
    # never masks a red neighbour.
    # Remote, unauthenticated, cleartext, public bind: auth RED, iface YELLOW, scheme RED.
    p = webserver.posture(local=False, public=True, access_mode="no-auth", scheme="http")
    assert p["auth_level"] == "bad" and p["iface_level"] == "warn" and p["scheme_level"] == "bad"
    # Loopback open http: auth GREEN (local open is safe), iface GREEN (Local), scheme GREEN (http local).
    p = webserver.posture(local=True, public=False, access_mode="no-auth", scheme="http")
    assert p["auth_level"] == "ok" and p["iface_level"] == "ok" and p["scheme_level"] == "ok"
    # Remote auth, restricted CIDRs, https: every dimension GREEN.
    p = webserver.posture(local=False, public=False, access_mode="local-open-remote-auth",
                          has_cidrs=True, scheme="https")
    assert p["auth_level"] == "ok" and p["iface_level"] == "ok" and p["scheme_level"] == "ok"
    # Off-loopback with no CIDRs (unappliable): iface YELLOW (unset) even though authed+https.
    p = webserver.posture(local=False, public=False, access_mode="auth-everywhere",
                          has_cidrs=False, scheme="https")
    assert p["auth_level"] == "ok" and p["iface_level"] == "warn" and p["scheme_level"] == "ok"


def test_monitor_view_running_pill_is_nginx_or_lhpc_web(tmp_path):
    from lhpc.core.config import WebserverConfig
    p = Paths(runtime_root=tmp_path)
    # This session proxied through nginx -> green "nginx"; served directly by lhpc-web -> yellow.
    up = webserver.monitor_view(p, WebserverConfig(), live_listener_scope="loopback", served_via_nginx=True)
    assert up["posture"]["run"] == "nginx" and up["posture"]["run_level"] == "ok"
    down = webserver.monitor_view(p, WebserverConfig(), live_listener_scope="absent", served_via_nginx=False)
    assert down["posture"]["run"] == "lhpc-web" and down["posture"]["run_level"] == "warn"


def _svc_webserver_blockers(tmp_path, fake=None):
    return ControllerService(system=(fake or FakeSystem()).system,
                             paths=Paths(runtime_root=tmp_path))


def _app(web, tmp_path):
    """(client, service) over a fresh runtime root."""
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    return web(service_factory=lambda: svc), svc


def _staged_webserver_blockers(paths):
    return str(paths.under(*webserver.NGINX_CONF_STAGED))     # nginx -t validates the staged file


def test_reset_unproven_without_master_preserves_pki(tmp_path):
    svc0 = _svc_webserver_blockers(tmp_path)
    assert svc0.webserver_init(dns_sans=["pi.local"]).ok
    assert svc0.webserver_cert_issue("laptop", "pw").ok
    assert svc0.webserver_expose(["192.168.0.0/24"], confirm=True, replace_certificate=True).ok   # desired: exposed
    fake = FakeSystem(commands={("nginx", "-v"): CR(0, "", ""),
                                ("nginx", "-t", "-c", _staged_webserver_blockers(svc0._paths)): CR(0, "", "ok")})
    svc = ControllerService(system=fake.system, paths=svc0._paths)   # no nginx master (no pidfile)
    r = svc.webserver_reset_defaults()
    assert not r.ok and "not proven off" in r.summary, r.summary   # config valid but no master
    cfg = svc.config().webserver
    assert cfg.remote_exposed is False and cfg.bind == "127.0.0.1" and cfg.allowed_cidrs == ()
    # PKI + client inventory preserved by reset
    assert pki.pki_status(svc._paths)["server_ca"]["present"]
    assert any(c["label"] == "laptop" for c in pki.list_client_certs(svc._paths))


def test_reset_proven_with_running_master(tmp_path):
    svc0 = _svc_webserver_blockers(tmp_path)
    assert svc0.webserver_init(dns_sans=["pi.local"]).ok
    paths = svc0._paths
    runtime_fs.mkdir(paths, "state", "run")
    runtime_fs.write_marker(paths, paths.under(*webserver.NGINX_PID), str(os.getpid()))
    conf = _conf(paths)
    fake = FakeSystem(commands={("nginx", "-v"): CR(0, "", ""),
                                ("nginx", "-t", "-c", _staged_webserver_blockers(paths)): CR(0, "", "ok"),
                                ("nginx", "-s", "reload", "-c", conf): CR(0, "", "")},
                      listeners=[Listener("ipv4", "127.0.0.1", 8443, 1)])
    svc = ControllerService(system=fake.system, paths=paths)
    r = svc.webserver_reset_defaults()
    assert r.ok and "ceased" in r.summary
    assert svc.webserver_monitor().data["effective"].get("remote_cessation_proven") is True


@pytest.mark.parametrize("step", ["init", "renew"])
def test_a_certificate_gets_the_names_that_another_request_saved_right_before_it(tmp_path, monkeypatch, step):
    # An Apply or the end of a join saves new names after the click and before the lock of the save (`init`) or of the
    # certificate (`renew`). The file keeps its time stamp: a cached config would not show the change.
    svc = _svc_webserver_blockers(tmp_path)
    assert svc.webserver_init(dns_sans=["old.lan"], ip_sans=["192.0.2.7"]).ok and svc.config().webserver.dns_sans == ("old.lan",)
    owner, name = (config, "config_lock") if step == "init" else (reslock, "operation_lock")
    real, saves = getattr(owner, name), []

    def lock(*a, **k):
        if not saves:
            saves.append(1)
            toml = tmp_path / "config" / "local.toml"
            then = toml.stat()
            save_webserver_config(svc._paths, dns_sans=["new.lan"], ip_sans=["10.1.0.9"])
            os.utime(toml, ns=(then.st_atime_ns, then.st_mtime_ns))
        return real(*a, **k)
    monkeypatch.setattr(owner, name, lock)
    assert (svc.webserver_init(confirm=True) if step == "init" else svc.webserver_tls_renew()).ok and saves
    saved = load_config(svc._paths).webserver
    assert (saved.dns_sans, saved.ip_sans) == (("new.lan",), ("10.1.0.9",))
    state, names = pki.server_cert_names(svc._paths)
    assert state == "names" and [list(n) for n in names[:2]] == [["new.lan"], ["10.1.0.9"]]


def test_init_recreate_requires_confirmation(tmp_path):
    svc = _svc_webserver_blockers(tmp_path)
    assert svc.webserver_init(dns_sans=["pi.local"]).ok          # fresh PKI: no confirm needed
    assert not svc.webserver_init().ok                           # exists -> destructive -> refuse
    assert svc.webserver_init(confirm=True).ok                   # explicit confirm recreates


def test_gui_expose_uses_typed_phrase(tmp_path, web, csrf):
    # The unified Apply (/webserver/configure) enforces the same typed-phrase ladder the dedicated
    # expose form used to: wrong phrase refuses, 'enable-remote' clears a private range, and a public
    # range (0.0.0.0/0) additionally demands the elevated 'enable-remote-danger'.
    c, svc = _app(web, tmp_path)
    tok = csrf(c)
    c.post("/webserver/configure", data={"_csrf": tok, "bind": "0.0.0.0", "cidrs": "192.168.0.0/24",
                                         "confirm_phrase": "nope"})
    assert svc.config().webserver.remote_exposed is False        # wrong phrase -> not exposed
    c.post("/webserver/configure", data={"_csrf": tok, "bind": "0.0.0.0", "cidrs": "192.168.0.0/24",
                                         "confirm_phrase": "enable-remote"})
    assert svc.config().webserver.remote_exposed is True
    # a public range needs the elevated phrase
    assert svc.webserver_disable_remote().ok
    c.post("/webserver/configure", data={"_csrf": tok, "bind": "0.0.0.0", "cidrs": "0.0.0.0/0",
                                         "confirm_phrase": "enable-remote"})
    assert svc.config().webserver.remote_exposed is False        # normal phrase insufficient
    c.post("/webserver/configure", data={"_csrf": tok, "bind": "0.0.0.0", "cidrs": "0.0.0.0/0",
                                         "confirm_phrase": "enable-remote-danger"})
    assert svc.config().webserver.remote_exposed is True


def test_gui_revoke_requires_typed_label(tmp_path, web, csrf):
    c, svc = _app(web, tmp_path)
    tok = csrf(c)
    assert svc.webserver_init().ok; assert svc.webserver_cert_issue("laptop", "pw").ok
    c.post("/webserver/cert", data={"_csrf": tok, "op": "revoke", "label": "laptop",
                                    "confirm_phrase": "wrong"})
    assert all(x["state"] == "active" for x in pki.list_client_certs(svc._paths)
               if x["label"] == "laptop")                        # not revoked
    c.post("/webserver/cert", data={"_csrf": tok, "op": "revoke", "label": "laptop",
                                    "confirm_phrase": "laptop"})
    assert any(x["state"] == "revoked" for x in pki.list_client_certs(svc._paths)
               if x["label"] == "laptop")


def _refused_config_lock(refusal):
    def _lock(paths, timeout=config.CONFIG_LOCK_TIMEOUT_S):
        raise refusal
    return _lock


_BUSY = "config is busy — a long-running operation holds it; try again shortly"
_RECOVERY = "recovery-required: an unfinished config save (state/config-txn.json) could not be recovered; resolve it first"


@pytest.mark.parametrize("refusal, says", [
    (config.ConfigLockBusy(_BUSY), "config is busy"),
    (config.ConfigRecoveryRequired(_RECOVERY), "recovery-required"),      # a refused lock too: its own text
])
def test_gui_reset_under_a_busy_config_lock_says_busy_and_names_no_file_to_repair(tmp_path, web, csrf, monkeypatch,
                                                                                  refusal, says):
    # An install holds the config lock for its whole run. The refused save is no malformed file: an operator told to
    # "repair or remove" one would delete a good config/local.toml.
    c, _svc_ = _app(web, tmp_path)
    tok = csrf(c)
    monkeypatch.setattr(config, "config_lock", _refused_config_lock(refusal))
    r = c.post("/webserver/reset", data={"_csrf": tok, "confirm_phrase": "reset"})
    text = r.get_data(as_text=True)
    assert r.status_code == 409 and says in text
    assert "malformed" not in text and "remove" not in text


def test_cli_reset_under_a_busy_config_lock_says_busy_and_names_no_file_to_repair(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path)); (tmp_path / "config").mkdir(exist_ok=True)
    monkeypatch.setattr(config, "config_lock", _refused_config_lock(config.ConfigLockBusy(_BUSY)))
    assert main(["webserver", "reset-defaults"]) == 1
    err = capsys.readouterr().err
    assert "config is busy" in err
    assert "malformed" not in err and "remove" not in err


def test_trusted_host_enforced_in_all_modes(tmp_path, web):
    # the trusted-host policy is enforced in EVERY serving mode — including the interactive
    # loopback console (Secure cookies off), not only productive/HTTPS.
    c, _ = _app(web, tmp_path)
    # interactive (Secure cookies off) -> an unknown/rebinding Host is STILL rejected; loopback allowed
    assert c.get("/stacks", headers={"Host": "evil.example"}).status_code == 400
    assert c.get("/stacks", headers={"Host": "127.0.0.1"}).status_code == 200
    # productive HTTPS -> identical policy
    c.application.config["SESSION_COOKIE_SECURE"] = True
    assert c.get("/stacks", headers={"Host": "evil.example"}).status_code == 400
    assert c.get("/stacks", headers={"Host": "127.0.0.1"}).status_code == 200


def _productive(web, tmp_path, **ws):
    """A productive-mode client whose [webserver] config is `ws`."""
    from lhpc.core import config as _config
    if ws:
        _config.save_webserver_config(Paths(runtime_root=tmp_path), **ws)
    c, svc = _app(web, tmp_path)
    svc._invalidate_config()
    c.application.config["SESSION_COOKIE_SECURE"] = True
    return c


def test_exposed_console_accepts_its_lan_ip_as_host(tmp_path, web):
    # THE REPORTED BUG: bind=0.0.0.0 + remote_exposed, empty ip_sans -> every remote request 400'd,
    # because `bind` ("0.0.0.0") is the only IP in the allowlist and no browser ever sends it.
    c = _productive(web, tmp_path, bind="0.0.0.0", remote_exposed=True, allowed_cidrs=["0.0.0.0/0"])
    assert c.get("/stacks", headers={"Host": "192.168.178.66:8443"}).status_code == 200


def test_exposed_console_still_rejects_a_name_so_rebinding_stays_blocked(tmp_path, web):
    # The whole relaxation rests on this: DNS rebinding needs a NAME. Only IP literals are relaxed.
    c = _productive(web, tmp_path, bind="0.0.0.0", remote_exposed=True, allowed_cidrs=["0.0.0.0/0"])
    assert c.get("/stacks", headers={"Host": "evil.example"}).status_code == 400
    assert c.get("/stacks", headers={"Host": "pi.local"}).status_code == 400   # name, not in dns_sans


def test_loopback_only_console_rejects_a_lan_ip_host(tmp_path, web):
    c = _productive(web, tmp_path)                       # remote_exposed defaults to False
    assert c.get("/stacks", headers={"Host": "192.168.178.66"}).status_code == 400


def test_wildcard_bind_is_never_a_valid_host(tmp_path, web):
    c = _productive(web, tmp_path, bind="0.0.0.0")       # bind set, but NOT exposed
    assert c.get("/stacks", headers={"Host": "0.0.0.0"}).status_code == 400


def test_ipv6_loopback_host_is_accepted(tmp_path, web):
    # `[::1]:8443`.split(":")[0] == "[" -> the hardcoded ::1 entry was unreachable before.
    c = _productive(web, tmp_path)
    assert c.get("/stacks", headers={"Host": "[::1]:8443"}).status_code == 200


def test_ipv6_literal_is_accepted_only_while_exposed(tmp_path, web):
    exposed = tmp_path / "exposed"
    loopback = tmp_path / "loopback"
    exposed.mkdir()
    loopback.mkdir()
    c_exposed = _productive(web, exposed, bind="0.0.0.0", remote_exposed=True,
                            allowed_cidrs=["0.0.0.0/0"])
    assert c_exposed.get("/stacks", headers={"Host": "[2001:db8::1]:8443"}).status_code == 200
    c_loopback = _productive(web, loopback)
    assert c_loopback.get("/stacks", headers={"Host": "[2001:db8::1]:8443"}).status_code == 400


def test_ip_sans_match_by_parsed_value_not_string(tmp_path, web):
    # An ip_sans entry of the compressed form must match a request for the expanded form.
    c = _productive(web, tmp_path, ip_sans=["2001:db8::1"])
    assert c.get("/stacks", headers={"Host": "[2001:db8:0:0:0:0:0:1]:8443"}).status_code == 200


def test_rejection_is_plain_text_actionable_and_logged(tmp_path, caplog, web):
    import logging
    c = _productive(web, tmp_path)
    with caplog.at_level(logging.WARNING):
        r = c.get("/stacks", headers={"Host": "evil.example"})
    assert r.status_code == 400
    assert r.mimetype == "text/plain"                    # nothing to inject into
    body = r.get_data(as_text=True)
    assert '"evil.example"' in body                      # names the rejected host
    assert "dns_sans" in body and "ip_sans" in body      # and the fix
    assert "<" not in body
    # the FULL diagnostic (raw header, allowlist, exposure) lands in the log, not the response
    rec = [r for r in caplog.records if "trusted-host: rejected Host" in r.message]
    assert rec and "127.0.0.1" not in body               # allowlist is not enumerated to the client


def test_host_echo_can_never_reflect_markup():
    # Werkzeug already blanks a Host containing illegal characters, so `<` cannot reach the body via
    # a real request. `_host_echo` is the belt to that braces — assert it directly.
    from lhpc.adapters.web.app import _host_echo
    assert _host_echo("<script>alert(1)</script>") == "scriptalert1script"
    assert "<" not in _host_echo("<b>")
    assert _host_echo("!!!") == "(unprintable)"
    assert _host_echo("pi.local") == "pi.local"
    assert len(_host_echo("a" * 500)) <= 80


def test_illegal_host_header_is_safe_200_or_400(tmp_path, web):
    # An unparseable Host must be SAFE either way and must never 500. Werkzeug's behaviour varies across
    # 3.1.x: 3.1.7 fail-closes by RAISING SecurityError (a BadRequest, .code == 400) from the test client;
    # 3.1.8 blanks request.host to "" -> 200. Both are fine — nothing downstream trusts a Host claim, and a
    # raised 400 is the same fail-closed outcome as a returned 400. (A fresh install resolves the newest
    # Werkzeug flask allows, so this is 200 in practice; the pinned floor werkzeug>=3.1 also covers 3.1.7.)
    from werkzeug.exceptions import HTTPException
    c = _productive(web, tmp_path)
    try:
        r = c.get("/stacks", headers={"Host": "a<b.com"})
    except HTTPException as exc:                  # 3.1.7 raises SecurityError(code=400) instead of returning it
        assert exc.code == 400, f"illegal Host raised a non-400 HTTP error: {exc!r}"
        return
    except Exception as exc:                      # anything else (e.g. a 500-class crash) is a real failure
        raise AssertionError(f"illegal Host raised a non-HTTP error: {exc!r}") from exc
    assert r.status_code in (200, 400)            # 200 = blanked, 400 = fail-closed; never 500


def test_webserver_modules_and_page_present_from_installed_package(tmp_path, web):
    # The exact 59f00de defect: these modules/template were referenced but missing. Importing
    # them + rendering the page proves they ship.
    import importlib
    importlib.import_module("lhpc.core.webserver")
    importlib.import_module("lhpc.core.pki")
    c, _ = _app(web, tmp_path)
    assert c.get("/stacks").status_code == 200   # template renders


def test_no_key_or_passphrase_leak_in_status_or_evidence(tmp_path):
    import json
    svc = _svc_webserver_blockers(tmp_path)
    assert svc.webserver_init(dns_sans=["pi.local"]).ok
    assert svc.webserver_cert_issue("laptop", "sup3r-secret-pass").ok
    blob = json.dumps(svc.webserver_monitor().data)
    assert "BEGIN" not in blob and "PRIVATE KEY" not in blob and "sup3r-secret-pass" not in blob
    assert not svc.webserver_verify().ok    # no nginx here; the evidence file is still written
    ev = (tmp_path / "state" / "webserver.json").read_text()
    assert "BEGIN" not in ev and "PRIVATE KEY" not in ev and "sup3r-secret-pass" not in ev


def _env(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    (tmp_path / "config").mkdir(exist_ok=True)


def test_cli_cert_list_empty(monkeypatch, tmp_path, capsys):
    _env(monkeypatch, tmp_path)
    assert main(["webserver", "cert", "list"]) == 0
    assert "no client certificates" in capsys.readouterr().out


def test_cli_init_status_issue_flow(monkeypatch, tmp_path, capsys):
    _env(monkeypatch, tmp_path)
    assert main(["webserver", "init", "--dns", "pi.local"]) == 0
    assert main(["webserver", "status"]) == 0
    out = capsys.readouterr().out
    assert "remote_exposed False" in out
    # The exposure-status line now reflects the REAL listener (live /proc): "disabled — loopback only"
    # when nothing is bound off-loopback, or "disabled, but the listener … is
    # still exposed" on a machine that happens to have :8443 bound. Both share this stable prefix.
    assert "Remote exposure is disabled" in out
    # issue prints a one-time passphrase, never persisted
    assert main(["webserver", "cert", "issue", "laptop"]) == 0
    out = capsys.readouterr().out
    assert "ONE-TIME bundle passphrase" in out
    assert main(["webserver", "cert", "list"]) == 0
    assert "laptop" in capsys.readouterr().out


def test_cli_webserver_logs(monkeypatch, tmp_path, capsys):
    _env(monkeypatch, tmp_path)
    logs = tmp_path / "logs"; logs.mkdir(exist_ok=True)
    (logs / "nginx-error.log").write_text("E-line [emerg]\n")
    (logs / "nginx-access.log").write_text("A-line GET /\n")
    assert main(["webserver", "logs"]) == 0
    out = capsys.readouterr().out
    assert "nginx-error.log" in out and "E-line [emerg]" in out
    assert main(["webserver", "logs", "--access"]) == 0
    out = capsys.readouterr().out
    assert "nginx-access.log" in out and "A-line GET /" in out


def test_cli_expose_requires_confirmation(monkeypatch, tmp_path, capsys):
    _env(monkeypatch, tmp_path)
    # no phrase -> refused (non-zero); nothing persisted as exposed
    assert main(["webserver", "expose", "--cidr", "192.168.0.0/24"]) == 1
    assert main(["webserver", "status"]) == 0
    assert "remote_exposed False" in capsys.readouterr().out
    # public route with only the normal phrase -> refused (needs the danger phrase)
    assert main(["webserver", "expose", "--cidr", "0.0.0.0/0",
                 "--confirm-phrase", "enable-remote"]) == 1
    # normal LAN range with the typed phrase -> enabled
    assert main(["webserver", "expose", "--cidr", "192.168.0.0/24",
                 "--confirm-phrase", "enable-remote"]) == 0
    assert main(["webserver", "status"]) == 0
    assert "remote_exposed True" in capsys.readouterr().out


def test_cli_configure_validation(monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path)
    assert main(["webserver", "configure", "--access-mode", "auth-everywhere"]) == 0


def test_cli_cert_export_safe_by_default(monkeypatch, tmp_path, capsys):
    _env(monkeypatch, tmp_path)
    assert main(["webserver", "init", "--dns", "pi.local"]) == 0
    assert main(["webserver", "cert", "issue", "laptop"]) == 0
    capsys.readouterr()
    dest = tmp_path / "out" / "laptop.p12"
    dest.parent.mkdir()
    # write once -> file at 0600, and stdout carries NO bundle bytes / passphrase
    assert main(["webserver", "cert", "export", "laptop", str(dest)]) == 0
    out = capsys.readouterr().out
    assert dest.exists() and (dest.stat().st_mode & 0o777) == 0o600
    assert "bytes to" in out and "PRIVATE KEY" not in out and "passphrase" not in out.lower()
    body = dest.read_bytes()
    # refuse to overwrite without --force; the original file is untouched
    assert main(["webserver", "cert", "export", "laptop", str(dest)]) == 1
    assert "refusing to overwrite" in capsys.readouterr().out
    assert dest.read_bytes() == body
    # --force overwrites
    assert main(["webserver", "cert", "export", "laptop", str(dest), "--force"]) == 0
    assert (dest.stat().st_mode & 0o777) == 0o600


def test_cli_cert_export_missing_bundle(monkeypatch, tmp_path, capsys):
    _env(monkeypatch, tmp_path)
    assert main(["webserver", "init", "--dns", "pi.local"]) == 0
    capsys.readouterr()
    assert main(["webserver", "cert", "export", "ghost", str(tmp_path / "x.p12")]) == 1
    assert "no export bundle" in capsys.readouterr().out


def test_cli_proxy_confirmation_parity(monkeypatch, tmp_path, capsys):
    # A stack web-UI proxy must keep the web UI's confirmation semantics: an exposure-increasing
    # mode without the phrase is refused; the elevated case needs the danger phrase.
    _env(monkeypatch, tmp_path)
    # lan exposure without a phrase -> refused (no write)
    assert main(["webserver", "proxy", "meshcom@r1", "--mode", "lan", "--port", "8090",
                 "--cidr", "192.168.0.0/24"]) == 1
    capsys.readouterr()
    # lan with the normal phrase -> saved
    assert main(["webserver", "proxy", "meshcom@r1", "--mode", "lan", "--port", "8090",
                 "--cidr", "192.168.0.0/24", "--confirm-phrase", "enable-remote"]) == 0
    # public default route with only the normal phrase -> refused (needs danger)
    assert main(["webserver", "proxy", "meshcom@r1", "--mode", "public", "--port", "8090",
                 "--cidr", "0.0.0.0/0", "--confirm-phrase", "enable-remote"]) == 1
    # with the danger phrase -> saved
    assert main(["webserver", "proxy", "meshcom@r1", "--mode", "public", "--port", "8090",
                 "--cidr", "0.0.0.0/0", "--confirm-phrase", "enable-remote-danger"]) == 0


def test_cli_proxy_rejects_bad_enum(monkeypatch, tmp_path):
    import pytest
    _env(monkeypatch, tmp_path)
    for bad in (["--mode", "remote"], ["--scheme", "ftp"], ["--access-mode", "nope"]):
        with pytest.raises(SystemExit):                       # argparse choices= -> exit 2
            main(["webserver", "proxy", "meshcom@r1", *bad])


def _paths(tmp_path: Path) -> Paths:
    return Paths(runtime_root=tmp_path)


def _write_local(tmp_path: Path, body: str) -> None:
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config" / "local.toml").write_text(body)


def test_webserver_defaults(tmp_path):
    ws = load_config(_paths(tmp_path)).webserver
    assert ws.bind == "127.0.0.1" and ws.port == 8443
    assert ws.access_mode == "local-open-remote-auth"
    assert ws.remote_exposed is False
    assert ws.allowed_cidrs == () and ws.dns_sans == () and ws.ip_sans == ()
    assert ws.server_cert_days == 825 and ws.client_cert_days == 825


@pytest.mark.parametrize("lists", [
    'allowed_cidrs = "192.168.0.5/24, 10.0.0.0/8, 192.168.0.9/24"\n'  # host bits + dup net
    'dns_sans = "pi.local, lhpc.example"\nip_sans = "192.168.0.10"\n',
    'allowed_cidrs = ["192.168.0.5/24", " 10.0.0.0/8 ", "192.168.0.9/24"]\n'
    'dns_sans = ["pi.local", "", "lhpc.example"]\nip_sans = ["192.168.0.10"]\n'], ids=["text", "TOML lists"])
def test_webserver_overrides_and_list_parsing(tmp_path, lists):
    _write_local(
        tmp_path,
        '[webserver]\n'
        'bind = "0.0.0.0"\nport = 9443\n'
        'access_mode = "auth-everywhere"\nremote_exposed = true\n' + lists,
    )
    cfg = load_config(_paths(tmp_path))
    ws = cfg.webserver
    assert cfg.diagnostics == []
    assert ws.bind == "0.0.0.0" and ws.port == 9443
    assert ws.access_mode == "auth-everywhere" and ws.remote_exposed is True
    # normalized to network form + de-duplicated (both 192.168.0.x/24 collapse to one)
    assert ws.allowed_cidrs == ("192.168.0.0/24", "10.0.0.0/8")
    assert ws.dns_sans == ("pi.local", "lhpc.example")
    assert ws.ip_sans == ("192.168.0.10",)


@pytest.mark.parametrize("lists, dropped", [
    ('allowed_cidrs = "not-a-cidr, fd00::/8, 192.168.1.0/24"\n'       # bad + IPv6 dropped; good kept
     'dns_sans = "two words, pi.local"\nip_sans = "0.0.0.0, 10.1.2.3"\n', 4),    # 0.0.0.0 dropped
    ('allowed_cidrs = [0, true, "192.168.2.0/24, 0.0.0.0/0", ["10.0.0.0/8"], {net = "10.0.0.0/8"}, "fd00::/8",\n'
     '"192.168.1.0/24"]\ndns_sans = [true, 5, 2026-01-01, "pi.local"]\nip_sans = [0, 167838211, "0.0.0.0", "10.1.2.3",\n'
     '"fe80::1%a,10.0.0.5"]\n', 13)],
    ids=["text", "TOML lists"])
def test_webserver_malformed_is_diagnostic_not_crash(tmp_path, lists, dropped):
    _write_local(
        tmp_path,
        '[webserver]\nport = 70000\naccess_mode = "bogus"\nremote_exposed = "yes"\n' + lists,
    )
    cfg = load_config(_paths(tmp_path))
    ws = cfg.webserver
    assert ws.port == 8443                                # bad port -> default
    assert ws.access_mode == "local-open-remote-auth"    # unknown -> default
    assert ws.remote_exposed is False                    # non-bool -> false
    assert ws.allowed_cidrs == ("192.168.1.0/24",)       # only the valid IPv4 CIDR survived
    assert ws.dns_sans == ("pi.local",) and ws.ip_sans == ("10.1.2.3",)
    assert sum(d.startswith("dropped invalid webserver.") for d in cfg.diagnostics) == dropped    # each one is named


def test_webserver_non_table_section_uses_defaults(tmp_path):
    _write_local(tmp_path, 'webserver = "oops"\n')
    cfg = load_config(_paths(tmp_path))
    assert cfg.webserver == WebserverConfig()
    assert any("webserver" in d for d in cfg.diagnostics)


def test_cidr_validator_normalizes_and_rejects():
    assert validators.cidr("192.168.0.5/24") == "192.168.0.0/24"   # host bits masked away
    assert validators.cidr("0.0.0.0/0") == "0.0.0.0/0"             # syntactically valid (danger gated elsewhere)
    for bad in ("192.168.0.1", "", "1.2.3.4/33", "999.1.1.1/24", "10.0.0.0/8; rm -rf", "x/24"):
        with pytest.raises(validators.ValidationError):
            validators.cidr(bad)
    with pytest.raises(validators.ValidationError):
        validators.cidr("fd00::/8")                                # IPv6 rejected for remote use
    assert validators.cidr("fd00::/8", allow_ipv6=True) == "fd00::/8"


def test_save_webserver_roundtrip(tmp_path):
    paths = _paths(tmp_path)
    save_webserver_config(
        paths, bind="0.0.0.0", port=9443, access_mode="auth-everywhere",
        remote_exposed=True, allowed_cidrs=["192.168.0.0/24"], dns_sans=["pi.local"],
        ip_sans=["192.168.0.10"], server_cert_days=90,
    )
    ws = load_config(paths).webserver
    assert ws.bind == "0.0.0.0" and ws.port == 9443
    assert ws.access_mode == "auth-everywhere" and ws.remote_exposed is True
    assert ws.allowed_cidrs == ("192.168.0.0/24",)
    assert ws.dns_sans == ("pi.local",) and ws.ip_sans == ("192.168.0.10",)
    assert ws.server_cert_days == 90 and ws.client_cert_days == 825  # untouched key keeps default


def test_save_webserver_fail_closed(tmp_path):
    paths = _paths(tmp_path)
    with pytest.raises(validators.ValidationError):
        save_webserver_config(paths, allowed_cidrs=["nonsense"])
    with pytest.raises(ConfigError):
        save_webserver_config(paths, access_mode="bogus")
    for bad in ("0.0.0.0", "fe80::1%a,10.0.0.5"):               # saved, the second would read as two addresses
        with pytest.raises(ConfigError):
            save_webserver_config(paths, ip_sans=[bad])
    with pytest.raises(validators.ValidationError):
        save_webserver_config(paths, allowed_cidrs=["fd00::/8"])   # IPv6 remote refused at save
    # nothing was persisted -> effective load still equals defaults
    assert load_config(paths).webserver == WebserverConfig()


def _svc_webserver_corrections(tmp_path, fake=None):
    return ControllerService(system=(fake or FakeSystem()).system,
                             paths=Paths(runtime_root=tmp_path))


def _staged_webserver_corrections(paths):
    return str(paths.under(*webserver.NGINX_CONF_STAGED))


def _live(tmp_path):
    return tmp_path / "config" / "nginx" / "lhpc.conf"


def test_apply_invalid_config_leaves_live_intact(tmp_path):
    svc0 = _svc_webserver_corrections(tmp_path); assert svc0.webserver_init(dns_sans=["pi.local"]).ok
    paths = svc0._paths
    runtime_fs.mkdir(paths, "config", "nginx")
    runtime_fs.atomic_write(paths, paths.under(*webserver.NGINX_CONF), "SENTINEL-LIVE\n", 0o644)
    fake = FakeSystem(commands={("nginx", "-v"): CR(0, "", ""),
                                ("nginx", "-t", "-c", _staged_webserver_corrections(paths)): CR(1, "", "emerg: bad")})
    svc = ControllerService(system=fake.system, paths=paths)
    r = svc.webserver_apply()
    assert not r.ok and "remains active" in r.summary
    assert _live(tmp_path).read_text() == "SENTINEL-LIVE\n"          # untouched


def test_apply_valid_promotes_staged(tmp_path):
    svc0 = _svc_webserver_corrections(tmp_path); assert svc0.webserver_init(dns_sans=["pi.local"]).ok
    paths = svc0._paths
    runtime_fs.mkdir(paths, "state", "run")
    runtime_fs.write_marker(paths, paths.under(*webserver.NGINX_PID), str(os.getpid()))
    live = str(paths.under(*webserver.NGINX_CONF))
    fake = FakeSystem(commands={("nginx", "-v"): CR(0, "", ""),
                                ("nginx", "-t", "-c", _staged_webserver_corrections(paths)): CR(0, "", "ok"),
                                ("nginx", "-s", "reload", "-c", live): CR(0, "", "")},
                      listeners=[Listener("ipv4", "127.0.0.1", 8443, 1)])
    svc = ControllerService(system=fake.system, paths=paths)
    assert svc.webserver_apply().ok
    assert _live(tmp_path).exists() and "server unix:" in _live(tmp_path).read_text()


def test_verify_does_not_touch_live_config(tmp_path):
    svc0 = _svc_webserver_corrections(tmp_path); assert svc0.webserver_init(dns_sans=["pi.local"]).ok
    paths = svc0._paths
    runtime_fs.mkdir(paths, "config", "nginx")
    runtime_fs.atomic_write(paths, paths.under(*webserver.NGINX_CONF), "SENTINEL\n", 0o644)
    fake = FakeSystem(commands={("nginx", "-v"): CR(0, "", ""),
                                ("nginx", "-t", "-c", _staged_webserver_corrections(paths)): CR(0, "", "ok")})
    r = ControllerService(system=fake.system, paths=paths).webserver_verify()
    assert r.data["checks"]["nginx_config_valid"] == "ok"   # the staged config really was validated
    assert _live(tmp_path).read_text() == "SENTINEL\n"


def test_init_persists_sans_for_trusted_host_and_renew(tmp_path, web):
    svc = _svc_webserver_corrections(tmp_path)
    assert svc.webserver_init(dns_sans=["pi.local"], ip_sans=["192.168.0.10"]).ok
    cfg = svc.config().webserver
    assert cfg.dns_sans == ("pi.local",) and cfg.ip_sans == ("192.168.0.10",)
    # tls-renew uses the saved SANs (no empty-SAN failure)
    assert ControllerService(system=FakeSystem().system, paths=svc._paths).webserver_tls_renew().ok
    # productive trusted-host accepts the SANs
    c = web(service_factory=lambda: ControllerService(system=FakeSystem().system, paths=svc._paths))
    c.application.config["SESSION_COOKIE_SECURE"] = True
    assert c.get("/stacks", headers={"Host": "pi.local"}).status_code == 200
    assert c.get("/stacks", headers={"Host": "192.168.0.10"}).status_code == 200


def test_revoke_crl_failure_keeps_cert_active(tmp_path, monkeypatch):
    svc = _svc_webserver_corrections(tmp_path); assert svc.webserver_init().ok; assert svc.webserver_cert_issue("laptop", "pw").ok
    monkeypatch.setattr(pki, "_build_and_write_crl",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    r = svc.webserver_cert_revoke("laptop")
    assert not r.ok and "ACTIVE" in r.summary                       # not falsely revoked
    assert all(c["state"] == "active" for c in pki.list_client_certs(svc._paths)
               if c["label"] == "laptop")


def test_revoke_index_save_failure_is_pending_not_active(tmp_path, monkeypatch):
    # Correction B: CRL written but inventory commit fails -> 'revocation-pending', not active.
    svc = _svc_webserver_corrections(tmp_path); assert svc.webserver_init().ok; assert svc.webserver_cert_issue("laptop", "pw").ok
    monkeypatch.setattr(pki, "_save_index",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    r = svc.webserver_cert_revoke("laptop")
    assert not r.ok and "REVOCATION-PENDING" in r.summary
    states = {c["state"] for c in pki.list_client_certs(svc._paths) if c["label"] == "laptop"}
    assert states == {"revocation-pending"}                          # never ordinary active/revoked
    assert (tmp_path / "config/tls/client-ca/crl.pem").exists()      # CRL was written


def _revoke_serial_in_crl_only(paths):
    """Write a CRL that revokes 'laptop' WITHOUT committing the inventory or a pending marker,
    returning the serial. Mimics: CRL write succeeded, inventory commit + marker both lost."""
    import copy
    idx = pki._load_index(paths)
    cand = copy.deepcopy(idx)
    cand["crl_number"] = int(cand.get("crl_number", 0)) + 1
    hit = next(e for e in cand["certs"] if e.get("label") == "laptop" and e.get("state") == "active")
    hit["state"] = "revoked"
    pki._build_and_write_crl(paths, cand)          # CRL now revokes the serial; index untouched
    return hit["serial"]


def test_revoke_pending_marker_and_index_both_fail_still_pending(tmp_path, monkeypatch):
    # Worst case: CRL written, but BOTH the inventory commit and the pending-marker write fail.
    # The CRL is authoritative -> the cert is still surfaced as revocation-pending, never active.
    svc = _svc_webserver_corrections(tmp_path); assert svc.webserver_init().ok; assert svc.webserver_cert_issue("laptop", "pw").ok
    monkeypatch.setattr(pki, "_save_index",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    monkeypatch.setattr(pki, "_add_pending",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("marker write failed")))
    r = svc.webserver_cert_revoke("laptop")
    assert not r.ok and "REVOCATION-PENDING" in r.summary          # truthful even when marker fails
    p = svc._paths
    assert not (tmp_path / "config/tls/client-ca/revocation-pending.json").exists()   # marker absent
    assert (tmp_path / "config/tls/client-ca/crl.pem").exists()                       # CRL written
    states = {c["state"] for c in pki.list_client_certs(p) if c["label"] == "laptop"}
    assert states == {"revocation-pending"}                        # never ordinary active/revoked


def test_crl_is_truth_source_when_pending_marker_missing_or_malformed(tmp_path):
    svc = _svc_webserver_corrections(tmp_path); assert svc.webserver_init().ok; assert svc.webserver_cert_issue("laptop", "pw").ok
    p = svc._paths
    serial = _revoke_serial_in_crl_only(p)         # CRL revokes serial; inventory still 'active'
    marker = tmp_path / "config/tls/client-ca/revocation-pending.json"
    assert not marker.exists()                     # missing marker
    states = {c["state"] for c in pki.list_client_certs(p) if c["label"] == "laptop"}
    assert states == {"revocation-pending"}        # CRL alone drives the truthful state
    # malformed marker: still pending (CRL wins; malformed marker tolerated as no-evidence)
    marker.write_text("}{ not json")
    states = {c["state"] for c in pki.list_client_certs(p) if c["label"] == "laptop"}
    assert states == {"revocation-pending"}
    # the raw inventory on disk was never mutated -> the CRL is genuinely the overlay source
    assert any(c["state"] == "active" and c["serial"] == serial
               for c in pki._load_index(p)["certs"])


def test_active_cert_not_in_crl_stays_active(tmp_path):
    # A cert whose serial is NOT in the CRL must remain ordinary active (no false positives).
    svc = _svc_webserver_corrections(tmp_path); assert svc.webserver_init().ok
    assert svc.webserver_cert_issue("keep", "pw").ok; assert svc.webserver_cert_issue("gone", "pw").ok
    p = svc._paths
    assert svc.webserver_cert_revoke("gone").ok     # clean revoke -> committed
    by_label = {c["label"]: c["state"] for c in pki.list_client_certs(p)}
    assert by_label["keep"] == "active"             # not in CRL -> untouched
    assert by_label["gone"] == "revoked"            # committed revoked stays revoked


def test_committed_revoked_stays_revoked(tmp_path):
    svc = _svc_webserver_corrections(tmp_path); assert svc.webserver_init().ok; assert svc.webserver_cert_issue("laptop", "pw").ok
    p = svc._paths
    assert svc.webserver_cert_revoke("laptop").ok
    states = {c["state"] for c in pki.list_client_certs(p) if c["label"] == "laptop"}
    assert states == {"revoked"}                    # never downgraded to pending by the CRL overlay


def test_init_fails_closed_on_san_persist_failure(tmp_path, monkeypatch):
    from lhpc.core import config as cfgmod
    svc = _svc_webserver_corrections(tmp_path)
    monkeypatch.setattr(cfgmod, "save_webserver_config",
                        lambda *a, **k: (_ for _ in ()).throw(cfgmod.ConfigError("save failed")))
    r = svc.webserver_init(dns_sans=["pi.local"], ip_sans=["192.168.0.10"])
    assert not r.ok and "no PKI was created" in r.summary            # failed, no success message
    st = pki.pki_status(svc._paths)
    assert not st["server_ca"]["present"] and not st["client_ca"]["present"]
    assert not st["server_cert"]["present"]                          # nothing created/replaced


def test_cli_revoke_requires_confirm_label(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path)); (tmp_path / "config").mkdir(exist_ok=True)
    assert main(["webserver", "init"]) == 0
    assert main(["webserver", "cert", "issue", "laptop"]) == 0
    capsys.readouterr()
    assert main(["webserver", "cert", "revoke", "laptop"]) == 1     # no --confirm-label -> refused
    p = Paths(runtime_root=tmp_path)
    assert all(c["state"] == "active" for c in pki.list_client_certs(p) if c["label"] == "laptop")
    assert main(["webserver", "cert", "revoke", "laptop", "--confirm-label", "laptop"]) == 0
    assert any(c["state"] == "revoked" for c in pki.list_client_certs(p) if c["label"] == "laptop")


def test_start_service_refuses_from_managed_unit(monkeypatch, tmp_path):
    monkeypatch.setenv("INVOCATION_ID", "managed")
    r = _svc_webserver_corrections(tmp_path).webserver_start_service()
    assert not r.ok and "managed unit" in r.summary


def test_start_service_prereqs(monkeypatch, tmp_path):
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    r = _svc_webserver_corrections(tmp_path).webserver_start_service()          # no nginx (FakeSystem) -> refused
    assert not r.ok and "nginx is not installed" in r.summary


def test_start_service_refuses_a_port_another_program_listens_on(monkeypatch, tmp_path):
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    svc0 = _svc_webserver_corrections(tmp_path); assert svc0.webserver_init(dns_sans=["pi.local"]).ok
    paths = svc0._paths
    fake = FakeSystem(commands={
        ("nginx", "-v"): CR(0, "", ""),
        ("nginx", "-t", "-c", _staged_webserver_corrections(paths)): CR(0, "", "ok"),
        ("systemctl", "--user", "enable", "--now", "lhpc-nginx.service"): CR(0, "", ""),
    }, listeners=[Listener(family="ipv4", ip="0.0.0.0", port=8443, inode=1)], owners={1: _OTHER_PID})
    r = ControllerService(system=fake.system, paths=paths).webserver_start_service()
    assert not r.ok and "8443" in r.summary and "in use by another program" in r.summary
    assert ["systemctl", "--user", "enable", "--now", "lhpc-nginx.service"] not in fake.calls
    assert not _live(tmp_path).exists()                    # nothing promoted


def test_start_service_enables_and_starts(monkeypatch, tmp_path):
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    svc0 = _svc_webserver_corrections(tmp_path); assert svc0.webserver_init(dns_sans=["pi.local"]).ok
    paths = svc0._paths
    fake = nginx_fixture.NotStarted(commands={
        ("nginx", "-v"): CR(0, "", ""),
        ("nginx", "-t", "-c", _staged_webserver_corrections(paths)): CR(0, "", "ok"),
        ("systemctl", "--user", "enable", "--now", "lhpc-nginx.service"): CR(0, "", ""),
    }, listeners=[Listener(family="ipv4", ip="127.0.0.1", port=8443, inode=1)])
    svc = ControllerService(system=fake.system, paths=paths)
    r = svc.webserver_start_service()
    assert r.ok and "https://" in r.summary
    assert ["systemctl", "--user", "enable", "--now", "lhpc-nginx.service"] in fake.calls
    assert _live(tmp_path).exists()                        # config promoted
    assert (tmp_path / "state" / "run" / "nginx").is_dir()  # rootless temp-path parent created
    assert (tmp_path / "logs").is_dir()                     # nginx error/access log parent


@pytest.mark.parametrize("result, says", [
    (CR(1, "", "Created symlink 'x' -> 'y'.\nJob for lhpc-nginx.service failed."), "systemctl rc 1"),
    (CR(124, "", "Created symlink 'x' -> 'y'.", timed_out=True), "timed out after 120 s"),
])
def test_a_failed_start_says_how_systemctl_failed(monkeypatch, tmp_path, result, says):
    # T-LB3: a slow guest's start ran past its bound and the message showed only enable's
    # "Created symlink" line, so a timeout read like a unit failure. The summary now names it.
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    svc0 = _svc_webserver_corrections(tmp_path); assert svc0.webserver_init(dns_sans=["pi.local"]).ok
    paths = svc0._paths
    fake = FakeSystem(commands={
        ("nginx", "-v"): CR(0, "", ""),
        ("nginx", "-t", "-c", _staged_webserver_corrections(paths)): CR(0, "", "ok"),
        ("systemctl", "--user", "enable", "--now", "lhpc-nginx.service"): result,
    })
    r = ControllerService(system=fake.system, paths=paths).webserver_start_service()
    assert not r.ok
    assert "could not enable/start lhpc-nginx.service" in r.summary and says in r.summary


@pytest.mark.parametrize("site", ["start-service enable --now", "restart"])
def test_starting_lhpc_nginx_is_bounded_generously(monkeypatch, tmp_path, site):
    # T-LB4: the unit's ExecStartPre runs `nginx -t` and `lhpc webserver --firewall-boot-gate`; on a
    # slow guest the start took longer than the 20 s bound and succeeded behind it. A bound is an
    # upper limit against a frozen run, not a speed check: every start/restart of the unit gets 120 s.
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    svc0 = _svc_webserver_corrections(tmp_path); assert svc0.webserver_init(dns_sans=["pi.local"]).ok
    paths = svc0._paths
    argv = (["systemctl", "--user", "enable", "--now", "lhpc-nginx.service"] if site != "restart"
            else ["systemctl", "--user", "restart", "lhpc-nginx.service"])
    fake = nginx_fixture.NotStarted(commands={
        ("nginx", "-v"): CR(0, "", ""),
        ("nginx", "-t", "-c", _staged_webserver_corrections(paths)): CR(0, "", "ok"),
        tuple(argv): CR(0, "", ""),
    }, listeners=[Listener(family="ipv4", ip="127.0.0.1", port=8443, inode=1)])
    seen, run = {}, fake.run
    monkeypatch.setattr(fake, "run", lambda a, timeout, *x, **k: (seen.setdefault(tuple(a), timeout), run(a, timeout, *x, **k))[1])
    if site == "restart":
        assert webserver.restart(fake.system, paths)[0] == "restarted"
    else:
        assert ControllerService(system=fake.system, paths=paths).webserver_start_service().ok
        assert _live(tmp_path).read_text() == Path(_staged_webserver_corrections(paths)).read_text() != ""    # as checked
    assert seen[tuple(argv)] == 120.0


def test_evidence_absent_and_roundtrip(tmp_path):
    paths = _paths(tmp_path)
    assert webserver.read_evidence(paths) == {}
    webserver.write_evidence(paths, {"checked_at": "T", "effective": {"remote_listener": True}})
    ev = webserver.read_evidence(paths)
    assert ev["effective"]["remote_listener"] is True and ev["schema"] == webserver.EVIDENCE_SCHEMA


def test_evidence_malformed_is_empty(tmp_path):
    paths = _paths(tmp_path)
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "webserver.json").write_text("{ not json")
    assert webserver.read_evidence(paths) == {}


def test_monitor_reports_local_ip(tmp_path):
    view = webserver.monitor_view(_paths(tmp_path), WebserverConfig())
    assert "local_ip" in view
    ip = view["local_ip"]
    assert isinstance(ip, str) and not (ip and ipaddress.ip_address(ip).is_loopback)   # '' or a real LAN IPv4, never loopback


def test_local_ip_is_failsoft_string():
    ip = webserver.local_ip()
    assert isinstance(ip, str)                                  # never raises; '' when undeterminable


def test_monitor_never_infers_active_from_desired(tmp_path):
    paths = _paths(tmp_path)
    cfg = WebserverConfig(bind="0.0.0.0", remote_exposed=True, allowed_cidrs=("192.168.0.0/24",))
    view = webserver.monitor_view(paths, cfg)             # no evidence, no live scope
    assert view["desired"]["remote_exposed"] is True
    assert view["effective"] == {}                        # unknown, NOT inferred active
    # No proof of a listener (scope None) -> the honest 'absent' branch, prompting an activation step.
    assert any("no listener is confirmed" in w["text"] and w["level"] == "warn"
               for w in view["warnings"])


def test_monitor_no_auth_remote_has_persistent_danger_warning(tmp_path):
    paths = _paths(tmp_path)
    cfg = WebserverConfig(bind="0.0.0.0", remote_exposed=True,
                          allowed_cidrs=("192.168.0.0/24",), access_mode="no-auth")
    warns = webserver.monitor_view(paths, cfg)["warnings"]
    assert any(w["level"] == "danger" and "without client authentication" in w["text"]
               for w in warns)


def _exposed_cfg():
    return WebserverConfig(bind="0.0.0.0", remote_exposed=True, allowed_cidrs=("192.168.0.0/24",))


def test_monitor_live_scope_exposed_shows_active_and_no_false_warning(tmp_path):
    # The reported bug: a working, exposed console must NOT warn "not active" / "unproven".
    view = webserver.monitor_view(_paths(tmp_path), _exposed_cfg(), live_listener_scope="exposed",
                                  applied_console=webserver.applied_snapshot_of(_exposed_cfg())["console"])
    texts = [w["text"] for w in view["warnings"]]
    assert any(w["level"] == "ok" and "Remote listener active on 0.0.0.0:8443" in w["text"]
               for w in view["warnings"])
    assert not any("not active" in t or "unproven" in t or "loopback-only" in t
                   or "no listener is confirmed" in t for t in texts)
    assert view["effective"]["remote_listener"] is True
    assert view["effective"]["listener_scope"] == "exposed"


def test_monitor_live_scope_loopback_prompts_apply(tmp_path):
    view = webserver.monitor_view(_paths(tmp_path), _exposed_cfg(), live_listener_scope="loopback")
    assert any(w["level"] == "warn" and "loopback-only" in w["text"] and "Apply" in w["text"]
               for w in view["warnings"])
    assert view["effective"]["remote_listener"] is False


def test_monitor_live_scope_absent_prompts_start_service(tmp_path):
    # 'absent' is distinct from 'loopback' — a bool would have mislabelled a not-running nginx.
    view = webserver.monitor_view(_paths(tmp_path), _exposed_cfg(), live_listener_scope="absent")
    assert any(w["level"] == "warn" and "no listener is confirmed" in w["text"]
               and "start-service" in w["text"] for w in view["warnings"])
    assert not any("loopback-only" in w["text"] for w in view["warnings"])


def test_monitor_not_exposed_is_a_single_disabled_info(tmp_path):
    view = webserver.monitor_view(_paths(tmp_path), WebserverConfig(),  # loopback default
                                  live_listener_scope="loopback")
    exposure = [w for w in view["warnings"] if "exposure" in w["text"] or "listener" in w["text"]]
    assert exposure == [{"level": "info",
                         "text": "Remote exposure is disabled — listening on loopback only."}]


def test_monitor_desired_disabled_but_live_listener_exposed_warns(tmp_path):
    # `webserver_disable_remote` writes intent only (no reload). If the old nginx still binds
    # 0.0.0.0, the panel must NOT say "disabled — loopback only" — that is what is actually reachable.
    cfg = WebserverConfig(remote_exposed=False)     # desired disabled…
    view = webserver.monitor_view(_paths(tmp_path), cfg, live_listener_scope="exposed")  # …live exposed
    assert any(w["level"] == "warn" and "disabled" in w["text"] and "still exposed" in w["text"]
               and "run Apply" in w["text"] for w in view["warnings"])
    assert not any("loopback only" in w["text"] for w in view["warnings"])
    assert view["effective"]["remote_listener"] is True     # honest about what is reachable


def test_monitor_falls_back_to_cached_scope_without_a_live_arg(tmp_path):
    paths = _paths(tmp_path)
    webserver.write_evidence(paths, {"checked_at": "T",
                                     "effective": {"remote_listener": True,
                                                   "listener_scope": "exposed"}})
    view = webserver.monitor_view(paths, _exposed_cfg(),     # no live arg -> use cached scope
                                  applied_console=webserver.applied_snapshot_of(_exposed_cfg())["console"])
    assert any(w["level"] == "ok" and "Remote listener active" in w["text"] for w in view["warnings"])


def _sys_listen(*listeners, nginx=True, nginx_t_ok=True, conf_path=""):
    cmds = {}
    if nginx:
        cmds[("nginx", "-v")] = CommandResult(0, "", "nginx version: nginx/1.24")
        if conf_path:
            cmds[("nginx", "-t", "-c", conf_path)] = CommandResult(
                0 if nginx_t_ok else 1, "", "ok" if nginx_t_ok else "emerg")
    return FakeSystem(commands=cmds, listeners=[Listener(**l) for l in listeners])


def test_verify_records_exposed_scope_for_a_wildcard_listener(tmp_path):
    paths = _paths(tmp_path)
    for fn in (pki.init_server_ca, pki.init_client_ca):
        fn(paths)
    pki.issue_server_cert(paths, dns_sans=["pi.local"], ip_sans=[], days=90)
    pki.build_crl(paths)
    cfg = _exposed_cfg()
    conf = str(paths.under(*webserver.NGINX_CONF_STAGED))
    sys = _sys_listen({"family": "ipv4", "ip": "0.0.0.0", "port": 8443, "inode": 1},
                      conf_path=conf).system
    ev = webserver.verify(sys, paths, cfg)
    assert ev["effective"]["remote_listener"] is True
    assert ev["effective"]["listener_scope"] == "exposed"


def test_verify_records_loopback_and_absent_scopes(tmp_path):
    paths = _paths(tmp_path)
    conf = str(paths.under(*webserver.NGINX_CONF_STAGED))
    loop = _sys_listen({"family": "ipv4", "ip": "127.0.0.1", "port": 8443, "inode": 1},
                       conf_path=conf).system
    ev = webserver.verify(loop, paths, WebserverConfig())
    assert ev["effective"]["listener_scope"] == "loopback" and ev["effective"]["remote_listener"] is False
    none = _sys_listen(conf_path=conf).system                 # nothing listening
    ev2 = webserver.verify(none, paths, WebserverConfig())
    assert ev2["effective"]["listener_scope"] == "absent" and ev2["effective"]["remote_listener"] is False


def test_verify_fails_when_desired_exposed_but_listener_loopback(tmp_path):
    # A bind change applied via `nginx -s reload` can leave the master on the old loopback socket
    # while reload returns success. verify() must FAIL that, not report OK (the F3 remote-403 bug).
    paths = _paths(tmp_path)
    conf = str(paths.under(*webserver.NGINX_CONF_STAGED))
    sys = _sys_listen({"family": "ipv4", "ip": "127.0.0.1", "port": 8443, "inode": 1},
                      conf_path=conf).system                    # effective: still loopback
    ev = webserver.verify(sys, paths, _exposed_cfg())           # desired: remote_exposed on 0.0.0.0
    assert ev["checks"]["remote_listener_matches"] == "failed"
    assert ev["effective"]["remote_listener"] is False


def test_verify_remote_listener_matches_both_directions(tmp_path):
    paths = _paths(tmp_path)
    conf = str(paths.under(*webserver.NGINX_CONF_STAGED))
    def scope_check(cfg, *listeners):
        sys = _sys_listen(*listeners, conf_path=conf).system
        return webserver.verify(sys, paths, cfg)["checks"]["remote_listener_matches"]
    loop = {"family": "ipv4", "ip": "127.0.0.1", "port": 8443, "inode": 1}
    wild = {"family": "ipv4", "ip": "0.0.0.0", "port": 8443, "inode": 2}
    # EXACT scope required. loopback desired: only a LOOPBACK listener matches — ABSENT is a dead
    # front-end (a failed restart), never a "successful local bind".
    assert scope_check(WebserverConfig(), loop) == "ok"
    assert scope_check(WebserverConfig()) == "failed"           # absent = no frontend at all
    # loopback desired but still exposed -> residual exposure FAILS
    assert scope_check(WebserverConfig(), wild) == "failed"
    # exposed desired + exposed effective -> MATCH; absent fails this direction too
    assert scope_check(_exposed_cfg(), wild) == "ok"
    assert scope_check(_exposed_cfg()) == "failed"


def _fake(conf_path: str, *, nginx=True, nginx_t_ok=True) -> FakeSystem:
    cmds = {}
    if nginx:
        cmds[("nginx", "-v")] = CommandResult(0, "", "nginx version: nginx/1.24")
        cmds[("nginx", "-t", "-c", conf_path)] = CommandResult(
            0 if nginx_t_ok else 1, "", "configuration test is successful" if nginx_t_ok else "emerg")
    return FakeSystem(commands=cmds)


def test_verify_static_checks_and_persists_evidence(tmp_path):
    paths = _paths(tmp_path)
    pki.init_server_ca(paths)
    pki.init_client_ca(paths)
    pki.issue_server_cert(paths, dns_sans=["pi.local"], ip_sans=[], days=90)
    pki.build_crl(paths)
    cfg = WebserverConfig()
    conf_path = str(paths.under(*webserver.NGINX_CONF_STAGED))
    ev = webserver.verify(_fake(conf_path).system, paths, cfg)
    c = ev["checks"]
    assert c["nginx_present"] == "ok" and c["nginx_config_valid"] == "ok"
    assert c["server_ca"] == "ok" and c["server_cert"] == "ok"
    assert c["client_ca"] == "ok" and c["crl"] == "ok"
    # live effective checks are honestly unproven; remote is NOT reported active
    assert ev["effective"]["remote_listener"] is False
    # persisted + surfaced through monitor
    assert webserver.read_evidence(paths)["checked_at"] == ev["checked_at"]
    assert webserver.monitor_view(paths, cfg)["last_verified"] == ev["checked_at"]


def test_verify_reports_missing_nginx_and_certs(tmp_path):
    paths = _paths(tmp_path)
    cfg = WebserverConfig()
    conf_path = str(paths.under(*webserver.NGINX_CONF_STAGED))
    ev = webserver.verify(_fake(conf_path, nginx=False).system, paths, cfg)
    assert ev["checks"]["nginx_present"] == "failed"
    assert ev["checks"]["server_cert"] == "failed"      # no CA/cert issued


def _app_svc(web, tmp_path: Path):
    """(client, service) over a fresh runtime root."""
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    return web(service_factory=lambda: svc), svc


def test_webserver_component_inline_on_stacks_cached_only(tmp_path, web):
    # The Webserver component is rendered INLINE in the controller row on /stacks (no separate
    # page); GET must not probe/mutate.
    c, svc = _app_svc(web, tmp_path)
    r = c.get("/stacks")
    assert r.status_code == 200
    body = r.data.decode()
    assert 'id="webserver-row"' in body
    assert "Webserver" in body and "Monitor" in body and "Certificates" in body and "Settings" in body
    assert "Local IP address" in body                          # first Monitor line
    assert not (tmp_path / "state" / "webserver.json").exists()


def test_console_running_pill_is_request_scoped(tmp_path, web):
    # The console running pill reflects HOW THIS SESSION arrived, not whether some nginx is running:
    # a direct dev-server request (no X-LHPC-Peer) reads yellow "lhpc-web"; a request proxied through
    # nginx (which sets X-LHPC-Peer) reads green "nginx".
    c, _ = _app_svc(web, tmp_path)
    assert ">lhpc-web</span>" in c.get("/stacks").get_data(as_text=True)
    proxied = c.get("/stacks", headers={"X-LHPC-Peer": "loopback"}).get_data(as_text=True)
    assert ">nginx</span>" in proxied and ">lhpc-web</span>" not in proxied


def test_console_pill_reattaches_port_behind_nginx(tmp_path, web):
    # nginx forwards a PORTLESS Host ($host), so the console pill must reattach the nginx console port;
    # the raw dev server carries the port in Host directly. A behind-nginx REMOTE peer means the console
    # is remote-exposed, so the bare IP-literal Host is legitimately accepted by the trusted-host policy.
    from lhpc.core import config as _config
    _config.save_webserver_config(Paths(runtime_root=tmp_path), remote_exposed=True)
    c, _ = _app_svc(web, tmp_path)
    proxied = c.get("/stacks", headers={"X-LHPC-Peer": "remote", "Host": "192.168.1.5"}).get_data(as_text=True)
    assert "192.168.1.5:8443" in proxied                     # host + nginx console port
    direct = c.get("/stacks", headers={"Host": "127.0.0.1:8770"}).get_data(as_text=True)
    assert "127.0.0.1:8770" in direct                        # dev server: port already in Host


def test_old_webserver_path_redirects_to_stacks(tmp_path, web):
    c, _ = _app_svc(web, tmp_path)
    r = c.get("/stacks/loraham-pi-control")
    assert r.status_code == 302 and r.headers["Location"].endswith("#webserver-row")


def test_webserver_logs_page_and_component_link(tmp_path, web):
    from lhpc.core import runtime_fs
    c, svc = _app_svc(web, tmp_path)
    runtime_fs.mkdir(svc._paths, "logs")
    runtime_fs.atomic_write(svc._paths, svc._paths.under("logs", "nginx-error.log"),
                            "boom [emerg] mkdir failed\n", 0o644)
    runtime_fs.atomic_write(svc._paths, svc._paths.under("logs", "nginx-access.log"),
                            "GET / 200\n", 0o644)
    body = c.get("/stacks").data.decode()
    # LOGS-IN-TREE: the three sub-sections' "logs" links went; the Webserver's own Logs entry opens the logs page
    doc = parse(body)
    assert doc.find("a", **{"aria-label": "webserver logs"}) == []
    wrap = [d for d in doc.find("div", class_="ws-sub-wrap") if doc.within(d).present("webserver-row--logs")]
    assert [a["href"] for a in doc.within(wrap[0]).find("a", class_="pagelink")] == ["/webserver/logs"]
    # error log (default + explicit) and access log render their tails
    assert "[emerg] mkdir failed" in c.get("/webserver/logs").data.decode()
    assert "[emerg] mkdir failed" in c.get("/webserver/logs?src=error").data.decode()
    assert "GET / 200" in c.get("/webserver/logs?src=access").data.decode()
    # unknown src falls back to the error log, never traverses
    assert "[emerg] mkdir failed" in c.get("/webserver/logs?src=../etc").data.decode()


@pytest.mark.contract
@pytest.mark.safety("exposure-fail-closed")
def test_expose_failure_without_cidr_is_refused_and_not_exposed(tmp_path, web, csrf):
    # A remote-exposure (bind off-loopback) with a valid phrase but no CIDR is refused via the unified
    # Apply: the failure detail is shown and, critically, the listener is NOT exposed.
    c, svc = _app_svc(web, tmp_path)
    tok = csrf(c)
    r = c.post("/webserver/configure",
               data={"_csrf": tok, "bind": "0.0.0.0", "cidrs": "", "confirm_phrase": "enable-remote"},
               follow_redirects=True)
    assert "at least one allowed source CIDR" in r.data.decode()  # the actual failure detail
    assert svc.config().webserver.remote_exposed is False         # not exposed (the safety fact)


@pytest.mark.contract
@pytest.mark.safety("exposure-fail-closed")
def test_post_requires_csrf(tmp_path, web):
    c, _ = _app_svc(web, tmp_path)
    assert c.post("/webserver/configure", data={"access_mode": "no-auth"}).status_code == 400


@pytest.mark.contract
@pytest.mark.safety("exposure-fail-closed")
def test_configure_via_post(tmp_path, web, csrf):
    c, svc = _app_svc(web, tmp_path)
    tok = csrf(c)
    r = c.post("/webserver/configure", data={"_csrf": tok, "access_mode": "auth-everywhere"})
    assert r.status_code == 302
    assert svc.config().webserver.access_mode == "auth-everywhere"


def test_configure_refuses_a_non_numeric_port_typed(tmp_path, web, csrf):
    c, svc = _app_svc(web, tmp_path)
    before = svc.config().webserver.port
    r = c.post("/webserver/configure", data={"_csrf": csrf(c), "port": "84x3"})
    assert r.status_code == 302                                   # a typed refusal, not a 500
    assert svc.config().webserver.port == before


@pytest.mark.contract
@pytest.mark.safety("exposure-fail-closed")
def test_expose_requires_confirmation(tmp_path, web, csrf):
    c, svc = _app_svc(web, tmp_path)
    tok = csrf(c)
    # bind off-loopback (remote) with a CIDR but no confirmation phrase -> refused, not exposed.
    c.post("/webserver/configure", data={"_csrf": tok, "bind": "0.0.0.0", "cidrs": "192.168.0.0/24"})
    assert svc.config().webserver.remote_exposed is False


# ---- Renew: the confirm page, and one answer with the password and the file --------------------
@pytest.fixture
def renew(tmp_path, web, csrf, monkeypatch):
    """A console with the active client certificate "laptop" and a proxy whose reload works."""
    monkeypatch.setattr(webserver, "reload", lambda system, paths: ("reloaded", "ok"))
    return _Renew(tmp_path, web, csrf)


class _Renew:
    def __init__(self, tmp_path, web, csrf):
        self.client, self.svc = _app_svc(web, tmp_path)
        self.csrf, self.root = csrf, tmp_path
        assert self.svc.webserver_init().ok and self.svc.webserver_cert_issue("laptop", "first", True).ok
        self.old = self.states()[0][0]

    def states(self):
        return [(c["serial"], c["state"]) for c in self.svc.webserver_cert_list().data["certs"]]

    def post(self, headers=None, environ=None, **form):
        r = self.client.post("/webserver/cert", headers=headers or {}, environ_base=environ or {}, data={
            "_csrf": self.csrf(self.client), "op": "reissue", "label": "laptop", **form})
        assert r.status_code == 200 and r.headers["Cache-Control"] == "no-store"
        self.html = r.get_data(as_text=True)
        return parse(self.html)

    def confirm(self, serial=None, **kw):
        """Send the confirm page's form with its tick."""
        return self.post(confirmed="yes", serial=serial or self.old, accept_unverified_clock="1", **kw)


def _asks(doc):
    """The serial the page's Renew form asks about, None on a page without that form."""
    forms = [f for f in doc.find("form") if f["action"] == "/webserver/cert"]
    if not forms:
        return None
    scope = doc.within(forms[0])
    (tick,) = scope.find("input", name="confirmed")
    assert scope.field_default("op") == "reissue" and tick.has_attr("required") and not tick.has_attr("checked")
    return scope.field_default("serial")


def _password(doc):
    box = doc.by_id("one-time-passphrase")
    return box.text if box else None


def _file_links(doc):
    """[(file name, bytes)] of the files the page itself holds."""
    return [(a["download"], base64.b64decode(a["href"].partition(";base64,")[2]))
            for a in doc.find("a") if (a["href"] or "").startswith("data:")]


def _says(doc):
    return doc.by_id("renew-result").text


_FAR = {"REMOTE_ADDR": "203.0.113.5"}


@pytest.mark.contract
@pytest.mark.safety("exposure-fail-closed")
@pytest.mark.parametrize("headers, environ, allowed", [
    ({"X-LHPC-Peer": "remote", "X-LHPC-Client-Verify": "SUCCESS"}, {}, True),
    ({"X-LHPC-Peer": "remote", "X-LHPC-Client-Verify": "NONE"}, {}, False),
    ({"X-LHPC-Peer": "remote", "X-LHPC-Client-Verify": "FAILED:certificate has expired"}, {}, False),
    ({"X-LHPC-Peer": "remote", "X-LHPC-Client-Verify": ""}, {}, False),                # plain HTTP
    ({"X-LHPC-Peer": "remote"}, {}, False),
    ({"X-LHPC-Client-Verify": "SUCCESS"}, _FAR, False),                                # not through nginx
    ({"X-LHPC-Peer": "loopback", "X-LHPC-Client-Verify": "NONE"}, {}, True),
    ({}, {}, True),
], ids=["remote-verified", "remote-no-certificate", "remote-refused-certificate", "remote-plain-http",
        "remote-no-verdict", "far-socket-claims-it", "on-the-box", "on-the-box-without-nginx"])
def test_a_p12_goes_to_the_box_itself_and_to_a_browser_with_a_verified_certificate(renew, headers, environ, allowed):
    """One rule in every place that offers the file: the download, the table, the issue's text and the renewal."""
    def get(path):
        return renew.client.get(path, headers=headers, environ_base=environ)
    r = get("/webserver/cert/laptop/download")
    assert r.status_code == (200 if allowed else 403)
    if allowed:
        assert r.mimetype == "application/x-pkcs12" and r.headers["Cache-Control"] == "no-store"
        assert r.headers["Content-Disposition"].endswith('laptop.p12"')
    doc = parse(get("/stacks").get_data(as_text=True))
    assert bool(doc.find("a", href="/webserver/cert/laptop/download")) is allowed
    assert doc.by_id("ws-issue-label") and ("showed no valid device certificate" in doc.text) is not allowed
    r = renew.client.post("/webserver/cert", headers=headers, environ_base=environ, data={
        "_csrf": renew.csrf(renew.client), "op": "issue", "label": "phone", "accept_unverified_clock": "1"})
    issued = parse(get(r.headers["Location"]).get_data(as_text=True))
    assert issued.by_id("one-time-passphrase") and ("Bundle ready: download it now." in issued.text) is allowed
    assert ("Bundle created. This browser showed no valid" in issued.text) is not allowed
    doc = renew.confirm(headers=headers, environ=environ)
    assert _password(doc) and bool(_file_links(doc)) is allowed


@pytest.mark.contract
@pytest.mark.safety("exposure-fail-closed")
def test_without_the_nginx_header_only_a_loopback_socket_peer_is_loopback(tmp_path, web, csrf):
    # Bare TCP mode (no nginx, no X-LHPC-Peer): the socket's own peer address decides, never
    # the header's absence alone.
    c, svc = _app_svc(web, tmp_path)
    tok = csrf(c)
    assert svc.webserver_init().ok
    c.post("/webserver/cert", data={"_csrf": tok, "op": "issue", "label": "laptop"})
    far = c.get("/webserver/cert/laptop/download", environ_base={"REMOTE_ADDR": "203.0.113.5"})
    assert far.status_code == 403
    for near in ("127.0.0.1", "::1"):
        assert c.get("/webserver/cert/laptop/download",
                     environ_base={"REMOTE_ADDR": near}).status_code == 200


def test_only_an_active_certificates_row_offers_renew(renew):
    assert renew.svc.webserver_cert_issue("old", "pw", True).ok and renew.svc.webserver_cert_revoke("old", True).ok
    doc = parse(renew.client.get("/stacks").get_data(as_text=True))
    (table,) = doc.find("table", class_="certs")
    labels = [doc.within(f).field_default("label") for f in doc.within(table).find("form")
              if doc.within(f).field_default("op") == "reissue"]
    assert labels == ["laptop"]


@pytest.mark.parametrize("form", [{}, {"confirmed": "yes"}, {"serial": "the old one"}],
                         ids=["the-row's-button", "a-form-without-the-serial", "no-tick"])
def test_renew_asks_first_and_changes_nothing(renew, form):
    doc = renew.post(**{k: renew.old if v == "the old one" else v for k, v in form.items()})
    assert _asks(doc) == renew.old and _password(doc) is None and doc.by_id("renew-result") is None
    assert renew.states() == [(renew.old, "active")]


def test_renew_needs_the_csrf_token_and_a_known_label(renew):
    data = {"op": "reissue", "label": "laptop", "confirmed": "yes", "serial": renew.old}
    assert renew.client.post("/webserver/cert", data=data).status_code == 400
    r = renew.client.post("/webserver/cert", data={**data, "_csrf": renew.csrf(renew.client), "label": "nobody"})
    assert r.status_code == 302 and renew.states() == [(renew.old, "active")]


def test_the_answer_to_renew_holds_the_password_and_the_file(renew, caplog):
    from cryptography.hazmat.primitives.serialization import pkcs12
    doc = renew.confirm()
    (old, new) = renew.states()
    assert old == (renew.old, "revoked") and new[1] == "active"
    password = _password(doc)
    ((name, blob),) = _file_links(doc)
    assert name == "laptop.p12" and blob == (renew.root / "config/tls/exports/laptop.p12").read_bytes()
    _key, cert, _more = pkcs12.load_key_and_certificates(blob, password.encode())
    assert format(cert.serial_number, "x") == new[0]
    with renew.client.session_transaction() as sess:
        assert password not in repr(dict(sess))
    assert password not in caplog.text
    r = renew.client.get("/stacks")
    html = r.get_data(as_text=True)
    assert r.status_code == 200 and parse(html).by_id("ws-issue-label") and password not in html


def test_a_second_send_of_the_same_form_changes_nothing(renew):
    renew.confirm()
    after = renew.states()
    doc = renew.confirm()
    assert renew.states() == after and "was renewed already" in _says(doc)
    assert _asks(doc) is None and _password(doc) is None and "No active certificate" not in doc.text
    assert _asks(renew.post()) == after[-1][0]                       # the row's button asks about the new one
    assert _password(renew.confirm(after[-1][0])) and renew.states()[-1][0] not in dict(after)    # and renews it


def test_two_sends_at_once_renew_once(renew):
    """Both sends reach the service before either has renewed: the PKI lock lets one through and refuses the other."""
    start, results = threading.Barrier(2), []

    def send(pw):
        start.wait(30)
        results.append(renew.svc.webserver_cert_reissue("laptop", pw, True, old_serial=renew.old))
    threads = [threading.Thread(target=send, args=(pw,)) for pw in ("pw-a", "pw-b")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert sorted(r.ok for r in results) == [False, True]
    assert [state for _serial, state in renew.states()] == ["revoked", "active"]


def test_the_command_line_renews_without_a_serial(renew):
    assert renew.svc.webserver_cert_reissue("laptop", "pw", True).ok
    assert renew.svc.webserver_cert_reissue("laptop", "pw", True).ok
    assert [state for _serial, state in renew.states()] == ["revoked", "revoked", "active"]


def test_a_failed_proxy_reload_still_shows_the_password_and_the_file(renew, monkeypatch):
    monkeypatch.setattr(webserver, "reload", lambda system, paths: ("failed", "failed"))
    doc = renew.confirm()
    assert "depnote-bad" in doc.by_id("renew-result").classes and "reload FAILED" in _says(doc)
    assert _password(doc) and len(_file_links(doc)) == 1 and _asks(doc) is None


def test_a_refused_renewal_says_so_above_the_same_form(renew, monkeypatch):
    monkeypatch.setattr(ControllerService, "_clock_gate",
                        lambda self, what, accept: ActionResult(False, "the clock is not verified", details=["tick it"]))
    doc = renew.confirm()
    assert all(s in _says(doc) for s in ("the clock is not verified", "tick it", "Nothing was changed."))
    assert _asks(doc) == renew.old and renew.states() == [(renew.old, "active")]


@pytest.mark.parametrize("fails_at, changed", [("crl", False), ("index", True), ("bundle", True), ("second-index", True)])
def test_a_renewal_that_fails_on_a_full_disk_can_be_tried_again_at_once(renew, monkeypatch, fails_at, changed):
    """It revokes first. Whatever place it stops at, the page says whether a certificate is left, and the same form
    works once there is space again."""
    real = {n: getattr(runtime_fs, n) for n in ("atomic_write", "atomic_write_bytes", "write_marker")}
    index_writes = []

    def full(name):
        def write(paths, path, *a, **k):
            if str(path).endswith("index.json"):
                index_writes.append(path)
            if (fails_at == "crl" and str(path).endswith("crl.pem")
                    or fails_at == "bundle" and str(path).endswith(".p12")
                    or str(path).endswith("index.json") and {"index": 1, "second-index": 2}.get(fails_at) == len(index_writes)):
                raise OSError(28, "No space left on device")
            return real[name](paths, path, *a, **k)
        return write
    with monkeypatch.context() as m:
        for name in real:
            m.setattr(runtime_fs, name, full(name))
        doc = renew.confirm()
    assert "No space left" in _says(doc) and _password(doc) is None
    assert ("No active certificate is recorded for 'laptop'" in _says(doc)) is changed
    assert ("Nothing was changed." in _says(doc)) is not changed
    assert [state for _serial, state in renew.states()].count("active") == (0 if changed else 1)
    retry_serial = _asks(doc)
    assert retry_serial == renew.old
    again = renew.confirm(retry_serial)
    assert _password(again) and len(_file_links(again)) == 1
    assert [state for _serial, state in renew.states()].count("active") == 1


def test_renew_hands_out_no_file_that_is_not_the_new_certificates(renew, monkeypatch):
    monkeypatch.setattr(ControllerService, "webserver_cert_export_bytes", lambda self, label: b"another renewal's")
    doc = renew.confirm()
    assert _password(doc) and _file_links(doc) == []
    assert "The file is not available here" in doc.text and "lhpc webserver cert reissue laptop" in doc.text


def test_renew_from_a_browser_that_may_not_download_shows_the_password_without_the_file(renew):
    doc = renew.confirm(headers={"X-LHPC-Peer": "remote"})
    blob = (renew.root / "config/tls/exports/laptop.p12").read_bytes()
    assert _password(doc) and _file_links(doc) == []
    assert base64.b64encode(blob).decode()[:40] not in renew.html and "fetch command" in doc.text


@pytest.mark.contract
@pytest.mark.safety("exposure-fail-closed")
def test_a_revoked_labels_leftover_p12_is_not_served(tmp_path, web, csrf):
    c, svc = _app_svc(web, tmp_path)
    tok = csrf(c)
    assert svc.webserver_init().ok
    c.post("/webserver/cert", data={"_csrf": tok, "op": "issue", "label": "laptop"})
    svc.webserver_cert_revoke("laptop", accept_unverified=True)
    assert (svc._paths.runtime_root / "config/tls/exports/laptop.p12").exists()   # the leftover
    assert c.get("/webserver/cert/laptop/download").status_code == 404
    assert svc.webserver_cert_export_bytes("laptop") is None


def test_the_p12_passphrase_never_enters_the_session_cookie_and_shows_once(tmp_path, web, csrf):
    # Flask's session cookie is signed, not encrypted: anyone holding it can read it. The one-time
    # passphrase goes to a process-local slot; the redirect carries its nonce, the page shows it once.
    c, svc = _app_svc(web, tmp_path)
    tok = csrf(c)
    assert svc.webserver_init().ok
    r = c.post("/webserver/cert", data={"_csrf": tok, "op": "issue", "label": "laptop"})
    with c.session_transaction() as sess:
        session_text = repr(dict(sess))
    page = c.get(r.headers["Location"])
    body = page.data.decode()
    shown = (re.search(r'<code id="one-time-passphrase">([^<]+)</code>', body)
             or re.search(r"passphrase \(record it now\): ([A-Za-z0-9_-]{20,})", body))
    assert shown, "the passphrase is shown on the next page"
    assert shown.group(1) not in session_text                       # never in the readable cookie
    assert r.status_code == 302 and "pw=" in r.headers["Location"]
    assert page.headers.get("Cache-Control") == "no-store"
    again = c.get(r.headers["Location"]).data.decode()
    assert shown.group(1) not in again and "one-time-passphrase" not in again   # shown once only


def test_the_one_time_passphrase_shows_under_the_issue_button(tmp_path, web, csrf):
    # His word: the passphrase opens below the Issue button, in the issue's result, not at the top of the page.
    from htmlq import parse
    c, svc = _app_svc(web, tmp_path)
    assert svc.webserver_init().ok
    r = c.post("/webserver/cert", data={"_csrf": csrf(c), "op": "issue", "label": "laptop", "_slot": "slot-ws-issue"})
    doc = parse(c.get(r.headers["Location"]).data.decode())
    code = doc.by_id("one-time-passphrase")
    assert code is not None
    issue = next(f for f in doc.find("form") if doc.within(f).find("button", name="_slot", value="slot-ws-issue"))
    slot = [d for d in doc.find("div", class_="panel-result") if d.index == issue.end + 1]   # the form's next sibling
    assert slot and slot[0].index < code.index <= slot[0].end            # inside the Issue button's result
    assert all(d.has_attr("open") for d in doc.find("details") if d.index < code.index <= d.end)   # it arrives open
    assert not [p for p in doc.find("p", class_="flash") if p.index < code.index <= p.end]          # not on top


def test_an_unread_passphrase_is_gone_after_its_ttl_at_the_next_slot_operation():
    from lhpc.adapters.web.oneshot import OneShot
    now = [100.0]
    slot = OneShot(ttl_s=600.0, clock=lambda: now[0])
    first = slot.put("never-read")
    now[0] += 601.0
    second = slot.put("fresh")                                    # any operation prunes the expired
    assert len(slot) == 1                                         # the unread one is physically gone
    assert slot.take(first) is None and slot.take(second) == "fresh" and slot.take(second) is None
    assert slot.take("unknown") is None


def test_webserver_reachable_from_stacks_and_not_a_managed_stack(tmp_path, web):
    # Reachable inline under the controller row on /stacks; the controller id is NOT a managed
    # stack (a bogus stack-detail 404s; it never enters build_snapshot).
    c, _ = _app_svc(web, tmp_path)
    body = c.get("/stacks").data.decode()
    assert 'id="webserver-row"' in body and "Webserver and mTLS proxy" in body
    assert c.get("/stacks/loraham-pi-control").status_code == 302        # old path -> redirect
    assert c.get("/stacks/loraham-pi-control-bogus").status_code == 404


def test_session_secret_persists_and_rotates(tmp_path):
    paths = _paths(tmp_path)
    s1 = config.web_session_secret(paths)
    assert len(s1) >= 32
    assert config.web_session_secret(paths) == s1        # stable across calls (survives restart)
    import os, stat
    mode = stat.S_IMODE(os.stat(tmp_path / "config/secrets/web_session.key").st_mode)
    assert mode == 0o600


def test_create_app_uses_persistent_secret(tmp_path):
    paths = _paths(tmp_path)
    svc = ControllerService(system=FakeSystem().system, paths=paths)
    app1 = webapp.create_app(lambda: svc)
    app2 = webapp.create_app(lambda: ControllerService(system=FakeSystem().system, paths=paths))
    assert app1.secret_key == app2.secret_key == config.web_session_secret(paths)
    # cookie hardening defaults (Secure enabled only on the productive socket path)
    assert app1.config["SESSION_COOKIE_HTTPONLY"] is True
    assert app1.config["SESSION_COOKIE_SAMESITE"] == "Lax"
    assert app1.config["SESSION_COOKIE_SECURE"] is False


def test_peer_is_loopback_trusts_only_nginx_header(tmp_path):
    svc = ControllerService(system=FakeSystem().system, paths=_paths(tmp_path))
    app = webapp.create_app(lambda: svc)
    with app.test_request_context(headers={"X-LHPC-Peer": "remote"}):
        assert webapp.peer_is_loopback() is False
    with app.test_request_context(headers={"X-LHPC-Peer": "loopback"}):
        assert webapp.peer_is_loopback() is True
    # No header (bare TCP mode): the socket's peer decides; an unknown peer is not loopback.
    with app.test_request_context(environ_base={"REMOTE_ADDR": "127.0.0.1"}):
        assert webapp.peer_is_loopback() is True
    with app.test_request_context():
        assert webapp.peer_is_loopback() is False


def _render(tmp_path, **kw):
    cfg = WebserverConfig(**kw)
    return webserver.render_nginx_config(_paths(tmp_path), cfg)


def test_mode_local_open_remote_auth(tmp_path):
    conf = _render(tmp_path, access_mode="local-open-remote-auth")
    assert "ssl_verify_client optional;" in conf
    assert 'map "$lhpc_peer:$ssl_client_verify" $lhpc_need_auth' in conf
    assert '"~^loopback:" 0;' in conf and '"~^remote:SUCCESS$" 0;' in conf
    assert "ssl_client_certificate" in conf and "ssl_crl" in conf   # mTLS material present
    assert "if ($lhpc_need_auth) { return 403; }" in conf


def test_mode_auth_everywhere_is_mandatory(tmp_path):
    conf = _render(tmp_path, access_mode="auth-everywhere")
    assert "ssl_verify_client on;" in conf                          # handshake-mandatory
    assert 'map "$ssl_client_verify" $lhpc_need_auth' in conf


def test_mode_no_auth_has_no_mtls_material(tmp_path):
    conf = _render(tmp_path, access_mode="no-auth")
    assert "ssl_verify_client off;" in conf
    assert "ssl_client_certificate" not in conf and "ssl_crl" not in conf
    assert "$lhpc_need_auth {\n        default 0;" in conf          # never rejects on cert


_GATE = "if ($lhpc_need_auth) { return 403; }"


def _console_locations(conf):
    """(location, body lines without blanks and comments) for each location of the console server block."""
    server = conf.split("\n    server {\n", 1)[1].split("\n    }\n", 1)[0]
    blocks = re.finditer(r"^        location ([^\n{]+) \{\n(.*?)^        \}$", server, re.MULTILINE | re.DOTALL)
    return [(m[1], [ln.strip() for ln in m[2].splitlines() if ln.strip() and not ln.strip().startswith("#")])
            for m in blocks]


@pytest.mark.parametrize("kw", [
    {}, {"access_mode": "auth-everywhere"}, {"access_mode": "no-auth"},
    {"bind": "0.0.0.0", "remote_exposed": True, "port": 8443, "allowed_cidrs": ("192.168.0.0/24",)},
])
def test_only_the_server_ca_certificate_skips_the_client_cert_gate(tmp_path, kw):
    locs = _console_locations(_render(tmp_path, **kw))
    ungated = [(name, body) for name, body in locs if _GATE not in body and name != "= /_lhpc_updating.html"]
    assert [name for name, _ in ungated] == ["= /webserver/ca.crt"]
    ca_body, root_body = ungated[0][1], dict(locs)["/"]
    assert ca_body[0] == "proxy_pass http://lhpc_waitress/webserver/ca.crt;"     # fixed upstream URI
    assert root_body[:3] == [_GATE, "client_max_body_size 1g;", "proxy_pass http://lhpc_waitress;"]  # backup upload
    assert ca_body[1:] == root_body[3:]                                           # same Host + evidence headers


_GZIP_TYPES = "gzip_types text/css text/javascript application/javascript;"


@pytest.mark.parametrize("kw", [{}, {"access_mode": "no-auth"}])
def test_only_scripts_and_styles_go_out_compressed(tmp_path, kw):
    conf = _render(tmp_path, **kw)
    locs = dict(_console_locations(conf))
    static, root = locs["/static/"], locs["/"]
    assert static == [_GATE, "gzip on;", "gzip_vary on;", _GZIP_TYPES,              # Vary: Accept-Encoding, so a
                      "proxy_pass http://lhpc_waitress;"] + root[3:]   # cache keeps both forms apart; gated as `/`
    assert conf.count("gzip on;") == 1 and conf.count("gzip_types") == 1        # pages, data and stacks: never


@pytest.mark.parametrize("name", ["theme.js", "style.css"])
def test_the_type_the_console_sends_for_a_script_or_style_is_compressed(tmp_path, web, name):
    [types] = re.findall(r"gzip_types ([^;]+);", _render(tmp_path))
    mimetype = web().get(f"/static/{name}").mimetype
    assert mimetype in types.split(), mimetype


def test_not_exposed_forces_loopback_listen_even_with_stale_bind(tmp_path):
    conf = _render(tmp_path, bind="0.0.0.0", remote_exposed=False, port=8443)
    assert "listen 127.0.0.1:8443 ssl;" in conf
    assert "listen 0.0.0.0" not in conf                             # no remote listener


def test_exposed_binds_wildcard_and_gates_cidrs(tmp_path):
    conf = _render(tmp_path, bind="0.0.0.0", remote_exposed=True, port=8443,
                   allowed_cidrs=("192.168.0.0/24",), access_mode="local-open-remote-auth")
    assert "listen 0.0.0.0:8443 ssl;" in conf
    assert "allow 127.0.0.1;" in conf and "allow 192.168.0.0/24;" in conf
    assert "deny all;" in conf


def test_headers_are_stripped_and_evidence_set(tmp_path):
    conf = _render(tmp_path)
    assert 'proxy_set_header X-Forwarded-For "";' in conf
    assert 'proxy_set_header Forwarded "";' in conf
    assert "proxy_set_header X-LHPC-Peer $lhpc_peer;" in conf
    assert "proxy_set_header X-LHPC-Client-Verify $ssl_client_verify;" in conf
    # DEC-W11-2: the verified client's DN for the power-action record, set (so a client-sent copy is overwritten)
    # in the same location as the verify result; the app trusts it only when the verify result is SUCCESS.
    assert conf.count("proxy_set_header X-LHPC-Client-DN $ssl_client_s_dn;") == conf.count(
        "proxy_set_header X-LHPC-Client-Verify $ssl_client_verify;")
    assert "proxy_set_header X-LHPC-Client-DN $ssl_client_s_dn;" in conf
    assert "geo $lhpc_peer {" in conf and "127.0.0.0/8 loopback;" in conf
    assert "server unix:" in conf and "lhpc-web.sock" in conf       # backend is the unix socket


def test_plan_exposure_defaults_local():
    p = webserver.plan_exposure(WebserverConfig())
    assert p["remote"] is False and p["problems"] == []


def test_plan_exposure_requires_cidr():
    p = webserver.plan_exposure(WebserverConfig(bind="0.0.0.0", remote_exposed=True))
    assert p["remote"] is True and any("at least one allowed source CIDR" in x for x in p["problems"])


def test_plan_exposure_public_route_is_elevated():
    p = webserver.plan_exposure(WebserverConfig(bind="0.0.0.0", remote_exposed=True,
                                                allowed_cidrs=("0.0.0.0/0",)))
    assert p["public"] is True and p["danger"] == "elevated"


def test_plan_exposure_no_auth_remote_is_elevated():
    p = webserver.plan_exposure(WebserverConfig(bind="0.0.0.0", remote_exposed=True,
                                                allowed_cidrs=("192.168.0.0/24",),
                                                access_mode="no-auth"))
    assert p["danger"] == "elevated" and p["no_auth"] is True


def test_plan_exposure_flags_contradictory_remote_bind_when_not_exposed():
    p = webserver.plan_exposure(WebserverConfig(bind="0.0.0.0", remote_exposed=False))
    assert p["remote"] is False and any("non-loopback" in x for x in p["problems"])


def test_validate_config_ok():
    fake = FakeSystem(commands={
        ("nginx", "-t", "-c", "/x/lhpc.conf"): CommandResult(0, "", "nginx: configuration test is successful"),
    })
    ok, msg = webserver.validate_config(fake.system, "/x/lhpc.conf")
    assert ok and "successful" in msg
    assert ["nginx", "-t", "-c", "/x/lhpc.conf"] in fake.calls


def test_validate_config_failure():
    fake = FakeSystem(commands={
        ("nginx", "-t", "-c", "/x/lhpc.conf"): CommandResult(1, "", "nginx: [emerg] bad thing"),
    })
    ok, msg = webserver.validate_config(fake.system, "/x/lhpc.conf")
    assert not ok and "bad thing" in msg


def test_validate_config_surfaces_emerg_cause_not_generic_tail():
    # Real rootless failure: the '[emerg] mkdir…' CAUSE precedes a generic 'test failed' tail. The
    # message must carry the cause, not the useless last line (the bug behind the opaque error).
    stderr = ('nginx: [emerg] mkdir() "/r/state/run/nginx/body" failed (2: No such file or directory)\n'
              "nginx: configuration file /r/config/nginx/lhpc.conf.staged test failed")
    fake = FakeSystem(commands={("nginx", "-t", "-c", "/x/lhpc.conf"): CommandResult(1, "", stderr)})
    ok, msg = webserver.validate_config(fake.system, "/x/lhpc.conf")
    assert not ok
    assert "[emerg]" in msg and "mkdir()" in msg          # the actual cause
    assert "test failed" not in msg                       # not the generic tail


def test_validate_config_nginx_absent():
    fake = FakeSystem()      # unknown command -> not_found default
    ok, msg = webserver.validate_config(fake.system, "/x/lhpc.conf")
    assert not ok and "not installed" in msg and "sudo apt install -y nginx" in msg


def test_stage_and_validate_creates_rootless_runtime_dirs(tmp_path):
    # The temp-path parent state/run/nginx (and logs/) must exist BEFORE nginx -t, else rootless
    # nginx's single-level mkdir of body/proxy/… fails. stage_and_validate ensures them.
    paths = _paths(tmp_path)
    staged = paths.under(*webserver.NGINX_CONF_STAGED)
    fake = FakeSystem(commands={
        ("nginx", "-t", "-c", str(staged)): CommandResult(0, "", "configuration test is successful"),
    })
    ok, msg, out = webserver.stage_and_validate(fake.system, paths, WebserverConfig())
    assert ok and out == staged.read_text()
    assert (tmp_path / "state" / "run" / "nginx").is_dir()   # temp-path parent nginx needs
    assert (tmp_path / "logs").is_dir()                       # error/access log parent
    assert staged.exists()                                    # config was staged for the -t


def test_console_urls_loopback_only_never_offers_the_lan_address(tmp_path, monkeypatch):
    # Not exposed -> the LAN address would NOT answer. Offering it would be a lie.
    monkeypatch.setattr(webserver, "local_ip", lambda: "192.168.1.50")
    assert webserver.console_urls(WebserverConfig(port=8443)) == ["https://127.0.0.1:8443/"]


def test_console_urls_exposed_puts_the_lan_address_first(tmp_path, monkeypatch):
    monkeypatch.setattr(webserver, "local_ip", lambda: "192.168.1.50")
    cfg = WebserverConfig(bind="0.0.0.0", remote_exposed=True, port=8443,
                          allowed_cidrs=("192.168.1.0/24",))
    assert webserver.console_urls(cfg) == ["https://192.168.1.50:8443/", "https://127.0.0.1:8443/"]


def test_console_urls_degrade_when_local_ip_is_unknown(tmp_path, monkeypatch):
    monkeypatch.setattr(webserver, "local_ip", lambda: "")        # loopback-only host / failure
    cfg = WebserverConfig(bind="0.0.0.0", remote_exposed=True, port=9443,
                          allowed_cidrs=("10.0.0.0/8",))
    assert webserver.console_urls(cfg) == ["https://127.0.0.1:9443/"]


def test_nginx_serves_static_updating_page_on_502(tmp_path):
    # On a 502/503/504 (e.g. the Waitress upstream gone mid self-update) nginx serves a branded
    # static page from disk (no upstream, no JS) instead of the raw "502 Bad Gateway".
    paths = _paths(tmp_path)
    conf = webserver.render_nginx_config(paths, WebserverConfig())
    assert "error_page 502 503 504 /_lhpc_updating.html;" in conf
    assert "location = /_lhpc_updating.html" in conf and "internal;" in conf and "alias " in conf
    # stage_and_validate must WRITE the actual static file at the served path.
    staged = paths.under(*webserver.NGINX_CONF_STAGED)
    fake = FakeSystem(commands={("nginx", "-t", "-c", str(staged)): CommandResult(0, "", "ok")})
    webserver.stage_and_validate(fake.system, paths, WebserverConfig())
    page = tmp_path / "config" / "nginx" / "_lhpc_updating.html"
    assert page.is_file()
    # The location serves exactly the file that was written ...
    assert re.search(r"location = /_lhpc_updating\.html \{[^}]*\balias " + re.escape(str(page)) + ";",
                     conf)
    # ... and it is a standalone page with a way back. Structure, not wording: its content is owned
    # by tests/web/test_stackweb.py::test_the_fallback_page_says_nothing_console_specific.
    doc = parse(page.read_text())
    assert doc.find("a", href="/") and not doc.find("script")


def test_tcp_mode_still_refuses_non_loopback():
    # Interactive TCP path keeps the loopback-only guard (regression of existing behavior).
    assert run_server(host="1.2.3.4", port=8770, socket=False) == 1


@pytest.mark.parametrize("stale", [False, True])
def test_socket_mode_fail_closed_without_waitress(monkeypatch, tmp_path: Path, stale):
    # Simulate waitress absent: productive (socket) serving must FAIL CLOSED, never fall back
    # to the Flask dev server.
    monkeypatch.setitem(sys.modules, "waitress", None)   # `from waitress import serve` -> ImportError
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    (tmp_path / "config").mkdir()
    (tmp_path / "state" / "locks").mkdir(parents=True)
    if stale:                       # a control: units-stale recorded, a refused start still asks no nginx restart
        assert _svc_webserver_service(tmp_path)._incomplete_mark("units-stale", "the update's reason") == ""
    before = {t for t in threading.enumerate() if t.name.startswith("lhpc-")}
    files = sorted(tmp_path.rglob("*"))
    rc = run_server(socket=True)
    assert rc == 1        # refused; no dev-server fallback on the productive path
    # ...and a refused start leaves no watchdog behind (a leaked lhpc-network-watch thread built a
    # ControllerService from the then-current $LHPC_RUNTIME_ROOT and wrote into another test's root)
    # and writes nothing: no lock, no `web_session.key`, no firewall reconcile.
    assert {t for t in threading.enumerate() if t.name.startswith("lhpc-")} == before  # rule-10: threads are selected by their name family; the set is compared whole
    assert sorted(tmp_path.rglob("*")) == files


def test_socket_mode_keeps_its_temporary_files_on_the_runtime_disk(monkeypatch, tmp_path: Path):
    # A backup upload (up to 1 GB) passes waitress's request buffer and werkzeug's upload part, both
    # unnamed files in Python's temp dir: in socket mode that is <root>/state, not /tmp (a small tmpfs).
    import tempfile
    import types
    seen = []
    fake = types.ModuleType("waitress")
    fake.serve = lambda app, **kw: seen.append((tempfile.gettempdir(), kw))
    monkeypatch.setitem(sys.modules, "waitress", fake)
    monkeypatch.setattr(tempfile, "tempdir", None)            # restored after the test
    monkeypatch.setattr(threading.Thread, "start", lambda self: None)   # no watch loops
    monkeypatch.setattr(ControllerService, "firewall_post_update_reconcile", lambda self: [])
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    (tmp_path / "config").mkdir()
    (tmp_path / "state" / "locks").mkdir(parents=True)
    assert run_server(socket=True) == 0
    ((tempdir, kw),) = seen
    assert (tempdir, kw["unix_socket"]) == (str(tmp_path / "state"), str(tmp_path / "state" / "run" / "lhpc-web.sock"))
    # Only LHPC's user reaches the app, nginx for everybody else: the app trusts the headers nginx sets
    assert kw["unix_socket_perms"] == "600" and not {"host", "port", "listen"} & set(kw)


def test_the_console_cookies_follow_the_scheme_of_the_request(monkeypatch, tmp_path: Path):
    """An Apply restarts nginx, not the console: a browser drops a Secure cookie that came over plain http and lets no
    http page replace a Secure one of the same name, and without a session every button is refused. The record of the
    last Apply that succeeded says https or http; nginx can serve the other one after a failed Apply."""
    import types
    fake, apps = types.ModuleType("waitress"), []
    fake.serve = lambda app, **kw: apps.append(app)
    monkeypatch.setitem(sys.modules, "waitress", fake)
    monkeypatch.setattr(ControllerService, "firewall_post_update_reconcile", lambda self: [])
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    (tmp_path / "config").mkdir()
    (tmp_path / "state" / "locks").mkdir(parents=True)
    paths = Paths(runtime_root=tmp_path)
    with monkeypatch.context() as m:
        m.setattr(threading.Thread, "start", lambda self: None)          # no watch loops
        assert run_server(socket=True) == 0
    webserver.write_evidence(paths, {"checked_at": "T"})                     # a setup writes it; the applied record joins it

    def session_cookie(verify):
        """(name, Secure) of the session cookie a new browser gets; `verify`: nginx's $ssl_client_verify, "" over http."""
        r = apps[0].test_client().get("/hardware/add", headers={"Host": "localhost", "X-LHPC-Client-Verify": verify})
        (cookie,) = r.headers.getlist("Set-Cookie")
        return cookie.partition("=")[0], "Secure" in [p.strip() for p in cookie.split(";")]
    for scheme in ("https", "http"):
        config.save_webserver_config(paths, scheme=scheme, access_mode="no-auth")
        webserver.record_applied(paths, webserver.applied_snapshot_of(config.load_config(paths).webserver))
        assert [session_cookie(v) for v in ("NONE", "SUCCESS", "FAILED:expired")] == [("session", True)] * 3, scheme
        assert session_cookie("") == ("session_http", False), scheme


def _console_start(monkeypatch, tmp_path: Path, *, stale: bool) -> tuple[Path, list]:
    """A socket-mode start with a fake waitress and no watch loops: (the nginx-restart request, whether it was there
    when the post-update reconcile ran)."""
    import tempfile
    import types
    from lhpc.core import updater_units
    fake = types.ModuleType("waitress")
    fake.serve = lambda app, **kw: None
    monkeypatch.setitem(sys.modules, "waitress", fake)
    monkeypatch.setattr(tempfile, "tempdir", None)            # restored after the test
    monkeypatch.setattr(threading.Thread, "start", lambda self: self.run() if self.name == "lhpc-repair-request" else None)
    request, at_reconcile = tmp_path.joinpath(*updater_units.NGINX_RESTART_REQUEST_REL), []
    monkeypatch.setattr(ControllerService, "firewall_post_update_reconcile",
                        lambda self: at_reconcile.append(request.exists()) or [])
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    (tmp_path / "config").mkdir()
    (tmp_path / "state" / "locks").mkdir(parents=True)
    if stale:
        assert _svc_webserver_service(tmp_path)._incomplete_mark("units-stale", "the update's reason") == ""
    return request, at_reconcile


def test_a_console_start_with_units_stale_asks_nginx_once_for_the_unit_repair(monkeypatch, tmp_path, capsys):
    request, at_reconcile = _console_start(monkeypatch, tmp_path, stale=True)
    assert run_server(socket=True) == 0
    assert request.read_text() == "restart\n" and at_reconcile == [False]   # written after the reconcile
    assert "INFO self-update: units-stale is recorded" in capsys.readouterr().out


def test_the_request_for_the_unit_repair_does_not_hold_the_console_up(monkeypatch, tmp_path):
    """It can wait up to a minute: it is a thread's work, so a start without threads serves and asks nothing."""
    request, at_reconcile = _console_start(monkeypatch, tmp_path, stale=True)
    monkeypatch.setattr(threading.Thread, "start", lambda self: None)
    assert run_server(socket=True) == 0 and at_reconcile == [False]
    assert not request.exists()


def test_a_console_start_without_units_stale_asks_nothing(monkeypatch, tmp_path):
    """A control: the parent passes it too (it never asks); it guards the record check."""
    request, at_reconcile = _console_start(monkeypatch, tmp_path, stale=False)
    assert run_server(socket=True) == 0 and at_reconcile == [False]      # the start reached the request's place
    assert not request.exists()


def test_a_failed_repair_request_is_one_warning_and_the_console_starts(monkeypatch, tmp_path, capsys):
    _request, _at = _console_start(monkeypatch, tmp_path, stale=True)

    def refuse(*a, **k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(runtime_fs, "open_marker_excl", refuse)
    assert run_server(socket=True) == 0
    out = capsys.readouterr().out
    assert "WARN self-update: could not ask for the unit repair (OSError:" in out
    assert _svc_webserver_service(tmp_path).units_stale()             # the record stays


def _svc_webserver_service(tmp_path: Path, fake: FakeSystem | None = None) -> ControllerService:
    return ControllerService(system=(fake or FakeSystem()).system,
                             paths=Paths(runtime_root=tmp_path))


def test_init_bootstraps_pki(tmp_path):
    svc = _svc_webserver_service(tmp_path)
    r = svc.webserver_init(dns_sans=["pi.local"])
    assert r.ok
    st = pki.pki_status(svc._paths)
    assert st["server_ca"]["present"] and st["client_ca"]["present"] and st["server_cert"]["present"]
    assert pki.cas_are_distinct(svc._paths)


@pytest.mark.parametrize("box,cn", [
    ("lhpc-test", "LHPC Client Auth CA lhpc-test"),
    ("b" * 63, ("LHPC Client Auth CA " + "b" * 63)[:64]),   # a long host name never breaks the init
    ("", "LHPC Client Auth CA"),                            # host name unreadable: the plain name
], ids=["box-name", "cut-to-64", "no-box-name"])
def test_init_names_the_client_ca_after_the_box(tmp_path, monkeypatch, box, cn):
    # a browser that holds client certificates of two boxes tells them apart by the CA name
    svc = _svc_webserver_service(tmp_path)
    monkeypatch.setattr(svc, "box_name", lambda: box)
    assert svc.webserver_init(dns_sans=["pi.local"]).ok
    st = pki.pki_status(svc._paths)
    assert st["client_ca"]["subject"] == f"CN={cn}" and len(cn) <= 64
    assert st["server_ca"]["subject"] == "CN=LHPC Server TLS CA"


def test_webserver_log_tail_reads_nginx_logs(tmp_path):
    from lhpc.core import runtime_fs
    svc = _svc_webserver_service(tmp_path)
    runtime_fs.mkdir(svc._paths, "logs")
    runtime_fs.atomic_write(svc._paths, svc._paths.under("logs", "nginx-error.log"),
                            "e1\ne2\n", 0o644)
    runtime_fs.atomic_write(svc._paths, svc._paths.under("logs", "nginx-access.log"),
                            "a1\na2\n", 0o644)
    ep, el = svc.webserver_log_tail("error")
    ap, al = svc.webserver_log_tail("access")
    assert ep.endswith("logs/nginx-error.log") and el == ["e1", "e2"]
    assert ap.endswith("logs/nginx-access.log") and al == ["a1", "a2"]
    # unknown selector degrades to the error log (never an arbitrary path)
    up, ul = svc.webserver_log_tail("../../etc/passwd")
    assert up.endswith("logs/nginx-error.log") and ul == ["e1", "e2"]


def test_controller_log_tail_files(tmp_path):
    # The controller's own logs are on-disk FILES (StandardOutput=append:), read like the nginx logs.
    from lhpc.core import runtime_fs
    svc = _svc_webserver_service(tmp_path)
    runtime_fs.mkdir(svc._paths, "logs")
    runtime_fs.atomic_write(svc._paths, svc._paths.under("logs", "lhpc-web.log"), "w1\nw2\n", 0o644)
    runtime_fs.atomic_write(svc._paths, svc._paths.under("logs", "lhpc-selfupdate.log"), "s1\n", 0o644)
    wp, wl = svc.controller_log_tail("web")
    sp, sl = svc.controller_log_tail("selfupdate")
    assert wp.endswith("logs/lhpc-web.log") and wl == ["w1", "w2"]
    assert sp.endswith("logs/lhpc-selfupdate.log") and sl == ["s1"]
    runtime_fs.atomic_write(svc._paths, svc._paths.under("logs", "lhpc-boot-restore.log"),
                            "b1\n", 0o644)
    bp, bl = svc.controller_log_tail("boot-restore")
    assert bp.endswith("logs/lhpc-boot-restore.log") and bl == ["b1"]
    # unknown source -> ("", []): an explicit immutable map, never aliased to another unit's log
    # (the web layer normalizes unknown selectors to "web" BEFORE calling).
    assert svc.controller_log_tail("bogus") == ("", [])
    assert svc.controller_log_tail("web", 10 ** 9)[1] == ["w1", "w2"]
    assert svc.controller_log_tail("web", "oops")[1] == ["w1", "w2"]


def test_controller_log_tail_missing_and_symlink(tmp_path):
    import os
    from lhpc.core import runtime_fs
    svc = _svc_webserver_service(tmp_path)
    p, lines = svc.controller_log_tail("web")                 # missing -> resolved path + empty
    assert p.endswith("logs/lhpc-web.log") and lines == []
    runtime_fs.mkdir(svc._paths, "logs")
    (tmp_path / "secret.txt").write_text("TOP SECRET\n")
    os.symlink(tmp_path / "secret.txt", tmp_path / "logs" / "lhpc-web.log")
    assert svc.controller_log_tail("web")[1] == []            # symlink not followed


def test_webserver_init_default_sans_match_endpoint(tmp_path):
    # First-run init with NO SANs must produce a cert whose SANs match the advertised
    # https://127.0.0.1:8443/ endpoint: DNS 'localhost' + IP '127.0.0.1', persisted to desired config.
    from cryptography import x509
    svc = _svc_webserver_service(tmp_path)
    assert svc.webserver_init().ok
    cfg = svc.config().webserver
    assert cfg.dns_sans == ("localhost",) and cfg.ip_sans == ("127.0.0.1",)     # persisted
    cert = x509.load_pem_x509_certificate(
        (tmp_path / "config" / "tls" / "server" / "server.crt").read_bytes())
    san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert "localhost" in san.get_values_for_type(x509.DNSName)
    assert "127.0.0.1" in [str(i) for i in san.get_values_for_type(x509.IPAddress)]
    # tls-renew preserves both SANs
    assert svc.webserver_tls_renew().ok
    cert2 = x509.load_pem_x509_certificate(
        (tmp_path / "config" / "tls" / "server" / "server.crt").read_bytes())
    san2 = cert2.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert "localhost" in san2.get_values_for_type(x509.DNSName)
    assert "127.0.0.1" in [str(i) for i in san2.get_values_for_type(x509.IPAddress)]


def test_webserver_log_tail_line_count_is_clamped(tmp_path):
    from lhpc.core import runtime_fs
    svc = _svc_webserver_service(tmp_path)
    runtime_fs.mkdir(svc._paths, "logs")
    runtime_fs.atomic_write(svc._paths, svc._paths.under("logs", "nginx-error.log"), "x\n", 0o644)
    assert svc.webserver_log_tail("error", 10 ** 9)[1] == ["x"]     # absurd count clamped, no crash
    assert svc.webserver_log_tail("error", -5)[1] == ["x"]          # negative clamped to >=1
    assert svc.webserver_log_tail("error", "oops")[1] == ["x"]      # non-int -> default, no raise


def test_webserver_log_tail_missing_and_symlink(tmp_path):
    import os
    from lhpc.core import runtime_fs
    svc = _svc_webserver_service(tmp_path)
    # missing file -> resolved path, empty tail (no crash)
    p, lines = svc.webserver_log_tail("error")
    assert p.endswith("logs/nginx-error.log") and lines == []
    # a symlinked log leaf is refused (empty), never followed
    runtime_fs.mkdir(svc._paths, "logs")
    (tmp_path / "secret.txt").write_text("TOP SECRET\n")
    os.symlink(tmp_path / "secret.txt", tmp_path / "logs" / "nginx-error.log")
    p2, lines2 = svc.webserver_log_tail("error")
    assert lines2 == []                                   # symlink not followed


def test_configure_validates(tmp_path):
    svc = _svc_webserver_service(tmp_path)
    assert not svc.webserver_configure(access_mode="bogus").ok
    assert not svc.webserver_configure(allowed_cidrs=["nope"]).ok
    ok = svc.webserver_configure(dns_sans=["pi.local"], port=8443)
    assert ok.ok and svc.config().webserver.dns_sans == ("pi.local",)


DANGER = ["--confirm-phrase", "enable-remote-danger"]
EXPOSED = {"bind": "0.0.0.0", "remote_exposed": True, "access_mode": "auth-everywhere", "allowed_cidrs": ["192.168.0.0/24"]}
LOOPBACK, OPEN = {**EXPOSED, "bind": "127.0.0.1"}, {**EXPOSED, "access_mode": "no-auth"}


def _saved_console(monkeypatch, tmp_path, saved):
    """The settings file with `saved` in it."""
    _env(monkeypatch, tmp_path)
    save_webserver_config(Paths(runtime_root=tmp_path), **saved)
    return tmp_path / "config" / "local.toml"


@pytest.mark.parametrize("saved, asked", [
    (EXPOSED, ["--access-mode", "no-auth"]),
    ({**EXPOSED, "allowed_cidrs": ["0.0.0.0/0"]}, ["--access-mode", "no-auth"]),
    ({**OPEN, "bind": "127.0.0.1"}, ["--bind", "0.0.0.0"]),
    (LOOPBACK, ["--bind", "0.0.0.0", "--access-mode", "no-auth"]),
], ids=["no-auth", "no-auth, public range", "bind", "both"])
def test_cli_configure_opens_a_console_without_client_authentication_only_with_the_strong_phrase(
        monkeypatch, tmp_path, capsys, saved, asked):
    toml = _saved_console(monkeypatch, tmp_path, saved)
    before = toml.read_bytes()
    for phrase in ([], ["--confirm-phrase", "enable-remote"]):
        assert main(["webserver", "configure", *asked, *phrase]) == 1 and toml.read_bytes() == before
        assert " ".join(DANGER) in capsys.readouterr().out
    assert main(["webserver", "configure", *asked, *DANGER]) == 0
    now = load_config(Paths(runtime_root=tmp_path)).webserver
    assert (now.bind, now.access_mode, now.remote_exposed) == ("0.0.0.0", "no-auth", True)


@pytest.mark.parametrize("saved, asked, changed", [
    ({"port": 8443}, ["--access-mode", "no-auth"], {"access_mode": "no-auth"}),
    ({"bind": "0.0.0.0"}, ["--access-mode", "no-auth"], {"access_mode": "no-auth"}),
    (LOOPBACK, ["--access-mode", "no-auth"], {"access_mode": "no-auth"}),
    (LOOPBACK, ["--bind", " 127.0.0.1 ", "--access-mode", "no-auth"], {"access_mode": "no-auth"}),
    (OPEN, ["--port", "9443"], {"port": 9443}),
    (EXPOSED, ["--port", "9443"], {"port": 9443}),
    (OPEN, ["--access-mode", "auth-everywhere"], {"access_mode": "auth-everywhere"}),
], ids=["this box only", "not exposed", "exposed, bind loopback", "loopback with blanks", "open already",
        "with certificates", "closing it"])
def test_cli_configure_saves_every_other_change_without_a_phrase(monkeypatch, tmp_path, saved, asked, changed):
    _saved_console(monkeypatch, tmp_path, saved)
    before = load_config(Paths(runtime_root=tmp_path)).webserver
    after = dataclasses.replace(before, **changed)
    assert main(["webserver", "configure", *asked]) == 0 and after != before
    assert load_config(Paths(runtime_root=tmp_path)).webserver == after


def test_configure_judges_the_settings_another_save_left_a_moment_ago(monkeypatch, tmp_path):
    svc, paths = _svc_webserver_service(tmp_path), Paths(runtime_root=tmp_path)
    save_webserver_config(paths, **{**EXPOSED, "remote_exposed": False})
    assert not svc.config().webserver.remote_exposed
    lock, others = config.config_lock, [lambda: save_webserver_config(paths, remote_exposed=True)]

    def the_other_save_first(*args, **kw):
        if others:
            others.pop()()
        return lock(*args, **kw)
    monkeypatch.setattr(config, "config_lock", the_other_save_first)
    assert not svc.webserver_configure(access_mode="no-auth").ok and not others
    now = load_config(paths).webserver
    assert (now.remote_exposed, now.access_mode) == (True, "auth-everywhere")


def test_what_only_saves_or_renews_names_the_apply_and_runs_no_nginx(tmp_path, monkeypatch):
    svc = _svc_webserver_service(tmp_path)
    monkeypatch.setattr(svc, "webserver_apply", lambda: pytest.fail("the command line applies nothing by itself"))
    apply, verify = "lhpc webserver apply", "lhpc webserver verify"

    def done(result):
        assert result.ok, result.summary
        return result
    assert done(svc.webserver_init()).next_commands[:2] == [verify, apply]
    assert done(svc.webserver_configure(port=8444)).next_commands == [apply, verify]
    off = done(svc.webserver_disable_remote())
    assert off.next_commands == [apply, verify] and "until you apply" in off.summary
    assert done(svc.webserver_tls_renew()).next_commands == [apply]


def _capture_certs(monkeypatch):
    """Record every issue_server_cert(**kwargs) instead of doing real crypto."""
    from lhpc.core import pki as _pki
    calls = []
    monkeypatch.setattr(_pki, "issue_server_cert",
                        lambda paths, **kw: calls.append(kw) or {"ok": True})
    return calls


def test_expose_adds_the_lan_ip_san_and_reissues_the_cert(tmp_path, monkeypatch):
    # THE FIX: nothing used to persist the LAN IP, so a remote browser got a 400 (unknown Host) and
    # a certificate name mismatch.
    from lhpc.core import webserver as _ws
    monkeypatch.setattr(_ws, "local_ip", lambda: "192.168.178.66")
    calls = _capture_certs(monkeypatch)
    svc = _svc_webserver_service(tmp_path)
    res = svc.webserver_expose(["192.168.0.0/24"], confirm=True)
    assert res.ok
    assert svc.config().webserver.ip_sans == ("192.168.178.66",)
    assert calls and calls[-1]["ip_sans"] == ["192.168.178.66"]
    assert any("192.168.178.66 added to ip_sans" in d for d in res.details)


def test_expose_issues_the_cert_from_disk_not_an_in_memory_union(tmp_path, monkeypatch):
    """The cert must be issued from config RE-READ after the SAN write, never from the in-memory
    list we just built. `self.config()` is memoized, so the second `_invalidate_config()` is what
    makes the certificate describe what is actually persisted.

    Discriminator: a concurrent writer lands an extra ip_sans entry immediately after our SAN write.
    An implementation that passes its own `[*cfg.ip_sans, ip]` to issue_server_cert loses it; one
    that re-reads disk does not.
    """
    from lhpc.core import config as _config, webserver as _ws
    monkeypatch.setattr(_ws, "local_ip", lambda: "10.0.0.9")
    calls = _capture_certs(monkeypatch)
    svc = _svc_webserver_service(tmp_path)
    real_save = _config.save_webserver_config
    state = {"injected": False}

    def _save(paths, **kw):
        out = real_save(paths, **kw)
        if kw.get("ip_sans") and not state["injected"]:      # right after OUR san write
            state["injected"] = True
            real_save(paths, ip_sans=[*kw["ip_sans"], "172.16.0.5"])
        return out

    monkeypatch.setattr(_config, "save_webserver_config", _save)
    assert svc.webserver_expose(["192.168.0.0/24"], confirm=True).ok
    assert set(calls[-1]["ip_sans"]) == {"10.0.0.9", "172.16.0.5"}     # read from disk
    assert set(svc.config().webserver.ip_sans) == {"10.0.0.9", "172.16.0.5"}


def test_expose_is_a_no_op_when_the_ip_is_already_a_san(tmp_path, monkeypatch):
    from lhpc.core import webserver as _ws
    monkeypatch.setattr(_ws, "local_ip", lambda: "192.168.178.66")
    calls = _capture_certs(monkeypatch)
    svc = _svc_webserver_service(tmp_path)
    assert svc.webserver_configure(ip_sans=["192.168.178.66"]).ok
    res = svc.webserver_expose(["192.168.0.0/24"], confirm=True)
    assert res.ok and not calls                       # no pointless cert churn
    assert any("already an IP SAN" in d for d in res.details)


def test_expose_discloses_when_the_lan_ip_is_unknown(tmp_path, monkeypatch):
    from lhpc.core import webserver as _ws
    monkeypatch.setattr(_ws, "local_ip", lambda: "")   # loopback-only host / undeterminable
    calls = _capture_certs(monkeypatch)
    svc = _svc_webserver_service(tmp_path)
    res = svc.webserver_expose(["192.168.0.0/24"], confirm=True)
    assert res.ok and not calls
    assert svc.config().webserver.ip_sans == ()
    assert any("could not be determined" in d for d in res.details)


def test_expose_survives_an_uninitialized_pki(tmp_path, monkeypatch):
    # The exposure config is already persisted; a cert reissue failure must NOT fail it, and must
    # never be silent.
    from lhpc.core import pki as _pki, webserver as _ws
    monkeypatch.setattr(_ws, "local_ip", lambda: "192.168.178.66")
    def _boom(paths, **kw):
        raise _pki.PKIError("server TLS CA not initialized")
    monkeypatch.setattr(_pki, "issue_server_cert", _boom)
    svc = _svc_webserver_service(tmp_path)
    res = svc.webserver_expose(["192.168.0.0/24"], confirm=True)
    assert res.ok                                      # exposure stands
    assert svc.config().webserver.remote_exposed is True
    assert svc.config().webserver.ip_sans == ("192.168.178.66",)
    assert any("NOT reissued" in d for d in res.details)
    assert any("lhpc webserver init" in d for d in res.details)


def test_a_replacement_certificate_that_fails_stops_the_apply(tmp_path, monkeypatch):
    # The console is open to one network; the Apply adds the box's own address, which the installed certificate lacks.
    monkeypatch.setattr(webserver, "local_ip", lambda: "192.168.178.66")
    svc = _console_apply(tmp_path, access_mode="auth-everywhere")
    paths, wanted = svc._paths, dict(bind="0.0.0.0", allowed_cidrs=["192.168.178.0/24"], confirm=True)
    due = svc.webserver_configure_apply(**wanted).data["replacement"]["digest"]
    live, applied, names = webserver.live_config(paths), webserver.read_applied(paths), pki.server_cert_names(paths)

    def fails(*a, **k):
        raise pki.PKIError("the CA key cannot be read")
    with monkeypatch.context() as m:
        m.setattr(pki, "issue_server_cert", fails)
        r = svc.webserver_configure_apply(**wanted, replace_digest=due)
    assert not r.ok and "not applied" in r.summary and "the CA key cannot be read" in r.summary
    assert any("lhpc webserver tls-renew" in d for d in r.details)
    assert (webserver.live_config(paths), webserver.read_applied(paths), pki.server_cert_names(paths)) == (live, applied, names)
    assert load_config(paths).webserver.allowed_cidrs == ("192.168.178.0/24",)         # saved: the page asks for the Apply

    assert svc.webserver_tls_renew(accept_unverified=True).ok and svc.webserver_apply().ok       # the way out it names
    assert "192.168.178.66" in pki.server_cert_names(paths)[1][1] and webserver.live_config(paths) != live


@pytest.mark.parametrize("told", ["by its sockets", "by its config file"])        # the console's unit cannot read the sockets
def test_reset_without_a_record_sees_the_port_nginx_still_has(tmp_path, told):
    # Saved: 9555, never applied. nginx has 9443 open. Another user's programs hold 8443 and 9555.
    other = os.getuid() + 1
    save_webserver_config(paths := Paths(runtime_root=tmp_path), port=9555, bind="0.0.0.0", remote_exposed=True,
                          allowed_cidrs=["192.168.0.0/24"])
    _live_master(paths)
    webserver.promote_config(paths, "server {\n    listen 0.0.0.0:9443 ssl;\n}\n" if told == "by its config file" else "")
    fake = FakeSystem(commands=_apply_cmds(paths), listeners=[
        Listener("ipv4", "0.0.0.0", 9443, 1, uid=os.getuid()), Listener("ipv4", "127.0.0.1", 8443, 2, uid=other),
        Listener("ipv4", "127.0.0.1", 9555, 3, uid=other)])
    fake.owner_incomplete = {1} if told == "by its config file" else set()
    r = ControllerService(system=fake.system, paths=paths).webserver_reset_defaults()
    assert not r.ok and "STILL bound remotely" in r.summary and "stays on port 9443" in r.summary, r.summary
    assert load_config(paths).webserver.port == 9443


def test_reset_that_nginx_refuses_keeps_every_saved_setting(tmp_path):
    # A console and a stack page on http; the box has no certificate, which the defaults (https) need.
    network = dict(scheme="http", access_mode="no-auth", allowed_cidrs=["192.168.0.0/24"])
    save_webserver_config(paths := Paths(runtime_root=tmp_path), bind="0.0.0.0", remote_exposed=True, **network)
    config.save_stackweb_config(paths, "meshcom@r1", mode="public", port=9101, **network)
    _live_master(paths)
    local = paths.runtime_root / "config" / "local.toml"
    before = local.read_bytes()
    fake = FakeSystem(commands={**_apply_cmds(paths), ("nginx", "-t", "-c", _staged(paths)): CR(
        1, "", "nginx: [emerg] cannot load certificate")})
    r = ControllerService(system=fake.system, paths=paths).webserver_reset_defaults()
    assert not r.ok and "nothing was reset" in r.summary and "cannot load certificate" in r.summary
    assert "lhpc webserver init" in r.summary                      # the console's page shows the summary alone
    assert local.read_bytes() == before and not _reloaded(fake, paths)


@pytest.mark.parametrize("harm, way_out", [("damaged", "tls-renew"), ("gone", "tls-renew"), ("none", "")])
def test_a_refused_reset_never_sends_a_box_with_a_pki_to_init(tmp_path, harm, way_out):
    # `init` would void every device certificate; `tls-renew` makes a new server certificate with the CA that is there.
    paths = _svc(tmp_path)._paths
    assert ControllerService(system=FakeSystem().system, paths=paths).webserver_init(dns_sans=["pi.local"]).ok
    [crt] = paths.runtime_root.rglob("server.crt")
    crt.write_bytes(b"") if harm == "damaged" else crt.unlink() if harm == "gone" else None
    _live_master(paths)
    fake = FakeSystem(commands={**_apply_cmds(paths), ("nginx", "-t", "-c", _staged(paths)): CR(1, "", "nginx: [emerg] no")})
    r = ControllerService(system=fake.system, paths=paths).webserver_reset_defaults()
    assert not r.ok and "nothing was reset" in r.summary
    assert ("webserver tls-renew" in r.summary, "webserver init" in r.summary) == (bool(way_out), False)


def test_reset_on_a_box_without_nginx_saves_the_defaults(tmp_path):
    save_webserver_config(paths := Paths(runtime_root=tmp_path), port=9555, bind="0.0.0.0", remote_exposed=True,
                          allowed_cidrs=["192.168.0.0/24"])
    r = ControllerService(system=FakeSystem().system, paths=paths).webserver_reset_defaults()
    saved = load_config(paths).webserver
    assert not r.ok and "defaults saved" in r.summary and "nginx is not installed" in r.summary, r.summary
    assert (saved.bind, saved.port, saved.remote_exposed) == ("127.0.0.1", 8443, False)


@pytest.mark.parametrize("limit, refused, taken", [("1024\n", 443, 1024), ("80\n", 79, 443), (None, 1023, 1024)],
                         ids=["the usual limit", "a lower limit", "no limit to read"])
def test_a_console_port_that_needs_root_rights_is_refused(tmp_path, monkeypatch, limit, refused, taken):
    # The certificate lacks the box's address: the port is refused before the question about a new certificate.
    monkeypatch.setattr(webserver, "local_ip", lambda: "192.168.178.66")
    svc = _console_apply(tmp_path / "root", access_mode="auth-everywhere")
    monkeypatch.setattr(config, "LOWEST_PORT_FILE", tmp_path / "limit")
    if limit:
        (tmp_path / "limit").write_text(limit)
    for r in (svc.webserver_configure_apply(port=refused, confirm=True), svc.webserver_configure(port=refused)):
        assert not r.ok and f"port {refused} needs root rights" in " ".join([r.summary, *r.details]), r.summary
    assert load_config(svc._paths).webserver.port == 8443
    assert svc.webserver_configure(port=taken).ok and load_config(svc._paths).webserver.port == taken


def test_reset_does_not_keep_the_console_on_a_port_that_needs_root_rights(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "LOWEST_PORT_FILE", tmp_path / "none")
    paths = Paths(runtime_root=tmp_path)
    save_webserver_config(paths, port=9555)
    local = tmp_path / "config" / "local.toml"
    local.write_text(local.read_text().replace("9555", "443"))                 # saved by an older LHPC
    held = [Listener("ipv4", "127.0.0.1", 8443, 5, uid=os.getuid() + 1)]
    r = ControllerService(system=FakeSystem(listeners=held).system, paths=paths).webserver_reset_defaults()
    assert not r.ok and load_config(paths).webserver.port == 8443, r.summary


def test_expose_does_not_call_an_open_console_loopback_only(tmp_path):
    res = _console_apply(tmp_path).webserver_expose(["10.0.0.0/24"], confirm=True, confirm_public=True,
                                                    replace_certificate=True)
    assert res.ok and "0.0.0.0:8443" in res.summary and "loopback" not in res.summary


def test_expose_gating(tmp_path):
    svc = _svc_webserver_service(tmp_path)
    assert not svc.webserver_expose([], confirm=True).ok                       # no CIDR
    assert not svc.webserver_expose(["192.168.0.0/24"]).ok                     # no confirm
    # public route needs elevated confirmation
    assert not svc.webserver_expose(["0.0.0.0/0"], confirm=True).ok
    assert svc.webserver_expose(["0.0.0.0/0"], confirm=True, confirm_public=True).ok
    assert svc.config().webserver.remote_exposed is True
    # no-auth remote also needs elevated confirmation
    assert svc.webserver_disable_remote().ok
    assert not svc.webserver_expose(["192.168.0.0/24"], access_mode="no-auth", confirm=True).ok
    assert svc.webserver_expose(["192.168.0.0/24"], access_mode="no-auth",
                                confirm=True, confirm_public=True).ok


def test_disable_remote_and_reset_preserve_pki(tmp_path):
    svc = _svc_webserver_service(tmp_path)
    assert svc.webserver_init(dns_sans=["pi.local"]).ok
    assert svc.webserver_cert_issue("laptop", "pw").ok
    assert svc.webserver_expose(["192.168.0.0/24"], confirm=True, replace_certificate=True).ok
    assert svc.config().webserver.remote_exposed is True
    r = svc.webserver_reset_defaults()
    # Without a running nginx master (FakeSystem has no nginx) cessation cannot be proven, so
    # reset is truthfully NOT ok — but the DESIRED reset is applied and PKI preserved (below).
    assert not r.ok and "not proven off" in r.summary, r.summary
    cfg = svc.config().webserver
    assert cfg.remote_exposed is False and cfg.bind == "127.0.0.1" and cfg.allowed_cidrs == ()
    # PKI + client inventory preserved by reset
    assert pki.pki_status(svc._paths)["server_ca"]["present"]
    assert any(c["label"] == "laptop" for c in pki.list_client_certs(svc._paths))


def test_cert_lifecycle(tmp_path):
    svc = _svc_webserver_service(tmp_path)
    assert svc.webserver_init().ok
    issued = svc.webserver_cert_issue("tablet", "pw")
    assert issued.ok and issued.data["label"] == "tablet"
    assert any(c["label"] == "tablet" for c in svc.webserver_cert_list().data["certs"])
    rev = svc.webserver_cert_revoke("tablet")
    assert rev.ok and rev.summary.startswith("revoked 'tablet';")  # rule-10: a sentence for people (rule B2); no typed field carries it
    assert svc.webserver_cert_discard_export("tablet").ok


def test_verify_uses_runner(tmp_path):
    svc0 = _svc_webserver_service(tmp_path)
    assert svc0.webserver_init(dns_sans=["pi.local"]).ok
    conf_path = str(svc0._paths.under(*webserver.NGINX_CONF_STAGED))
    fake = FakeSystem(commands={
        ("nginx", "-v"): CommandResult(0, "", "nginx/1.24"),
        ("nginx", "-t", "-c", conf_path): CommandResult(0, "", "successful"),
    }, listeners=[Listener("ipv4", "127.0.0.1", 8443, 1)])   # live loopback console (exact scope)
    svc = ControllerService(system=fake.system, paths=svc0._paths)
    r = svc.webserver_verify()
    assert r.ok and r.data["checks"]["nginx_config_valid"] == "ok"
    # cached-only monitor reflects it, never inferring active
    mon = svc.webserver_monitor().data
    assert mon["last_verified"] == r.data["checked_at"]
    assert mon["effective"]["remote_listener"] is False


def test_no_auth_elevation_offers_the_authenticated_alternative(tmp_path):
    """Refusing a no-auth remote listener must not leave the danger phrase as the only visible way
    forward: the operator usually wants the listener AUTHENTICATED (live-found — the documented
    proxy recipe hit this, and waiving it would have published meshtasticd's UI unauthenticated)."""
    plan = {"remote": True, "danger": "elevated", "public": False, "no_auth": True,
            "cleartext": False, "problems": []}
    miss = ControllerService._exposure_missing(plan, confirm=False, confirm_public=False,
                                               cidr_flag="--cidr <net>")
    assert any("enable-remote-danger" in m for m in miss)
    assert any("--auth local-open-remote-auth" in m for m in miss)

    public = {**plan, "no_auth": False, "public": True}
    miss = ControllerService._exposure_missing(public, confirm=False, confirm_public=False,
                                               cidr_flag="--cidr <net>")
    assert not any("--auth" in m for m in miss)      # a public range is not an auth problem


def test_allowed_gate_warning_survives_every_outcome(tmp_path, monkeypatch):
    """An ALLOWED gate can still warn (exposure reduced, firewall scripts not regenerated). That
    warning and its remedy must reach the operator on whatever the operation returns — success or
    failure — or they act on a stale apply script with no hint why."""
    svc = _svc(tmp_path)
    warn = "exposure reduced, but the firewall scripts could not be regenerated (EACCES)"
    monkeypatch.setattr(ControllerService, "firewall_gate_activation",
                        lambda self, ports, hint="x": (True, warn, ["lhpc firewall --script"]))
    monkeypatch.setattr("lhpc.core.webserver.nginx_installed", lambda system: True)

    for inner in (ActionResult(True, "applied and reloaded"),
                  ActionResult(False, "nginx reload failed", next_commands=["lhpc webserver logs"])):
        monkeypatch.setattr(ControllerService, "_webserver_apply_after_gate",
                            lambda self, *_, r=inner: r)
        res = svc.webserver_apply()
        assert res.ok is inner.ok                                  # verdict untouched
        assert warn in res.details                                 # warning carried
        assert "lhpc firewall --script" in res.next_commands       # remedy carried
        assert all(c in res.next_commands for c in inner.next_commands)   # originals kept

    monkeypatch.setattr(ControllerService, "firewall_gate_activation",
                        lambda self, ports, hint="x": (True, "", []))
    monkeypatch.setattr(ControllerService, "_webserver_apply_after_gate",
                        lambda self, *_: ActionResult(True, "applied and reloaded"))
    res = svc.webserver_apply()
    assert res.ok and res.details == [] and res.next_commands == []   # silent gate stays silent


def test_verify_fails_when_the_console_is_not_serving(tmp_path):
    """`verify` validated config, nginx presence, PKI and `nginx -t` — but never that
    the thing nginx proxies to is alive. With the console unit failed and every page
    answering 502 it still reported "webserver verified": a live-probing command
    handing out a false green."""
    svc0 = _svc_webserver_corrections(tmp_path); assert svc0.webserver_init(dns_sans=["pi.local"]).ok
    paths = svc0._paths
    staged = _staged_webserver_corrections(paths)
    unit = ("systemctl", "--user", "is-active", "--quiet", "lhpc-web.service")
    base = {("nginx", "-v"): CR(0, "", ""), ("nginx", "-t", "-c", staged): CR(0, "", "ok")}

    dead = FakeSystem(commands={**base, unit: CR(3, "", "")})
    res = ControllerService(system=dead.system, paths=paths).webserver_verify()
    assert res.ok is False and "console_running" in res.summary
    assert res.data["checks"]["console_running"] == "failed"

    alive = FakeSystem(commands={**base, unit: CR(0, "", "")})
    res2 = ControllerService(system=alive.system, paths=paths).webserver_verify()
    assert res2.data["checks"]["console_running"] == "ok"


def test_console_verify_reports_the_serving_console_running(tmp_path, web, csrf, monkeypatch):
    """F16: Verify sent from the console flagged console_running as an issue. The console's own
    sandbox denies it the user bus (lhpc-web.service InaccessiblePaths=%t/bus %t/systemd/private), so
    `systemctl --user is-active` always fails there; the request being answered is the proof."""
    paths = _paths(tmp_path)
    _pki_full(paths)
    conf_path = str(paths.under(*webserver.NGINX_CONF_STAGED))
    unit = ("systemctl", "--user", "is-active", "--quiet", "lhpc-web.service")
    denied = CR(1, "", "Failed to connect to bus: Operation not permitted")     # what the sandbox answers
    svc = ControllerService(system=FakeSystem(commands={**_fake(conf_path).commands, unit: denied}).system,
                            paths=paths)
    monkeypatch.setattr(webserver, "listener_scope", lambda system, port: "loopback")   # the fake has no /proc
    c = web(service_factory=lambda: svc)
    r = c.post("/webserver/verify", data={"_csrf": csrf(c)})
    assert r.status_code in (302, 303)
    shown = c.get(r.headers["Location"]).get_data(as_text=True)
    assert "console_running" not in shown, "the serving console reported as an issue"
    assert "webserver verified" in shown                                        # the green summary
    assert webserver.read_evidence(paths)["checks"]["console_running"] == "ok"  # persisted as shown
    assert svc.webserver_verify().data["checks"]["console_running"] == "failed"   # outside the console: probed


def test_a_cidr_set_covering_the_whole_internet_is_public_not_lan():
    # `0.0.0.0/1` + `128.0.0.0/1` IS the whole IPv4 internet, but neither entry is a default
    # route — so a per-entry `/0` test called it a restricted LAN, skipping the elevated
    # confirmation and letting it read as safely scoped. The SET has to be judged.
    from lhpc.core.webserver import cidr_set_is_public
    assert cidr_set_is_public(["0.0.0.0/1", "128.0.0.0/1"]) is True
    assert cidr_set_is_public(["::/1", "8000::/1"]) is True          # IPv6 complement
    assert cidr_set_is_public(["0.0.0.0/0"]) is True                 # still caught
    assert cidr_set_is_public(["10.42.0.0/24"]) is False
    assert cidr_set_is_public(["192.168.1.0/24", "10.0.0.0/8"]) is False
    assert cidr_set_is_public([]) is False
    # A family is judged on its OWN: all of IPv6 is public even beside a narrow IPv4 entry.
    assert cidr_set_is_public(["10.0.0.0/8", "::/0"]) is True


def test_whole_internet_cidr_set_demands_the_elevated_confirmation():
    # The policy consequence of the above: `danger` must elevate, as it does for 0.0.0.0/0.
    from lhpc.core.webserver import plan_exposure
    from lhpc.core.config import WebserverConfig
    import dataclasses as dc
    base = WebserverConfig()
    cfg = dc.replace(base, remote_exposed=True, bind="0.0.0.0", scheme="https",
                     access_mode="auth-everywhere",
                     allowed_cidrs=("0.0.0.0/1", "128.0.0.0/1"))
    plan = plan_exposure(cfg)
    assert plan["public"] is True and plan["danger"] == "elevated"
    lan = dc.replace(cfg, allowed_cidrs=("192.168.0.0/24",))
    assert plan_exposure(lan)["public"] is False


# ---- DESIRED vs APPLIED nginx policy ------------------------------------------------------
#
# Saving is not applying. Every field the console pill colours — bind, port, scheme, access mode,
# allowed CIDRs — is written by a Save and only reaches nginx at Apply, while the OLD listener
# keeps serving the OLD policy. Rendering the saved policy against that live listener turned
# "I intend to lock this down" into "it is locked down".

def _console_apply(tmp_path, *, port=8443, listen_port=None, **ws):
    """Apply an exposed console config and return the service, with the applied snapshot recorded.
    The live listener is 0.0.0.0:`listen_port or port`, so the apply's listener gate passes."""
    from lhpc.core import config as cfgmod
    svc0 = _svc(tmp_path)
    svc0.webserver_init(dns_sans=["pi.local"])
    paths = svc0._paths
    fields = {"access_mode": "no-auth", "allowed_cidrs": ["192.168.1.0/24"], "scheme": "https"}
    cfgmod.save_webserver_config(paths, bind="0.0.0.0", port=port, remote_exposed=True,
                                 **{**fields, **ws})
    runtime_fs.mkdir(paths, "state", "run")
    runtime_fs.write_marker(paths, paths.under(*webserver.NGINX_PID), str(os.getpid()))
    fake = FakeSystem(commands={
        ("nginx", "-v"): CommandResult(0, "", "nginx/1.24"),
        ("nginx", "-t", "-c", _staged(paths)): CommandResult(0, "", "successful"),
        ("nginx", "-s", "reload", "-c", _conf(paths)): CommandResult(0, "", ""),
    }, listeners=[Listener("ipv4", "0.0.0.0", listen_port or port, 1)])
    svc = ControllerService(system=fake.system, paths=paths)
    assert svc.webserver_apply().ok
    return svc


def _sec(svc):
    return svc.webserver_monitor().data["posture"]["sec_level"]


def test_apply_records_the_activated_policy_and_verify_never_advances_it(tmp_path):
    from lhpc.core import config as cfgmod
    svc = _console_apply(tmp_path)
    applied = webserver.read_applied(svc._paths)["console"]
    assert applied["access_mode"] == "no-auth" and applied["port"] == 8443
    assert applied["scheme"] == "https" and applied["allowed_cidrs"] == ["192.168.1.0/24"]
    # Saving a stronger policy and VERIFYING it must not move the applied record: verify proves
    # the desired config is VALID, which says nothing about nginx having loaded it.
    cfgmod.save_webserver_config(svc._paths, access_mode="auth-everywhere")
    svc._invalidate_config()
    assert svc.webserver_verify().ok
    assert webserver.read_applied(svc._paths)["console"]["access_mode"] == "no-auth"


@pytest.mark.parametrize("field,value", [
    ("access_mode", "auth-everywhere"),          # stronger auth, not applied
    ("scheme", "http"),                          # (http over a live https listener)
    ("allowed_cidrs", ["192.168.1.5/32"]),       # narrower sources, not applied
    ("bind", "127.0.0.1"),                       # narrower bind, not applied
])
def test_a_saved_narrowing_cannot_improve_the_live_console(tmp_path, field, value):
    from lhpc.core import config as cfgmod
    svc = _console_apply(tmp_path)
    assert _sec(svc) == "bad"                    # applied: exposed + no-auth
    cfgmod.save_webserver_config(svc._paths, **{field: value},
                                 **({"remote_exposed": False} if field == "bind" else {}))
    svc._invalidate_config()
    assert svc.webserver_verify().ok is (field != "bind")   # changes nothing; a loopback bind is a listener mismatch
    assert _sec(svc) == "bad", f"saving {field} improved a listener nginx never rebound"


def test_saving_https_over_a_live_http_console_does_not_improve_it(tmp_path):
    # `http` cannot do client-cert auth, so a cleartext console is necessarily no-auth. Save the
    # WHOLE green policy at once (https + auth-everywhere): desired is now impeccable and the live
    # listener is still cleartext and unauthenticated, which is what the pill must say.
    from lhpc.core import config as cfgmod
    svc = _console_apply(tmp_path, scheme="http")
    assert _sec(svc) == "bad" and svc.webserver_monitor().data["posture"]["scheme"] == "http"
    cfgmod.save_webserver_config(svc._paths, scheme="https", access_mode="auth-everywhere")
    svc._invalidate_config()
    post = svc.webserver_monitor().data["posture"]
    assert post["sec_level"] == "bad"            # the live listener still speaks cleartext http
    assert post["scheme"] == "http"              # ...and the pill names the APPLIED scheme


def test_only_a_successful_apply_lets_the_console_posture_improve(tmp_path):
    from lhpc.core import config as cfgmod
    svc = _console_apply(tmp_path)
    cfgmod.save_webserver_config(svc._paths, access_mode="auth-everywhere")
    svc._invalidate_config()
    assert _sec(svc) == "bad"
    assert svc.webserver_apply().ok               # NOW it is really loaded
    assert webserver.read_applied(svc._paths)["console"]["access_mode"] == "auth-everywhere"
    assert _sec(svc) == "ok"


def test_a_saved_port_move_does_not_lose_the_still_live_old_listener(tmp_path):
    # The worst shape of the same bug: after saving a new port the monitor probed ONLY the new
    # port, found nothing, and reported "absent" — the old exposed no-auth listener vanished from
    # the panel entirely instead of being represented as the exposure it still is.
    from lhpc.core import config as cfgmod
    svc = _console_apply(tmp_path, port=8443)
    cfgmod.save_webserver_config(svc._paths, port=8500, bind="127.0.0.1", remote_exposed=False)
    svc._invalidate_config()
    view = svc.webserver_monitor().data
    assert view["live_scope"] == "exposed"        # NOT "absent"
    assert view["live_port"] == 8443              # the port that is actually bound
    assert view["posture"]["sec_level"] == "bad"  # still an unauthenticated remote console


def test_a_live_exposed_console_with_no_applied_record_is_never_green(tmp_path):
    # Missing / old / malformed applied snapshot means the protecting policy is UNKNOWN. An
    # unknown policy behind a live exposed listener must fail closed, not inherit whatever the
    # desired config happens to say.
    from lhpc.core import config as cfgmod
    svc = _console_apply(tmp_path, access_mode="auth-everywhere")
    assert _sec(svc) == "ok"
    ev = webserver.read_evidence(svc._paths)
    webserver.write_evidence(svc._paths, {**{k: v for k, v in ev.items() if k != "schema"},
                                          "applied_snapshot": {"console": "not-a-dict"}})
    assert webserver.read_applied(svc._paths) == {}      # malformed => unknown
    assert _sec(svc) == "bad"
    cfgmod.save_webserver_config(svc._paths, allowed_cidrs=["192.168.1.0/24"])
    svc._invalidate_config()
    assert _sec(svc) == "bad"                            # desired cannot fill the gap


def test_a_live_loopback_console_is_still_local(tmp_path):
    # The containment rule must not turn every unapplied change red: a loopback socket cannot be
    # reached off-box whatever any policy says.
    from lhpc.core import config as cfgmod
    svc0 = _svc(tmp_path)
    assert svc0.webserver_init(dns_sans=["pi.local"]).ok
    fake = FakeSystem(listeners=[Listener("ipv4", "127.0.0.1", 8443, 1)])
    svc = ControllerService(system=fake.system, paths=svc0._paths)
    assert svc.webserver_monitor().data["live_scope"] == "loopback"
    assert _sec(svc) == "ok"
    cfgmod.save_webserver_config(svc._paths, access_mode="no-auth")   # saved, not applied
    svc._invalidate_config()
    assert _sec(svc) == "ok"                     # loopback: still local, still green


# ===== copy-paste fetch commands for the trust material (Linux PC host) =========================

def test_ws_fetch_commands_build_real_paste_ready_scp_lines(tmp_path, monkeypatch):
    """The Certificates section offers scp commands for the server trust and each issued .p12,
    built from the viewer-reached host and the REAL runtime root/user — paste, don't edit. A
    shell-hostile Host header yields NO commands, and an on-disk export whose name fails the
    label rule is never echoed into a shell-bound string."""
    import getpass

    from lhpc.adapters.web import app as web_app
    user = getpass.getuser()

    d = tmp_path / "config" / "tls" / "exports"
    d.mkdir(parents=True)
    (d / "handy.p12").write_bytes(b"x")
    (d / "bad name!.p12").write_bytes(b"x")            # fails the label rule -> excluded

    out = web_app._ws_fetch_commands("10.42.0.1", str(tmp_path))
    assert out["ca"] == (f"scp {user}@10.42.0.1:{tmp_path}/config/tls/server-ca/ca.crt "
                         "lhpc-server-ca.crt")
    assert list(out["p12"]) == ["handy"]

    # LIVE-FOUND: with active_labels set, a REVOKED cert's lingering export is NOT offered a
    # fetch command (matching the browser Download link, which hides for non-active certs).
    gated = web_app._ws_fetch_commands("10.42.0.1", str(tmp_path), active_labels=["other"])
    assert gated["p12"] == {}          # handy is on disk but not in the active set
    assert out["p12"]["handy"] == f"scp {user}@10.42.0.1:{tmp_path}/config/tls/exports/handy.p12 ."

    # Host allow-list: anything shell-hostile -> no commands at all.
    for bad in ("evil;rm -rf", "a b", "$(x)", ""):
        assert web_app._ws_fetch_commands(bad, str(tmp_path)) == {}
    # IPv6 literals are fine (bracketed by _url_host upstream).
    assert "ca" in web_app._ws_fetch_commands("[::1]", str(tmp_path))


def test_certificates_section_renders_the_fetch_boxes(tmp_path, monkeypatch, web):
    """Placement contract, in the RENDERED page: the server-trust copybox sits below the renew
    form, the per-cert box below the Issue form — each below where the thing it fetches is
    created. Asserted on what an operator sees, so rewriting the template (a loop instead of two
    macro calls, say) is free as long as the page still reads in that order."""
    from lhpc.core import pki as pkimod
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService

    (tmp_path / "config" / "stacks").mkdir(parents=True, exist_ok=True)
    (tmp_path / "config" / "tls" / "exports").mkdir(parents=True)
    (tmp_path / "config" / "tls" / "exports" / "handy.p12").write_bytes(b"x")
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    pkimod.init_server_ca(svc._paths)          # the CA copybox only exists once the CA does
    monkeypatch.setattr(pkimod, "list_client_certs",
                        lambda paths: [{"label": "handy", "state": "active",
                                        "serial": "ab", "not_after": "2099-01-01T00:00:00+00:00"}])
    page = web(service_factory=lambda: svc).get(
        "/stacks", headers={"X-LHPC-Peer": "remote"}).get_data(as_text=True)

    doc = parse(page)
    renew = next(b for b in doc.find("button") if b.text == "Renew server certificate")
    issue = next(lb for lb in doc.find("label") if lb.text == "Issue client cert")
    ca_box = doc.find("button", **{"data-copy": "ws-fetch-ca"})[0]
    p12_box = doc.find("button", **{"data-copy": "ws-fetch-p12-handy"})[0]
    init = next(b for b in doc.find("button") if b.text == "Initialize / recreate PKI")
    # UI-REORG c8 (L78): the CA box sits under Certificates › PKI, below the init form that creates the CA (was:
    # below the renew form, which is Server certificate now); the .p12 box under Client certificate, below Issue
    assert doc.index(init) < doc.index(ca_box) < doc.index(renew) < doc.index(issue) < doc.index(p12_box)

    # A cert with NO stored export explains itself rather than rendering nothing — live-found,
    # because an empty space is indistinguishable from a broken feature.
    (tmp_path / "config" / "tls" / "exports" / "handy.p12").unlink()
    bare = web(service_factory=lambda: svc).get(
        "/stacks", headers={"X-LHPC-Peer": "remote"}).get_data(as_text=True)
    assert "No stored" in bare and "Renew" in bare


def test_fetch_commands_render_in_every_serving_mode(tmp_path, monkeypatch, web):
    """The fetch copyboxes are operator conveniences (SSH user + paths for a box the operator
    already owns), NOT secret material — the scp still needs the operator's own SSH credentials
    to run. So they render in every serving mode, remote or loopback, regardless of the applied
    access policy. The one gate that stays is the .p12 box's active-cert requirement (a revoked
    or absent cert is never offered), covered by test_ws_fetch_commands_* above."""
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService

    (tmp_path / "config" / "stacks").mkdir(parents=True, exist_ok=True)
    (tmp_path / "config" / "tls" / "exports").mkdir(parents=True)
    (tmp_path / "config" / "tls" / "exports" / "handy.p12").write_bytes(b"x")
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    applied = {"mode": ""}

    from lhpc.core import pki as pkimod
    from lhpc.core import webserver as wsmod
    monkeypatch.setattr(wsmod, "read_applied", lambda paths: (
        {"console": {"access_mode": applied["mode"], "port": 8443,
                     "bind": "127.0.0.1", "scheme": "https", "allowed_cidrs": [],
                     "public": False}, "proxies": []} if applied["mode"] else {}))
    # handy has a real stored export; give it a matching ACTIVE cert so the .p12 box's
    # active-labels gate admits it.
    monkeypatch.setattr(pkimod, "list_client_certs",
                        lambda paths: [{"label": "handy", "state": "active",
                                        "serial": "ab", "not_after": "2099-01-01T00:00:00+00:00"}])
    c = web(service_factory=lambda: svc)

    def page(remote):
        # remote-vs-loopback is decided by the nginx-set X-LHPC-Peer header, not the
        # socket address (see peer_is_loopback) — absent header = bare loopback mode.
        hdrs = {"X-LHPC-Peer": "remote"} if remote else {}
        return c.get("/stacks", headers=hdrs).get_data(as_text=True)

    # The per-cert .p12 box shows for a remote viewer in EVERY applied policy — including the
    # saved-but-not-applied window (mode unknown) and a plain no-auth box (the common field
    # setup case: the operator needs these commands precisely to bootstrap cert auth).
    for mode in ("", "no-auth", "local-open-remote-auth", "auth-everywhere"):
        applied["mode"] = mode
        assert "ws-fetch-p12-handy" in page(remote=True), f"remote/{mode or 'unknown'}"
        assert "ws-fetch-p12-handy" in page(remote=False), f"loopback/{mode or 'unknown'}"


def test_server_ca_download_is_public_and_keyless(tmp_path, web):
    """The CA certificate download: public material, so for everybody (unlike the .p12,
    which holds a private key); 404 when no PKI exists; the served
    bytes are exactly the PEM on disk and carry a download disposition."""
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService

    (tmp_path / "config" / "stacks").mkdir(parents=True, exist_ok=True)
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    c = web(service_factory=lambda: svc)

    assert c.get("/webserver/ca.crt").status_code == 404          # no PKI yet

    d = tmp_path / "config" / "tls" / "server-ca"
    d.mkdir(parents=True)
    pem = b"-----BEGIN CERTIFICATE-----\nMIIBfake\n-----END CERTIFICATE-----\n"
    (d / "ca.crt").write_bytes(pem)

    # A REMOTE session may download it too — it is a public certificate, no key inside.
    r = c.get("/webserver/ca.crt", headers={"X-LHPC-Peer": "remote"})
    assert r.status_code == 200 and r.data == pem
    assert 'filename="lhpc-server-ca.crt"' in r.headers["Content-Disposition"]


def test_server_ca_route_serves_only_the_certificate_never_the_key(tmp_path, web):
    """nginx opens /webserver/ca.crt without a client certificate, so the route must never hand out
    the CA key beside it: not by name, and not through a ca.crt symlink to the key."""
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService

    (tmp_path / "config" / "stacks").mkdir(parents=True, exist_ok=True)
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    c = web(service_factory=lambda: svc)
    d = tmp_path / "config" / "tls" / "server-ca"
    d.mkdir(parents=True)
    marker = b"PRIVATE-KEY-MARKER"
    (d / "ca.key").write_bytes(marker)
    pem = b"-----BEGIN CERTIFICATE-----\nMIIBfake\n-----END CERTIFICATE-----\n"
    (d / "ca.crt").write_bytes(pem)
    remote = {"X-LHPC-Peer": "remote"}

    r = c.get("/webserver/ca.crt", headers=remote)
    assert r.status_code == 200 and r.data == pem
    r = c.get("/webserver/ca.key", headers=remote)
    assert r.status_code == 404 and marker not in r.data

    (d / "ca.crt").unlink()
    (d / "ca.crt").symlink_to("ca.key")
    r = c.get("/webserver/ca.crt", headers=remote)
    assert r.status_code == 404 and marker not in r.data


@pytest.mark.parametrize("how", ["webserver-init", "rotate"])
def test_replacing_the_client_ca_resets_every_old_client_state(tmp_path, monkeypatch, how):
    """AUDIT: the confirmed re-init replaced the client CA but kept the old inventory (old labels
    'active', old revoked serials in the new CA's CRL) and the pending marker (a later rebuild
    carried old serials back). Both CA-replacing paths now share one reset."""
    svc = _svc_webserver_corrections(tmp_path); assert svc.webserver_init().ok
    p = svc._paths
    for label in ("laptop", "phone", "tablet"):
        assert svc.webserver_cert_issue(label, "pw").ok
    pki.revoke_client_cert(p, "phone")
    save = pki._save_index
    monkeypatch.setattr(pki, "_save_index", lambda *a, **k: (_ for _ in ()).throw(OSError("full")))
    with pytest.raises(pki.PKIError, match="REVOCATION-PENDING"):
        pki.revoke_client_cert(p, "tablet")
    monkeypatch.setattr(pki, "_save_index", save)
    marker = tmp_path / "config/tls/client-ca/revocation-pending.json"
    assert marker.exists()
    if how == "webserver-init":
        assert svc.webserver_init(confirm=True).ok
    else:
        pki.rotate_client_ca(p)
    assert pki.list_client_certs(p) == [] and not marker.exists()
    pki.build_crl(p)                                     # a normal (carrying) rebuild afterwards
    from cryptography import x509
    crl = x509.load_pem_x509_crl((tmp_path / "config/tls/client-ca/crl.pem").read_bytes())
    assert list(crl) == []
    assert svc.webserver_cert_issue("laptop", "pw").ok   # an old label is free again


# --- a revocation reloads the proxy (image test 2026-09-27: revoked cert kept getting 200) ---------

def _revoke_with_reload(tmp_path, monkeypatch, status):
    from lhpc.core import webserver as _ws
    calls = []
    monkeypatch.setattr(_ws, "reload", lambda system, paths: calls.append(1) or (status, status))
    svc = _svc_webserver_corrections(tmp_path); svc.webserver_init(); svc.webserver_cert_issue("laptop", "pw")
    return svc, svc.webserver_cert_revoke("laptop"), calls


def test_revoke_reloads_the_proxy(tmp_path, monkeypatch):
    svc, r, calls = _revoke_with_reload(tmp_path, monkeypatch, "reloaded")
    assert r.ok and calls == [1] and "told to reload the new CRL" in r.summary
    assert not (tmp_path / "state/crl-reload-pending").exists()


def test_a_failed_reload_after_revoke_is_said_and_retried_by_the_heal(tmp_path, monkeypatch):
    svc, r, calls = _revoke_with_reload(tmp_path, monkeypatch, "failed")
    assert not r.ok and "reload FAILED" in r.summary and "lhpc webserver apply" in r.summary
    assert r.summary.startswith("revocation RECORDED for 'laptop'")  # a partial failure, not OK  # rule-10: a sentence for people (rule B2); its typed fields are asserted beside it
    assert r.data["revocation_recorded"] is True and r.data["reload_ok"] is False
    assert "Do not revoke again" in r.summary and "Settings → Apply" in r.summary
    assert "retries the reload on its next pass" in r.summary
    assert (tmp_path / "state/crl-reload-pending").exists()
    from lhpc.core import webserver as _ws
    monkeypatch.setattr(_ws, "reload", lambda system, paths: ("reloaded", "ok"))
    assert svc.crl_refresh_if_expired() is True                    # the existing heal retries it
    assert not (tmp_path / "state/crl-reload-pending").exists()


def test_revoke_without_a_running_proxy_leaves_no_marker(tmp_path, monkeypatch):
    svc, r, calls = _revoke_with_reload(tmp_path, monkeypatch, "repair_required")
    assert r.ok and "not running" in r.summary        # no proxy: nothing accepts it
    assert not (tmp_path / "state/crl-reload-pending").exists()


def test_reissue_reloads_the_proxy_too(tmp_path, monkeypatch):
    svc, _r, calls = _revoke_with_reload(tmp_path, monkeypatch, "reloaded")
    r = svc.webserver_cert_reissue("laptop", "pw-two")
    assert r.ok and len(calls) == 2 and "told to reload the new CRL" in r.summary


def test_the_heal_s_rebuild_also_clears_a_revoke_s_marker(tmp_path, monkeypatch):
    # A stale CRL is rebuilt and reloaded by the heal; a reload-pending marker a failed revoke left
    # is satisfied by that reload and must not trigger one more on the next pass.
    import datetime as _dt
    from lhpc.core import webserver as _ws
    svc, r, calls = _revoke_with_reload(tmp_path, monkeypatch, "failed")
    assert (tmp_path / "state/crl-reload-pending").exists()
    now = _dt.datetime.now(_dt.UTC)
    pki.build_crl(svc._paths, validity=(now - _dt.timedelta(days=40), now - _dt.timedelta(days=10)))
    monkeypatch.setattr(_ws, "reload", lambda system, paths: ("reloaded", "ok"))
    assert svc.crl_refresh_if_expired() is True                    # stale: rebuilt + reloaded
    assert not (tmp_path / "state/crl-reload-pending").exists()



def test_a_marker_that_cannot_be_written_is_a_typed_result_never_a_traceback(tmp_path, monkeypatch):
    # Audit P1.1 finding 2: the revocation has committed; the reload failed; the retry marker
    # cannot be written. The caller must get a normal failed result that claims NO automatic retry.
    from lhpc.core import runtime_fs as _rfs
    from lhpc.core import webserver as _ws
    svc = _svc_webserver_corrections(tmp_path); assert svc.webserver_init().ok; assert svc.webserver_cert_issue("laptop", "pw").ok
    monkeypatch.setattr(_ws, "reload", lambda system, paths: ("failed", "failed"))
    real = _rfs.atomic_write

    def _no_marker(paths, path, *a, **k):
        if str(path).endswith("crl-reload-pending"):
            raise OSError("read-only file system")
        return real(paths, path, *a, **k)
    monkeypatch.setattr(_rfs, "atomic_write", _no_marker)
    r = svc.webserver_cert_revoke("laptop")
    assert not r.ok and r.data["revocation_recorded"] is True
    assert "NO automatic retry could be scheduled" in r.summary and "read-only" in r.summary
    assert "retries the reload on its next pass" not in r.summary
    assert not (tmp_path / "state/crl-reload-pending").exists()


def test_a_reissue_whose_reload_failed_still_hands_out_its_bundle(tmp_path, monkeypatch):
    from lhpc.core import webserver as _ws
    svc = _svc_webserver_corrections(tmp_path); assert svc.webserver_init().ok; assert svc.webserver_cert_issue("laptop", "pw").ok
    monkeypatch.setattr(_ws, "reload", lambda system, paths: ("failed", "failed"))
    r = svc.webserver_cert_reissue("laptop", "pw-two")
    assert not r.ok and r.data["bundle_created"] is True and "reload FAILED" in r.summary


# ---- C05: verify checks that the server leaf was issued by THIS box's server CA ----------------
def _pki_full(paths):
    pki.init_server_ca(paths)
    pki.init_client_ca(paths)
    pki.issue_server_cert(paths, dns_sans=["pi.local"], ip_sans=[], days=90)
    pki.build_crl(paths)


def _chain_svc(paths):
    conf_path = str(paths.under(*webserver.NGINX_CONF_STAGED))
    return ControllerService(system=_fake(conf_path).system, paths=paths)


def _put_foreign_leaf(tmp_path, paths):
    """B's leaf pair over A's: a matching key pair, a foreign issuer (nginx -t would pass)."""
    other = _paths(tmp_path / "other")
    _pki_full(other)
    for name in ("server.crt", "server.key"):
        paths.under("config", "tls", "server", name).write_bytes(
            other.under("config", "tls", "server", name).read_bytes())


def test_verify_server_chain_ok_for_the_box_own_leaf(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _pki_full(paths)
    conf_path = str(paths.under(*webserver.NGINX_CONF_STAGED))
    c = webserver.verify(_fake(conf_path).system, paths, WebserverConfig())["checks"]
    assert c["server_chain"] == "ok" and "server_chain_reason" not in c
    monkeypatch.setattr(webserver, "listener_scope", lambda system, port: "loopback")   # the fake has no /proc
    r = _chain_svc(paths).webserver_verify()                               # the service level: verify OK
    assert r.ok and r.summary == "webserver verified", r.summary
    assert r.data["checks"]["server_chain"] == "ok"


def test_verify_server_chain_fails_for_a_foreign_leaf_and_names_the_remedy(tmp_path):
    paths = _paths(tmp_path)
    _pki_full(paths)
    _put_foreign_leaf(tmp_path, paths)
    r = _chain_svc(paths).webserver_verify()
    c = r.data["checks"]
    assert c["server_ca"] == "ok" and c["server_cert"] == "ok"            # presence alone passes
    assert c["server_chain"] == "failed" and c["server_chain_reason"] == pki.CHAIN_NOT_ISSUED
    assert not r.ok and "server_chain" in r.summary and pki.CHAIN_NOT_ISSUED in r.summary
    assert "run `lhpc webserver tls-renew`, then `lhpc webserver apply` to serve it" in r.summary


def test_verify_server_chain_missing_ca_names_no_command(tmp_path):
    paths = _paths(tmp_path)
    _pki_full(paths)
    paths.under("config", "tls", "server-ca", "ca.crt").unlink()
    r = _chain_svc(paths).webserver_verify()
    c = r.data["checks"]
    assert c["server_chain"] == "failed"
    assert c["server_chain_reason"] == "server certificate or server CA missing"
    assert pki.CHAIN_NOT_ISSUED not in r.summary                          # no issuer-mismatch claim
    assert "tls-renew" not in r.summary and "init" not in r.summary       # no command: none repairs it


def test_verify_http_only_has_no_server_chain_check(tmp_path):
    paths = _paths(tmp_path)
    conf_path = str(paths.under(*webserver.NGINX_CONF_STAGED))
    c = webserver.verify(_fake(conf_path).system, paths, WebserverConfig(scheme="http"))["checks"]
    assert c["tls_required"] == "no" and "server_chain" not in c


def test_verify_server_chain_unreadable_names_no_remedy(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _pki_full(paths)

    def boom(p, path):
        raise pki.PKIError("malformed certificate")
    # `_read_cert` stubbed as the collaborator: its typed refusal is given; what is under test is
    # how verify reports it (the mapping itself is owned by tests/host/test_pki.py).
    monkeypatch.setattr(pki, "_read_cert", boom)
    r = _chain_svc(paths).webserver_verify()
    assert r.data["checks"].get("server_chain_reason") == "unreadable: malformed certificate"
    assert pki.CHAIN_NOT_ISSUED not in r.summary and "tls-renew" not in r.summary and "init" not in r.summary


def test_console_verify_flashes_the_chain_reason_and_the_remedy(tmp_path, web, csrf):
    paths = _paths(tmp_path)
    _pki_full(paths)
    _put_foreign_leaf(tmp_path, paths)
    svc = _chain_svc(paths)
    c = web(service_factory=lambda: svc)
    r = c.post("/webserver/verify", data={"_csrf": csrf(c)})
    assert r.status_code in (302, 303)
    shown = c.get(r.headers["Location"]).get_data(as_text=True)
    assert "not issued by this box&#39;s server CA" in shown or pki.CHAIN_NOT_ISSUED in shown
    assert "lhpc webserver tls-renew" in shown and "lhpc webserver apply" in shown


def test_a_retry_after_a_refusal_asks_about_the_same_certificate(renew, monkeypatch):
    """Another browser's renewal of the label ends just after the refused answer has looked at the list: the retry
    still names the old serial, so sending it changes nothing."""
    real_reissue, real_list, after = ControllerService.webserver_cert_reissue, ControllerService.webserver_cert_list, []

    def busy(self, label, passphrase, accept_unverified=False, old_serial=""):
        after.append("refused")
        return ActionResult(False, "PKI operation busy — cert-reissue is in progress; retry shortly")

    def listed(self):
        seen = real_list(self)
        if after == ["refused"]:                          # right after the answer has looked at the list
            after.append("renewed")
            assert real_reissue(self, "laptop", "other", True).ok
        return seen
    monkeypatch.setattr(ControllerService, "webserver_cert_reissue", busy)
    monkeypatch.setattr(ControllerService, "webserver_cert_list", listed)
    doc = renew.confirm()
    monkeypatch.setattr(ControllerService, "webserver_cert_reissue", real_reissue)
    monkeypatch.setattr(ControllerService, "webserver_cert_list", real_list)
    (_old, (new, state)) = renew.states()
    assert state == "active" and "PKI operation busy" in _says(doc) and _asks(doc) == renew.old
    assert "was renewed already" in _says(renew.confirm(_asks(doc)))
    assert renew.states()[-1] == (new, "active")
