"""The Network panel (Wi-Fi client mode with AP fallback): capability + authorization
gates, UUID-only addressing, PSK hygiene, the network-op lock + op_id pending record,
the detached finalize helper, the console-CIDR extension, prefer/forget/retry, the
watchdog tick, and the web flow (404-unless-supported + dedicated confirm)."""

from __future__ import annotations

import contextlib
import json
import os
import re
from pathlib import Path

import htmlq
import nginx_fixture
import pytest
import radios_fixture
import settings_fixture

from lhpc.core import ap_fallback, ap_network, config, firewall_auto, open_network, webserver
from lhpc.core import deps as deps_mod
from lhpc.core import lifecycle as lcmod
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ActionResult, ControllerService

NM = "/usr/bin/nmcli"
AP_ROW = "AP-UUID-1:lhpc-ap:802-11-wireless:yes:0\n"
CL_ROW = "CL-UUID-2:HomeNet:802-11-wireless:no:0\n"
CL_JOINS = "CL-UUID-2:HomeNet:802-11-wireless:yes:0\n"
PERMS_YES = ("org.freedesktop.NetworkManager.network-control:yes\n"             # what the rule gives, and nothing else
             "org.freedesktop.NetworkManager.settings.modify.system:yes\n"
             "org.freedesktop.NetworkManager.wifi.share.open:auth\n"
             "org.freedesktop.NetworkManager.wifi.share.protected:yes\n"
             "org.freedesktop.NetworkManager.wifi.scan:yes\n")


def _svc(tmp_path, files=None, uptime="100.0 200.0\n"):
    (tmp_path / "config" / "stacks").mkdir(parents=True, exist_ok=True)
    (tmp_path / "state").mkdir(exist_ok=True)
    base = {NM: "x", "/proc/uptime": uptime}
    return ControllerService(system=FakeSystem(files={**base, **(files or {})}).system,
                             paths=Paths(runtime_root=tmp_path))


def _fake_nmcli(svc, replies):
    """Substring-keyed fake of nmcli, iw and ip; every call is recorded. Other calls pass through."""
    orig = svc._system.runner.run
    calls: list = []

    def run(argv, timeout=None):
        calls.append(list(argv))
        if argv and os.path.basename(argv[0]) in ("nmcli", "iw", "ip"):
            key = " ".join(argv[1:])
            for k, (rc, out, err) in replies.items():
                if k in key:
                    class R:
                        pass
                    R.returncode, R.stdout, R.stderr = rc, out, err
                    return R
            class R0:
                returncode = 1
                stdout = ""
                stderr = "no fake nmcli reply"
            return R0
        return orig(argv, timeout)
    svc._system.runner.run = run
    return calls


_DETAILS = ("connection.uuid:AP-UUID-1\nconnection.interface-name:wlan0\nconnection.timestamp:0\n\n"
            "connection.uuid:CL-UUID-2\nconnection.interface-name:\nconnection.timestamp:0\n")


def _std_replies(conns=AP_ROW + CL_ROW, active="AP-UUID-1:lhpc-ap:802-11-wireless:wlan0\n",
                 addr=("10.42.0.1/24",), perms=PERMS_YES):
    return {
        "UUID,NAME,TYPE,AUTOCONNECT,AUTOCONNECT-PRIORITY connection show": (0, conns, ""),
        "connection show --active": (0, active, ""),
        "connection.uuid,connection.interface-name,connection.timestamp,802-11-wireless.mode,802-11-wireless.mac-address,802-11-wireless-security.psk-flags connection show": (0, _DETAILS, ""),
        "general permissions": (0, perms, ""),
        "-4 -o addr show": (0, "".join(f"3: wlan0    inet {a} scope global wlan0\n" for a in addr), ""),
        "station dump": (0, "", ""),                   # idle AP: no associated station
    }


def _pend(svc, op_id="tok1", boot="boot-1", uptime0=100.0, uuid="CL-UUID-2",
          allow_console=False, pwfile="", made=False):
    svc._net_pending_path().write_text(json.dumps(
        {"op": "connect", "uuid": uuid, "ssid": "HomeNet", "boot_id": boot,
         "requested_uptime": uptime0, "op_id": op_id,
         "allow_console": allow_console, "pwfile": pwfile, "made": made}))


# --- gates ----------------------------------------------------------------------------------------


def test_capability_gate_requires_the_ap_profile(tmp_path):
    svc = _svc(tmp_path)
    _fake_nmcli(svc, _std_replies(conns=CL_ROW))          # no lhpc-ap -> desktop-ish box
    assert svc.network_supported() is False
    svc2 = _svc(tmp_path / "b")
    _fake_nmcli(svc2, _std_replies())
    assert svc2.network_supported() is True
    # nmcli absent -> unsupported before any probe
    svc3 = ControllerService(system=FakeSystem(files={"/proc/uptime": "1 2\n"}).system,
                             paths=Paths(runtime_root=tmp_path / "c"))
    (tmp_path / "c" / "config" / "stacks").mkdir(parents=True, exist_ok=True)
    assert svc3.network_supported() is False


@pytest.mark.wallclock("a cache entry stamped 61 s back, data the product ages against its clock")
def test_authorization_verdict_cached_both_ways(tmp_path):
    svc = _svc(tmp_path)
    calls = _fake_nmcli(svc, _std_replies(perms=PERMS_YES.replace("system:yes",
                                                                  "system:auth")))
    assert svc._network_authorized() is False             # one action not yes
    n = sum(1 for c in calls if "permissions" in " ".join(c))
    assert svc._network_authorized() is False             # cached inside the TTL
    assert sum(1 for c in calls if "permissions" in " ".join(c)) == n
    import time as _t
    svc._net_auth_cache = (False, _t.monotonic() - 61.0)  # TTL passed -> re-probe
    svc._system.runner.run = None                          # would crash if not re-probing…
    _fake_nmcli(svc, _std_replies())                       # …now both yes
    assert svc._network_authorized() is True


def test_a_failed_permission_query_allows_nothing_and_is_asked_again(tmp_path):
    svc = _svc(tmp_path)
    svc._nmcli = lambda args, **_kw: (1, PERMS_YES, "")
    assert svc._network_authorized() is False
    svc._nmcli = lambda args, **_kw: (0, PERMS_YES, "")
    assert svc._network_authorized() is True


@pytest.mark.parametrize("card, entry", [("yes", True), (None, False)], ids=["a Wi-Fi card", "no Wi-Fi card"])
def test_dependency_entry_on_a_box_without_an_access_point_follows_its_wifi_card(tmp_path, card, entry):
    svc = _svc(tmp_path)
    if card:
        svc._system.fs.dirs["/sys/class/net"] = ["wlp2s0"]
        svc._system.fs.files["/sys/class/net/wlp2s0/phy80211"] = ""
    _fake_nmcli(svc, {**_std_replies(conns=CL_ROW), "WIFI-PROPERTIES.AP device show":
                      (0, "GENERAL.DEVICE:wlp2s0\nGENERAL.STATE:30 (disconnected)\nWIFI-PROPERTIES.AP:yes\n", "")})
    assert ("Network controls" in [g["title"] for g in svc.controller_system_deps()]) is entry


def test_dependency_entry_on_ap_boxes(tmp_path):
    svc = _svc(tmp_path)
    _fake_nmcli(svc, _std_replies())
    titles = [g["title"] for g in svc.controller_system_deps()]
    assert "Network controls" in titles
    d = next(g for g in svc.controller_system_deps()
             if g["title"] == "Network controls")["deps"][0]
    assert d["bootstrap"] is False and d["required"] is False
    assert "49-lhpc-network.rules" in d["install"]
    core, gui, gps = svc._declared_dep_scopes()
    assert not any("49-lhpc-network" in c for c in core + gui + gps)   # never in bootstrap


def test_rule_helpers_and_single_install_site(tmp_path, monkeypatch):
    import getpass
    monkeypatch.setattr(getpass, "getuser", lambda: "boxuser-zz9")   # a name no real box user has
    txt = deps_mod.network_rule_text("makro")
    assert 'subject.user == "makro"' in txt
    assert re.findall(r'action\.id == "org\.freedesktop\.NetworkManager\.([^"]+)"', txt) == [
        "network-control", "settings.modify.system", "wifi.share.protected", "wifi.scan"]
    cmd = deps_mod.network_rule_install_cmd("makro")
    assert f"sudo install -D -m 0644 /dev/stdin {deps_mod.NETWORK_RULE_PATH}" in cmd
    svc = _svc(tmp_path)
    script = svc.deps_script()
    assert script.count("49-lhpc-network.rules <<NETWORKRULE") == 1
    assert getpass.getuser() not in script


def test_the_changelog_has_the_command_that_allows_the_network_panel():
    """For a box whose image came without the rule, the same command as the panel's, for any user name."""
    panels = deps_mod.network_rule_install_cmd("$USER").replace("<<'NETWORKRULE'", "<<NETWORKRULE")
    assert f"```bash\n{panels}\n```" in (Path(__file__).resolve().parents[2] / "CHANGELOG.md").read_text(encoding="utf-8")


def test_shared_ap_way_home_actions_are_required_and_granted(tmp_path):
    # Regression for the stranding bug: the box's own AP is an ipv4.method=shared connection,
    # with a password, so re-activating it ("Start it now") needs wifi.share.protected. If the
    # preflight does not require it, the panel offers a control it cannot complete; if the rule does
    # not grant it, NM refuses the AP with "Not authorized to share connections via wifi" and the
    # box strands off-network. Pin BOTH: the action is required, and everything the preflight
    # requires is actually granted (no drift between what we check and what we grant).
    svc = _svc(tmp_path)
    assert "org.freedesktop.NetworkManager.wifi.share.protected" in svc._NET_ACTIONS
    txt = deps_mod.network_rule_text("makro")
    for act in svc._NET_ACTIONS:
        assert act in txt, f"{act} required by preflight but not granted by the polkit rule"


@pytest.mark.parametrize("denied", [*(f"org.freedesktop.NetworkManager.{a}" for a in (
    "network-control", "settings.modify.system", "wifi.share.protected")), ""])
def test_each_right_that_is_missing_alone_closes_the_panels_controls(tmp_path, denied):
    svc = _svc(tmp_path)
    svc._nmcli = lambda *_a, **_k: (0, "".join(f"{a}:{'auth' if a == denied else 'yes'}\n" for a in svc._NET_ACTIONS), "")
    assert svc._network_authorized() is not bool(denied)


def test_a_box_with_the_rule_of_an_older_release_keeps_the_panels_controls(tmp_path):
    """That one has no `wifi.scan`: only the scan lacks it, and nmcli does not say so."""
    svc = _svc(tmp_path)
    svc._nmcli = lambda *_a, **_k: (0, "".join(f"org.freedesktop.NetworkManager.{a}\n" for a in (
        "network-control:yes", "settings.modify.system:yes", "wifi.share.protected:yes", "wifi.scan:auth")), "")
    assert svc._network_authorized()


# --- connect + PSK hygiene ------------------------------------------------------------------------


def test_scan_empty_in_ap_mode_explains_and_manual_form_renders(web, tmp_path, monkeypatch):
    """LIVE-FOUND: hosting the AP blinds the radio — a 0-result scan must say why, and the
    panel must offer manual SSID entry as the commissioning path."""
    from unittest.mock import patch
    svc = _svc(tmp_path)
    _fake_nmcli(svc, {**_std_replies(),
                      "802-11-wireless.ssid connection show": (0, "zero2w-ref\n", ""),
                      "device wifi list": (0, "zero2w-ref:0:WPA2\n", "")})
    res = svc.network_scan()
    assert res.ok and "scanning is limited" in res.summary
    c = web(service_factory=lambda: svc)
    with patch.object(ControllerService, "network_view", lambda self: dict(VIEW)), \
         patch.object(ControllerService, "_ap_profile", lambda self: "lhpc-ap"):
        doc = htmlq.parse(c.get("/stacks").get_data(as_text=True))
        assert doc.by_id("network-join-ssid")["name"] == "ssid"                         # manual entry always there
        assert not doc.find("button", value="slot-net-scan")                            # no dead button in AP mode
        client = {**VIEW, "mode": "client",
                  "active": {"uuid": "U1", "name": "HomeNet", "address": "10.0.0.2/24"}}
        with patch.object(ControllerService, "network_view", lambda self: dict(client)):
            doc = htmlq.parse(c.get("/stacks").get_data(as_text=True))
            assert doc.find("button", value="slot-net-scan")                            # client mode keeps the scan


def test_connect_dry_run_text(tmp_path):
    svc = _svc(tmp_path)
    _fake_nmcli(svc, _std_replies())
    res = svc.network_connect(ssid="HomeNet", psk="x")
    assert res.ok and svc.network_connect(uuid="CL-UUID-2").summary == res.summary        # a stored one by its name too
    assert any("AP goes DOWN" in d for d in res.details)
    assert any(".local:8443" in d for d in res.details)


def _http_9443(tmp_path):
    """A box whose console listens on plain http at 9443 (saved webserver settings)."""
    from lhpc.core import config as _config
    _svc(tmp_path)                                           # the runtime dirs
    _config.save_webserver_config(Paths(runtime_root=tmp_path), scheme="http", port=9443,
                                  access_mode="no-auth")
    return _svc(tmp_path)


def test_join_texts_name_the_configured_scheme_and_port(tmp_path, monkeypatch):
    # red on f291e888b: the dry run and the join answer said https://<host>.local:8443 whatever was saved
    svc = _http_9443(tmp_path)
    nginx_fixture.console_open(svc, "10.42.0.0/24")
    _fake_nmcli(svc, {**_std_replies(),
        "connection add": (0, "Connection 'N' (33333333-4444-5555-6666-777777777777) successfully added.\n", "")})
    dr = svc.network_connect(ssid="HomeNet", psk="x", allow_console=True, apply=False)
    find = [d for d in dr.details if "[find]" in d]
    assert find and ".local:9443" in find[0] and "http://" in find[0] and ":8443" not in find[0], dr.details
    monkeypatch.setattr(lcmod.Lifecycle, "_real_spawn", lambda self, argv, log, cwd=None, env=None: 4242)
    monkeypatch.setattr(lcmod, "current_boot_id", lambda: "boot-1")
    res = svc.network_connect(ssid="N", psk="pw", apply=True)
    assert res.ok and ".local:9443" in res.summary and "http://" in res.summary and ":8443" not in res.summary, \
        res.summary


def test_ap_switch_texts_name_the_configured_scheme_and_port(tmp_path, monkeypatch):
    # red on f291e888b: the dry run and the switch answer said https://<AP address>:8443 whatever was saved
    svc = _http_9443(tmp_path)
    _fake_nmcli(svc, {**_std_replies(conns=AP_ROW + "CL-UUID-2:HomeNet:802-11-wireless:yes:10\n",
                                     active="CL-UUID-2:HomeNet:802-11-wireless:wlan0\n"),
                      "connection modify": (0, "", ""), AP_PROFILE_Q: (0, "wlan0\nshared\n10.42.0.1/24\n", "")})
    dr = svc.network_ap_now(apply=False)
    dev = [d for d in dr.details if "[your device]" in d]
    assert dev and "http://10.42.0.1:9443" in dev[0] and ":8443" not in dev[0], dr.details
    monkeypatch.setattr(lcmod.Lifecycle, "_real_spawn", lambda self, argv, log, cwd=None, env=None: 4242)
    monkeypatch.setattr(lcmod, "current_boot_id", lambda: "boot-1")
    res = svc.network_ap_now(apply=True)
    assert res.ok and "http://10.42.0.1:9443" in res.summary and ":8443" not in res.summary, res.summary


def _to_open(text):
    return re.findall(r"\bopen (\S+://\S+)", text)


@pytest.mark.parametrize("allowed, shut", [
    ("10.42.0.0/24", False), ("10.42.0.7/32", False),                     # the whole network, one device of it
    ("", True), ("192.168.0.0/24", True)], ids=["open", "one-device", "only-this-box", "another-network"])
def test_an_ap_start_says_when_the_console_is_not_open_to_it(tmp_path, monkeypatch, allowed, shut):
    # red on e19b32a4a: the question and the answer named the address as the way back, also with a console closed to all
    svc = _svc(tmp_path)
    if allowed:
        nginx_fixture.console_open(svc, allowed)
    else:
        nginx_fixture.runs_saved(svc)                                     # the default: Bind 127.0.0.1
    _fake_nmcli(svc, {**_std_replies(conns=AP_ROW + "CL-UUID-2:HomeNet:802-11-wireless:yes:10\n",
                                     active="CL-UUID-2:HomeNet:802-11-wireless:wlan0\n"),
                      "connection modify": (0, "", ""), AP_PROFILE_Q: (0, "wlan0\nshared\n10.42.0.1/24\n", "")})
    monkeypatch.setattr(lcmod.Lifecycle, "_real_spawn", lambda self, argv, log, cwd=None, env=None: 4242)
    monkeypatch.setattr(lcmod, "current_boot_id", lambda: "boot-1")
    asked = next(d for d in svc.network_ap_now(apply=False).details if "[your device]" in d)
    done = svc.network_ap_now(apply=True)
    assert done.ok, done.summary
    for text in (asked, done.summary):
        assert _to_open(text) == ["https://10.42.0.1:8443"] and ("only once the console is open to it" in text) == shut, text


@pytest.mark.parametrize("allowed, lost, wrong, url", [
    ("10.42.0.0/24", "", {}, "https://10.42.0.1:8443"), ("192.168.0.0/24", "", {}, "http://10.42.0.1:9100"),
    ("10.42.0.0/24", "", {"port": 1}, "https://10.42.0.1:1"), ("10.42.0.0/24", "", {"port": 65535}, "https://10.42.0.1:65535"),
    ("10.42.0.0/24", "", {"scheme": "http"}, "http://10.42.0.1:8443"),
    *[("10.42.0.0/24", lost, wrong, "http://10.42.0.1:9100") for lost, wrong in [
        ("port", {}), ("", {"port": None}), ("", {"port": "8443"}), ("", {"port": True}), ("", {"port": 0}),
        ("", {"port": 65536}), ("scheme", {}), ("", {"scheme": None}), ("", {"scheme": "ftp"})]]],
    ids=["open", "not-open", "lowest-port", "highest-port", "http", "no-port", "port-null", "port-text", "port-bool", "port-0",
         "port-65536", "no-scheme", "scheme-null", "scheme-unknown"])
def test_an_ap_start_names_the_address_where_the_console_answers_now(tmp_path, allowed, lost, wrong, url):
    # 9100 with http is saved and not applied. Open to the access point, the console is still on https and 8443, and another
    # program may have 9100. Not open yet, the address is the one after the Apply that opens it.
    svc = _svc(tmp_path)
    nginx_fixture.console_open(svc, allowed)
    ran = webserver.read_applied(svc._paths)
    ran["console"].pop(lost, None)
    ran["console"].update(wrong)
    webserver.write_evidence(svc._paths, {"applied_snapshot": ran})
    config.save_webserver_config(svc._paths, scheme="http", port=9100, access_mode="no-auth")
    svc._invalidate_config()
    _fake_nmcli(svc, {**_std_replies(conns=AP_ROW + "CL-UUID-2:HomeNet:802-11-wireless:yes:10\n",
                                     active="CL-UUID-2:HomeNet:802-11-wireless:wlan0\n"),
                      AP_PROFILE_Q: (0, "wlan0\nshared\n10.42.0.1/24\n", "")})
    asked = next(d for d in svc.network_ap_now(apply=False).details if "[your device]" in d)
    assert _to_open(asked) == [url] and ("only once the console is open to it" in asked) == (":9100" in url), asked


def test_connect_apply_uuid_addressing_and_psk_never_in_argv(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    nginx_fixture.console_open(svc, "10.42.0.0/24")
    calls = _fake_nmcli(svc, {**_std_replies(),
        "connection add": (0, "Connection 'HomeNet2' "
                              "(33333333-4444-5555-6666-777777777777) successfully added.\n",
                           "")})
    spawned = []
    monkeypatch.setattr(lcmod.Lifecycle, "_real_spawn",
                        lambda self, argv, log, cwd=None, env=None:
                        (spawned.append(list(argv)) or 4242))
    monkeypatch.setattr(lcmod, "current_boot_id", lambda: "boot-1")
    res = svc.network_connect(ssid="HomeNet2", psk="s3cret!", allow_console=True,
                              apply=True)
    assert res.ok, res.summary
    # PSK hygiene: never in any recorded argv (nmcli or the spawned helper)
    assert not any("s3cret!" in " ".join(c) for c in calls)
    assert not any("s3cret!" in " ".join(a) for a in spawned)
    assert "s3cret!" not in res.summary + "".join(res.details)
    # the helper is addressed by UUID + op_id token, with the 0600 secrets file
    argv = spawned[0]
    assert "_network-finalize" in argv
    assert "33333333-4444-5555-6666-777777777777" in argv
    rec = json.loads(svc._net_pending_path().read_text())
    assert rec["uuid"] == "33333333-4444-5555-6666-777777777777"
    assert rec["op_id"] in argv
    pw = list((tmp_path / "state").glob("network-psk-*"))
    assert pw and (pw[0].stat().st_mode & 0o777) == 0o600
    assert pw[0].read_text() == "802-11-wireless-security.psk:s3cret!\n"
    # a second click is refused typed while the record is fresh
    res2 = svc.network_connect(ssid="X", psk="y", apply=True)
    assert not res2.ok and res2.summary == "Cannot join 'X': another network step is running. Try again in a minute."
    # …and Auto-join/forget refuse too
    assert not svc.network_autojoin("CL-UUID-2", True).ok
    assert not svc.network_forget("CL-UUID-2").ok


def test_connect_spawn_failure_cleans_record_and_secret(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    nginx_fixture.console_open(svc, "10.42.0.0/24")
    _fake_nmcli(svc, {**_std_replies(),
        "connection add": (0, "Connection 'N' "
                              "(33333333-4444-5555-6666-777777777777) successfully added.\n",
                           "")})
    monkeypatch.setattr(lcmod.Lifecycle, "_real_spawn",
                        lambda self, argv, log, cwd=None, env=None:
                        (_ for _ in ()).throw(OSError("no fds")))
    monkeypatch.setattr(lcmod, "current_boot_id", lambda: "boot-1")
    res = svc.network_connect(ssid="N", psk="pw", apply=True)
    assert not res.ok and "could not be spawned" in res.summary
    assert not svc._net_pending_path().exists()
    assert not list((tmp_path / "state").glob("network-psk-*"))


@pytest.mark.parametrize("known", [False, True])
def test_failed_join_deletes_only_the_profile_it_created(tmp_path, monkeypatch, known):
    """A join to a NEW network creates its NM profile first. When the join then fails before the
    helper runs, that profile goes again — no stray "stored network" behind a "nothing was
    changed" reply. A network the operator had already stored is never deleted."""
    svc = _svc(tmp_path)
    nginx_fixture.console_open(svc, "10.42.0.0/24")
    calls = _fake_nmcli(svc, {**_std_replies(),
        "connection add": (0, "Connection 'N' "
                              "(33333333-4444-5555-6666-777777777777) successfully added.\n",
                           ""),
        "connection delete": (0, "", "")})
    monkeypatch.setattr(lcmod.Lifecycle, "_real_spawn",
                        lambda self, argv, log, cwd=None, env=None:
                        (_ for _ in ()).throw(OSError("no fds")))
    monkeypatch.setattr(lcmod, "current_boot_id", lambda: "boot-1")
    res = (svc.network_connect(uuid="CL-UUID-2", psk="pw", apply=True) if known
           else svc.network_connect(ssid="N", psk="pw", apply=True))
    assert not res.ok and "could not be spawned" in res.summary
    deletes = [c for c in calls if "connection delete" in " ".join(c)]
    if known:
        assert deletes == []
    else:
        assert [c[-1] for c in deletes] == ["33333333-4444-5555-6666-777777777777"]


# --- finalize helper ------------------------------------------------------------------------------


def _finalize_svc(tmp_path, *, up_rc=0):
    svc = _svc(tmp_path)
    order = []
    pw = tmp_path / "state" / "network-psk-tok1"

    def run(argv, timeout=None):
        if argv and argv[0] in ("nmcli", "ip"):
            key = " ".join(argv[1:])
            class R:
                returncode = 0
                stderr = ""
            if "connection up" in key:
                order.append(("up", "passwd-file" in key, pw.exists()))
                R.returncode = up_rc
                R.stdout = "activated\n"
                R.stderr = "" if up_rc == 0 else "no secrets"
            elif "connection delete" in key:
                order.append(("delete", argv[-1]))
                R.stdout = ""
            elif "--active" in key:
                R.stdout = "CL-UUID-2:HomeNet:802-11-wireless:wlan0\n"
            elif "addr show" in key:
                R.stdout = "3: wlan0    inet 192.168.178.42/24 scope global wlan0\n"
            elif "UUID,NAME,TYPE" in key:
                R.stdout = AP_ROW + CL_ROW
            else:
                R.stdout = ""
            return R
        class R1:
            returncode = 127
            stdout = ""
            stderr = "x"
            not_found = True
        return R1
    svc._system.runner.run = run
    return svc, order, pw


def test_finalize_happy_path_unlinks_secret_after_up_and_cleans_record(tmp_path,
                                                                       monkeypatch):
    svc, order, pw = _finalize_svc(tmp_path)
    pw.write_text("802-11-wireless-security.psk:s3c\n")
    pw.chmod(0o600)
    _pend(svc, op_id="tok1", allow_console=True, pwfile=str(pw))
    ext = []
    monkeypatch.setattr(lcmod, "current_boot_id", lambda: "boot-1")
    monkeypatch.setattr(ControllerService, "_network_extend_console",
                        lambda self, cidr, ip="", extra_dns=(), **kw: (ext.append(cidr)
                                            or ("pending",
                                                "sudo bash /x/firewall-apply.sh",
                                                "gated")))
    rc = svc.network_finalize(uuid="CL-UUID-2", op_id="tok1", delay=0.0)
    assert rc == 0
    assert order == [("up", True, True)]                  # record pwfile used during up
    assert not pw.exists()                                # …and is gone afterwards
    out = json.loads(svc._net_outcome_path().read_text())
    assert out["ok"] and out["cidr"] == "192.168.178.0/24"
    assert out["console"] == "pending" and "firewall-apply" in out["firewall_cmd"]
    assert ext == ["192.168.178.0/24"]
    assert not svc._net_pending_path().exists()           # finally-cleanup, no TTL wait


def test_finalize_activation_failure_still_unlinks_and_cleans(tmp_path, monkeypatch):
    monkeypatch.setattr(ap_fallback, "SETTLE_S", 0)        # this card never connects: no wait for NetworkManager's own choice
    svc, _order, pw = _finalize_svc(tmp_path, up_rc=1)
    pw.write_text("802-11-wireless-security.psk:s3c\n")
    _pend(svc, op_id="tok1", pwfile=str(pw))
    monkeypatch.setattr(lcmod, "current_boot_id", lambda: "boot-1")
    rc = svc.network_finalize(uuid="CL-UUID-2", op_id="tok1", delay=0.0)
    assert rc == 1
    assert not pw.exists()                                # failure path unlinks too
    out = json.loads(svc._net_outcome_path().read_text())
    assert not out["ok"] and "activation failed" in out["error"]
    assert "s3c" not in json.dumps(out)                   # PSK never in state
    assert not svc._net_pending_path().exists()


@pytest.mark.parametrize("made, kept", [(True, False), (False, True)], ids=["a new one", "a stored one"])
def test_a_failed_join_on_the_boxs_own_access_point_leaves_no_new_network_behind(tmp_path, monkeypatch, made, kept):
    monkeypatch.setattr(ap_fallback, "SETTLE_S", 0)
    monkeypatch.setattr(lcmod, "current_boot_id", lambda: "boot-1")
    svc, order, _pw = _finalize_svc(tmp_path, up_rc=1)
    _pend(svc, made=made)
    assert svc.network_supported() and svc.network_finalize(uuid="CL-UUID-2", op_id="tok1", delay=0.0) == 1
    assert (("delete", "CL-UUID-2") not in order) is kept


def test_finalize_wrong_token_touches_nothing(tmp_path, monkeypatch):
    svc, _order, _pw = _finalize_svc(tmp_path)
    _pend(svc, op_id="tok1")
    monkeypatch.setattr(lcmod, "current_boot_id", lambda: "boot-1")
    rc = svc.network_finalize(uuid="CL-UUID-2", op_id="WRONG", delay=0.0)
    assert rc == 1
    assert svc._net_pending_path().exists()               # not its record — kept
    assert not svc._net_outcome_path().exists()           # and no outcome written


@pytest.mark.parametrize("refusal", ["lock-busy", "other-uuid", "stale", "other-boot"])
def test_finalize_drops_the_secret_on_every_refusal(tmp_path, monkeypatch, refusal):
    """The plaintext passphrase file must not outlive the helper: every early refusal removes
    the canonical secrets file of its op_id, not only the activation path. Lock contention is a
    real race — the watchdog tick, prefer/forget and ap_now all take the network-op lock briefly."""
    from lhpc.core import reslock
    svc, order, pw = _finalize_svc(tmp_path)
    pw.write_text("802-11-wireless-security.psk:s3c\n")
    monkeypatch.setattr(lcmod, "current_boot_id", lambda: "boot-1")
    _pend(svc, op_id="tok1", pwfile=str(pw),
          uuid="OTHER-UUID" if refusal == "other-uuid" else "CL-UUID-2",
          uptime0=-200.0 if refusal == "stale" else 100.0,
          boot="boot-0" if refusal == "other-boot" else "boot-1")
    with reslock.operation_lock(svc._paths, svc.NETWORK_OP_KEY, "watch-tick", "") \
            if refusal == "lock-busy" else contextlib.nullcontext():
        rc = svc.network_finalize(uuid="CL-UUID-2", op_id="tok1", delay=0.0)
    assert rc == 1 and order == []                             # nothing activated...
    assert not pw.exists()                                     # ...and no secret left behind


def test_pruning_an_abandoned_record_drops_its_secret(tmp_path, monkeypatch):
    """A helper killed before its cleanup leaves record and secret; the TTL prune that recovers
    the record removes the secret with it."""
    svc = _svc(tmp_path, uptime="500.0 900.0\n")
    pw = tmp_path / "state" / "network-psk-tok1"
    pw.write_text("802-11-wireless-security.psk:s3c\n")
    _pend(svc, op_id="tok1", uptime0=100.0, pwfile=str(pw))    # age 400 s > TTL
    monkeypatch.setattr(lcmod, "current_boot_id", lambda: "boot-1")
    assert svc._net_pending_blocked() is None
    assert not svc._net_pending_path().exists() and not pw.exists()


def test_helper_budget_strictly_below_record_ttl():
    assert ControllerService.NET_HELPER_BUDGET_S < ControllerService.NET_PENDING_TTL_S


def test_pending_record_fail_closed_validation(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    monkeypatch.setattr(lcmod, "current_boot_id", lambda: "boot-1")
    # malformed: refuses and is KEPT
    svc._net_pending_path().write_text("{not json")
    blocked = svc._net_pending_blocked()
    assert blocked is not None and "unreadable" in blocked[0]
    assert svc._net_pending_path().exists()
    svc._net_pending_path().unlink()
    # other boot: pruned
    _pend(svc, boot="other-boot")
    assert svc._net_pending_blocked() is None
    assert not svc._net_pending_path().exists()
    # unreadable current boot id: refuses and is kept
    _pend(svc)
    monkeypatch.setattr(lcmod, "current_boot_id", lambda: "")
    blocked = svc._net_pending_blocked()
    assert blocked is not None and svc._net_pending_path().exists()


# --- console extension ----------------------------------------------------------------------------


def test_extend_console_unions_under_real_lock_and_applies_outside(tmp_path, monkeypatch):
    """Runs with the REAL config-lock machinery (no fakes): the union save must not
    self-contend, the saved list must be the union, and the apply happens after."""
    from lhpc.core import config as _config
    svc = _svc(tmp_path)
    nginx_fixture.console_open(svc, "10.42.0.0/24")
    applied = []

    def fake_apply(self):
        from lhpc.core.services import ActionResult
        applied.append(True)
        return ActionResult(False, "gated", next_commands=["sudo bash /rt/firewall-apply.sh"])
    monkeypatch.setattr(ControllerService, "webserver_apply", fake_apply)
    state, cmd, _msg = svc._network_extend_console("192.168.178.0/24")
    assert state == "pending" and "firewall-apply" in cmd
    assert applied == [True]
    cfg = _config.load_config(svc._paths).webserver
    assert list(cfg.allowed_cidrs) == ["10.42.0.0/24", "192.168.178.0/24"]


def test_extend_console_refuses_no_auth_without_elevation(tmp_path, monkeypatch):
    from lhpc.core import config as _config
    svc = _svc(tmp_path)
    _config.save_webserver_config(svc._paths, bind="0.0.0.0", remote_exposed=True,
                                  allowed_cidrs=["10.42.0.0/24"], access_mode="no-auth")
    called = []
    monkeypatch.setattr(ControllerService, "webserver_apply",
                        lambda self: called.append(True))
    state, _cmd, _msg = svc._network_extend_console("192.168.178.0/24")
    assert state == "refused" and not called              # refusal, nothing applied
    cfg = _config.load_config(svc._paths).webserver
    assert "192.168.178.0/24" not in cfg.allowed_cidrs    # nothing saved either


# --- forget / watchdog -------------------------------------------------------------------


def test_forget_refuses_the_ap_profile(tmp_path):
    svc = _svc(tmp_path)
    _fake_nmcli(svc, _std_replies())
    res = svc.network_forget("AP-UUID-1")
    assert not res.ok and "never removable" in res.summary


def test_every_nmcli_call_names_the_card_of_the_access_points_profile(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    calls = _fake_nmcli(svc, {"-g connection.interface-name connection show AP-UUID-1": (0, "wlp2s0\n", ""), **_std_replies(
        conns=AP_ROW + CL_JOINS, active="AP-UUID-1:lhpc-ap:802-11-wireless:wlp2s0\n"), "station dump": (0, "", ""),
                              "-4 -o addr show": (0, "3: wlp2s0    inet 10.42.0.1/24 scope global wlp2s0\n", ""),
                              "connection.uuid,connection.interface-name,": (0, _DETAILS.replace("wlan0", "wlp2s0"), ""),
                              "DHCP4.OPTION": (0, "", ""), "connection modify": (0, "", ""), "connection up": (0, "", ""),
                              "connection add": (0, "Connection 'New' (12345678-1234-1234-1234-123456789abc) added.\n", "")})
    monkeypatch.setattr(lcmod, "current_boot_id", lambda: "boot-1")
    monkeypatch.setattr(ControllerService, "_lifecycle", lambda self: type("L", (), {"_spawn": staticmethod(lambda *a: 4711)}))
    assert svc._network_watch_tick()[0]                                         # a look
    assert svc.network_connect(ssid="New", allow_console=False, apply=True).ok  # the new profile
    _pend(svc, uuid="AP-UUID-1")
    assert svc.network_finalize(uuid="AP-UUID-1", op_id="tok1", delay=0.0) == 0         # activation, router name
    named = [c[c.index("ifname") + 1] for c in calls if "ifname" in c]
    assert named == ["wlp2s0"] * 3
    assert [c[-1] for c in calls if "DHCP4.OPTION" in c] == ["wlp2s0"]                  # answered, so the helper asks once


@pytest.mark.parametrize("stored", [True, False], ids=["stored", "refused"])
def test_the_watch_switches_the_boxs_own_access_point_on_again_and_looks_only_then(tmp_path, monkeypatch, stored):
    svc = _svc(tmp_path)
    monkeypatch.setattr(lcmod, "current_boot_id", lambda: "boot-1")
    calls = _fake_nmcli(svc, {**_std_replies(conns=AP_ROW.replace("yes", "no") + CL_JOINS), "connection up": (0, "", ""),
                              "station dump": (0, "", ""),
                              "connection modify": (0, "", "") if stored else (1, "", "Error: not authorized")})
    ok, said = svc._network_watch_tick()
    assert [c for c in calls if "modify" in c] == [["nmcli", "connection", "modify", "AP-UUID-1", "connection.autoconnect", "yes",
                                                    "connection.autoconnect-priority", "-999"]]
    assert ok and ("joined" in said, "not on standby" in said) == (stored, not stored)
    assert [c for c in calls if c[1:3] == ["connection", "up"]] == [["nmcli", "connection", "up", "CL-UUID-2", "ifname", "wlan0"]] * stored


def test_watchdog_skips_while_pending_and_completes_console_apply(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    _fake_nmcli(svc, _std_replies())
    config.save_webserver_config(svc._paths, bind="0.0.0.0", remote_exposed=True, allowed_cidrs=["192.168.178.0/24"])
    monkeypatch.setattr(lcmod, "current_boot_id", lambda: "boot-1")
    _pend(svc)                                             # fresh foreign record
    ok, msg = svc._network_watch_tick()
    assert not ok and "skipped" in msg
    svc._net_pending_path().unlink()
    # pending console outcome + firewall now ok -> the tick finishes the apply
    svc._net_outcome_path().write_text(json.dumps(
        {"ok": True, "uuid": "U", "console": "pending", "cidr": "192.168.178.0/24",
         "firewall_cmd": "sudo bash x"}))
    monkeypatch.setattr(ControllerService, "firewall_status",
                        lambda self: {"config_ok": True, "live_ok": True})
    done = []

    def fake_apply(self, automatic=False, wait=True):
        from lhpc.core.services import ActionResult
        done.append((automatic, wait))
        return ActionResult(True, "applied")
    monkeypatch.setattr(ControllerService, "webserver_apply", fake_apply)
    svc._network_watch_tick()
    assert done == [(True, True)]                          # an automatic one, and it may wait
    out = json.loads(svc._net_outcome_path().read_text())
    assert out["console"] == "applied" and "firewall_cmd" not in out


@pytest.mark.parametrize("other_page_saved", [False, True])
def test_a_joined_networks_console_opens_after_the_firewall_step_unless_other_settings_wait(
        web, tmp_path, monkeypatch, other_page_saved):
    box = nginx_fixture.Box(tmp_path)
    box.nginx.files.update({NM: "x", "/proc/uptime": "100.0 200.0\n"})
    box.apply()
    svc = box.svc()
    _fake_nmcli(svc, _std_replies())
    config.save_webserver_config(svc._paths, bind="0.0.0.0", remote_exposed=True, allowed_cidrs=["192.168.178.0/24"])
    with monkeypatch.context() as step_open:               # the join's own Apply waits for the firewall step
        step_open.setattr(ControllerService, "firewall_gate_activation", lambda self, ports: (False, "not covered", []))
        assert not box.svc().webserver_apply().ok
    svc._net_outcome_path().write_text(json.dumps(
        {"ok": True, "uuid": "U", "ssid": "HomeNet", "address": "192.168.178.5/24", "cidr": "192.168.178.0/24",
         "console": "pending", "open": "LHPC", "opened": "", "kept_out": "the firewall waits", "firewall_cmd": "sudo bash /x/firewall-apply.sh"}))

    def after_a_pass():
        svc._invalidate_config()
        with monkeypatch.context() as step_done:
            step_done.setattr(ControllerService, "firewall_status", lambda self: {"config_ok": True, "live_ok": True})
            svc._network_watch_tick()
        page = htmlq.parse(web(service_factory=box.svc).get("/stacks").get_data(as_text=True))
        [note] = [el for el in page.find("div", class_="depnote") if page.within(el).find("strong")[:1]
                  and page.within(el).find("strong")[0].text == "Last join:"]
        assert not page.present("network-fw-apply")
        return json.loads(svc._net_outcome_path().read_text())["console"], "allow 192.168.178.0/24;" in box.nginx.loaded, note.text
    if other_page_saved:
        box.save("meshcore@r2", 8446, nginx_fixture.PUBLIC)
        console, open_, note = after_a_pass()
        assert (console, open_, box.served()) == ("pending", False, {})
        assert "Press Apply" in note and "firewall-apply" not in note
        box.apply()                                        # the operator's
    console, open_, note = after_a_pass()
    assert (console, open_) == ("applied", True)
    assert f"Opened to 192.168.178.0/24: LHPC{' and MeshCore (OpenHop) @r2' * other_page_saved}." in note


def test_a_joined_networks_apply_that_fails_is_not_tried_every_minute_and_its_reason_shows(web, tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    _fake_nmcli(svc, _std_replies())
    config.save_webserver_config(svc._paths, bind="0.0.0.0", remote_exposed=True, allowed_cidrs=["192.168.178.0/24"])
    svc._net_outcome_path().write_text(json.dumps(
        {"ok": True, "uuid": "U", "ssid": "HomeNet", "address": "192.168.178.5/24", "cidr": "192.168.178.0/24",
         "console": "pending", "firewall_cmd": "sudo bash /x/firewall-apply.sh"}))
    monkeypatch.setattr(ControllerService, "firewall_status", lambda self: {"config_ok": True, "live_ok": True})
    from lhpc.core.services import ActionResult
    tried = []
    answers = [ActionResult(False, "the firewall does not cover it", data={"firewall_gate": "pending"}),
               ActionResult(False, "port 8443 is in use by another program")]
    monkeypatch.setattr(ControllerService, "webserver_apply", lambda self, automatic=False, wait=True: tried.append(1) or answers[len(tried) - 1])
    for _pass in range(4):
        svc._network_watch_tick()
    assert len(tried) == 2                                 # the one that the firewall holds back is tried again, the failed one not
    page = htmlq.parse(web(service_factory=lambda: svc).get("/stacks").get_data(as_text=True))
    assert not page.present("network-fw-apply") and "port 8443 is in use by another program" in page.by_id("controller-network").text


def test_service_construction_spawns_no_threads(tmp_path):
    import threading
    before = {t.name for t in threading.enumerate()}
    _svc(tmp_path)
    after = {t.name for t in threading.enumerate()}
    assert before == after


# --- web ------------------------------------------------------------------------------------------


VIEW = {"home": True, "same_range": "", "ap": "lhpc-ap", "silent": False, "authorized": True, "mode": "ap", "active": {}, "read": True, "devices": [], "card": "wlan0", "cuts": {},
        "stored": [{"uuid": "U1", "name": "HomeNet", "type": "802-11-wireless",
                    "autoconnect": False, "priority": "0", "preferred": False}],
        "preferred": {}, "hostname": "zero2w-ref", "outcome": {},
        "scan": [{"ssid": "Other", "signal": 60, "security": "WPA2"}], "pending": False}


def _web(web, tmp_path):
    svc = _svc(tmp_path)
    return svc, web(service_factory=lambda: svc)


def test_web_404_when_unsupported(web, csrf, tmp_path):
    _, c = _web(web, tmp_path)
    assert c.post("/network/scan", data={"_csrf": csrf(c)}).status_code == 404
    assert c.post("/network/scan").status_code == 400      # CSRF first


def test_web_panel_confirm_and_apply(web, csrf, tmp_path, monkeypatch):
    from unittest.mock import patch
    svc, c = _web(web, tmp_path)
    _fake_nmcli(svc, _std_replies())
    config.save_webserver_config(svc._paths, bind="0.0.0.0", remote_exposed=True, allowed_cidrs=["192.168.1.0/24"])
    tok = csrf(c)
    with patch.object(ControllerService, "network_view", lambda self: dict(VIEW)), \
         patch.object(ControllerService, "_ap_profile", lambda self: "lhpc-ap"):
        body = c.get("/stacks").get_data(as_text=True)
        for probe in ("controller-network", "HomeNet", "Known networks",
                      "zero2w-ref.local"):
            assert probe in body, probe
        # unknown op 404s even when supported
        assert c.post("/network/nope", data={"_csrf": tok}).status_code == 404
        # connect stage 1: dedicated confirm page, posting back to the connect route,
        # PSK present only as a password-typed value (never cleartext)
        r = c.post("/network/connect", data={"_csrf": tok, "ssid": "Other", "psk": "pw123"})
        page = r.get_data(as_text=True)
        assert r.status_code == 200
        assert "Join Wi-Fi network" in page
        assert 'action="/network/connect"' in page
        assert ">pw123<" not in page
        # stage 2 -> service spy with the exact kwargs
        seen = {}

        def fake_connect(self, **kw):
            from lhpc.core.services import ActionResult
            seen.update(kw)
            return ActionResult(True, "joining")
        with patch.object(ControllerService, "network_connect", fake_connect):
            r2 = c.post("/network/connect", data={"_csrf": tok, "confirmed": "yes",
                                                  "ssid": "Other", "psk": "pw123",
                                                  "allow_console": "1"})
        assert r2.status_code in (302, 303)
        assert seen["ssid"] == "Other" and seen["apply"] is True
        assert seen["allow_console"] is True and seen["psk"] == "pw123"
        assert seen["without_login"] == []           # these fields come from a question without the red box


# --- CRL clock-jump heal --------------------------------------------------------------------------


def _write_crl(svc, next_update_delta_days: int):
    """A real, parseable CRL with nextUpdate now+delta (negative = expired)."""
    import datetime

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "t")])
    now = datetime.datetime.now(datetime.UTC)
    crl = (x509.CertificateRevocationListBuilder()
           .issuer_name(name)
           .last_update(now - datetime.timedelta(days=30))
           .next_update(now + datetime.timedelta(days=next_update_delta_days))
           .sign(key, hashes.SHA256()))
    from cryptography.hazmat.primitives.serialization import Encoding
    p = svc._paths.under("config", "tls", "client-ca", "crl.pem")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(crl.public_bytes(Encoding.PEM))


def test_crl_refresh_only_when_expired(tmp_path, monkeypatch):
    """LIVE-FOUND: the box's first NTP sync (arriving with the joined WLAN) jumped the clock
    past the CRL's nextUpdate and nginx rejected EVERY client cert. The heal rebuilds the
    CRL and reloads nginx — and never touches a still-valid one.

    The reload is the low-level `webserver.reload()`, NEVER `webserver_apply()`: apply stages
    and promotes the DESIRED policy, so a background heal calling it would push an operator's
    saved-but-unapplied settings live (0.7.0)."""
    from lhpc.core import pki as pki_mod
    from lhpc.core import service_system
    from lhpc.core import webserver as ws_mod
    # A VERIFIED clock: this is the normal rebuild path (the unverified one is in test_clock_gate).
    monkeypatch.setattr(service_system, "read_kernel_time_state",
                        lambda: {"synced": True, "maxerror_us": 1000})
    svc = _svc(tmp_path)
    rebuilt, reloaded, applied = [], [], []
    apply_ok = {"v": True}

    def fake_reload(system, paths):
        reloaded.append(True)
        return ("reloaded", "x") if apply_ok["v"] else ("failed", "nginx said no")
    monkeypatch.setattr(pki_mod, "build_crl", lambda paths: rebuilt.append(True))
    monkeypatch.setattr(ws_mod, "reload", fake_reload)
    monkeypatch.setattr(ControllerService, "webserver_apply",
                        lambda self: applied.append(True))
    assert svc.crl_refresh_if_expired() is False           # no CRL at all -> no-op
    _write_crl(svc, +30)
    assert svc.crl_refresh_if_expired() is False           # valid -> untouched
    assert not rebuilt and not reloaded
    _write_crl(svc, -7)
    apply_ok["v"] = False                                  # rebuild but reload FAILS
    assert svc.crl_refresh_if_expired() is True
    assert rebuilt == [True] and reloaded == [True]
    marker = svc._paths.under("state", "crl-reload-pending")
    assert marker.exists()                                 # AUDIT: retry marker persisted
    _write_crl(svc, +30)                                   # file is fresh again...
    apply_ok["v"] = True
    assert svc.crl_refresh_if_expired() is True            # ...but the marker retries
    assert len(reloaded) == 2 and not marker.exists()      # cleared only on success
    assert applied == [], "the CRL heal reached webserver_apply() — Save != Apply broken"


def test_watchdog_tick_heals_expired_crl(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    _fake_nmcli(svc, {**_std_replies(), "connection modify": (0, "", "")})
    monkeypatch.setattr(lcmod, "current_boot_id", lambda: "boot-1")
    healed = []
    monkeypatch.setattr(ControllerService, "crl_refresh_if_expired",
                        lambda self: healed.append(True) or True)
    svc._network_watch_tick()
    assert healed == [True]


# --- back to AP mode ------------------------------------------------------------------------------


def test_ap_now_changes_no_network_and_spawns_finalize(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    calls = _fake_nmcli(svc, {**_std_replies(
        conns=AP_ROW + CL_JOINS, active="CL-UUID-2:HomeNet:802-11-wireless:wlan0\n"), "connection modify": (0, "", ""),
        AP_PROFILE_Q: (0, "wlan0\nshared\n10.42.0.1/24\n", "")})
    dr = svc.network_ap_now(apply=False)
    assert dr.ok and any("10.42.0.1:8443" in d for d in dr.details)
    spawned = []
    monkeypatch.setattr(lcmod.Lifecycle, "_real_spawn",
                        lambda self, argv, log, cwd=None, env=None:
                        (spawned.append(list(argv)) or 4242))
    monkeypatch.setattr(lcmod, "current_boot_id", lambda: "boot-1")
    res = svc.network_ap_now(apply=True)
    assert res.ok, res.summary
    assert not [c for c in calls if "modify" in c]
    argv = spawned[0]
    assert "_network-finalize" in argv and "AP-UUID-1" in argv   # the AP profile's uuid
    rec = json.loads(svc._net_pending_path().read_text())
    assert rec["op"] == "ap" and rec["uuid"] == "AP-UUID-1"


def test_the_question_names_a_wifi_to_leave_only_on_a_box_that_joined_one(tmp_path):
    for active, leaves in (("CL-UUID-2:HomeNet:802-11-wireless:wlan0\n", True), ("", False)):      # "": on the cable
        svc = _svc(tmp_path / str(leaves))
        _fake_nmcli(svc, _std_replies(active=active))
        asked = svc.network_ap_now()
        assert asked.ok and asked.data["restart"] is False
        assert ("leaves the Wi-Fi" in " ".join(asked.details)) is leaves


def test_web_ap_button_and_confirm(web, csrf, tmp_path, monkeypatch):
    from unittest.mock import patch
    _, c = _web(web, tmp_path)
    tok = csrf(c)
    client_view = {**VIEW, "mode": "client", "ap_auto": True,
                   "active": {"uuid": "U1", "name": "HomeNet",
                              "address": "192.168.178.106/24"}}
    with patch.object(ControllerService, "network_view", lambda self: dict(client_view)), \
         patch.object(ControllerService, "_ap_profile", lambda self: "lhpc-ap"):
        body = c.get("/stacks").get_data(as_text=True)
        assert 'action="/network/ap"' in body               # button in client mode
        # ...but NOT in AP mode
        with patch.object(ControllerService, "network_view", lambda self: dict(VIEW)):
            assert 'action="/network/ap"' not in c.get("/stacks").get_data(as_text=True)
        # stage 1 -> confirm; stage 2 -> service spy
        r = c.post("/network/ap", data={"_csrf": tok})
        page = r.get_data(as_text=True)
        assert r.status_code == 200 and "Start the access point now?" in page
        assert 'action="/network/ap"' in page
        seen = []

        def fake(self, apply=False, **_kw):
            from lhpc.core.services import ActionResult
            seen.append(apply)
            return ActionResult(True, "switching")
        with patch.object(ControllerService, "network_ap_now", fake):
            r2 = c.post("/network/ap", data={"_csrf": tok, "confirmed": "yes"})
        assert r2.status_code in (302, 303) and seen == [True]


# --- SANs + router-DNS discovery ------------------------------------------------------------------


# `nmcli -g DHCP4.OPTION device show <dev>` prints all options on ONE line joined by " | ", keys in
# alphabetical order (the shape measured on NetworkManager 1.54.3; documentation addresses).
_DHCP_DOMAIN = ("broadcast_address = 192.0.2.255 | dhcp_server_identifier = 192.0.2.1 | "
                "domain_name = fritz.box | domain_name_servers = 192.0.2.1 | ip_address = 192.0.2.66 | "
                "requested_domain_name = 1 | requested_domain_search = 1 | routers = 192.0.2.1\n")
_DHCP_NO_DOMAIN = _DHCP_DOMAIN.replace("domain_name = fritz.box | ", "")


@pytest.mark.parametrize("dhcp, domain", [(_DHCP_DOMAIN, "fritz.box"), (_DHCP_NO_DOMAIN, "")],
                         ids=["router-domain", "no-router-domain"])
def test_finalize_derives_fqdn_and_extends_sans(tmp_path, monkeypatch, dhcp, domain):
    """LIVE-FOUND: a phone reaching the box by LAN IP / router name got a cert with no
    matching SAN. The finalize learns the router's DHCP domain, records the phone-friendly
    fqdn in the outcome, and hands address + names into the console extension as SANs.
    Without a router domain there is no fqdn (`requested_domain_name` is not the domain)."""
    import socket as _socket
    svc, _order, _pw = _finalize_svc(tmp_path)
    orig_run = svc._system.runner.run

    def run(argv, timeout=None):
        if argv and argv[0] == "nmcli" and "DHCP4.OPTION" in " ".join(argv):
            class R:
                returncode = 0
                stdout = dhcp
                stderr = ""
            return R
        return orig_run(argv, timeout)
    svc._system.runner.run = run
    _pend(svc, op_id="tok1", allow_console=True)
    seen = {}
    monkeypatch.setattr(lcmod, "current_boot_id", lambda: "boot-1")
    monkeypatch.setattr(ControllerService, "_network_extend_console",
                        lambda self, cidr, ip="", extra_dns=(), **kw:
                        (seen.update(cidr=cidr, ip=ip, dns=list(extra_dns))
                         or ("applied", "", "ok")))
    rc = svc.network_finalize(uuid="CL-UUID-2", op_id="tok1", delay=0.0)
    assert rc == 0
    host = _socket.gethostname()
    out = json.loads(svc._net_outcome_path().read_text())
    assert out["ok"] is True and out["address"] == "192.168.178.42/24"
    assert seen["ip"] == "192.168.178.42"
    if domain:
        assert out.get("fqdn") == f"{host}.{domain}"
        assert seen["dns"] == [host, f"{host}.local", f"{host}.{domain}"]
    else:
        assert "fqdn" not in out
        assert seen["dns"] == [host, f"{host}.local"]


def test_extend_console_saves_sans_and_reissues(tmp_path, monkeypatch):
    from lhpc.core import config as _config
    from lhpc.core import pki as pki_mod
    svc = _svc(tmp_path)
    issued = {}
    monkeypatch.setattr(pki_mod, "issue_server_cert",
                        lambda paths, dns_sans, ip_sans, days, **kw: issued.update(
                            dns=list(dns_sans), ip=list(ip_sans), validity=kw.get("validity")))
    monkeypatch.setattr(ControllerService, "webserver_apply", lambda self: __import__(
        "lhpc.core.services", fromlist=["ActionResult"]).ActionResult(True, "applied"))
    # an enabled remote STACK PROXY must be extended too (live-found: 8444 answered 403)
    _config.save_stackweb_config(svc._paths, "meshcom", mode="lan", port=8444,
                                 access_mode="local-open-remote-auth",
                                 allowed_cidrs=["10.42.0.0/24"])
    nginx_fixture.console_open(svc, "10.42.0.0/24")
    state, _cmd, _msg = svc._network_extend_console("192.168.178.0/24",
                                                    ip="192.168.178.42",
                                                    extra_dns=["h", "h.local",
                                                               "h.fritz.box"])
    assert state == "applied"
    cfg = _config.load_config(svc._paths).webserver
    assert "192.168.178.42" in cfg.ip_sans
    assert "h.fritz.box" in cfg.dns_sans and "h.local" in cfg.dns_sans
    assert issued["ip"] and "192.168.178.42" in issued["ip"]     # cert reissued with them
    assert issued["validity"] is None                            # verified clock: normal dates
    swc = _config.load_config(svc._paths).stackweb.get("meshcom")
    assert swc is not None and swc.enabled and swc.remote        # fixture really is exposable
    assert "192.168.178.0/24" in swc.allowed_cidrs               # proxy allowlist extended
    assert "10.42.0.0/24" in swc.allowed_cidrs                   # existing scope kept


LOGIN, HOTEL = "local-open-remote-auth", "192.168.178.0/24"          # the network `_finalize_svc` joins


def _open_box(svc, monkeypatch, console, page_access, networks=("10.42.0.0/24",)):
    """Console and one stack page open to the AP's network with these access modes. Returns the page's id."""
    from lhpc.core.services import ActionResult
    radios_fixture.write(svc._paths.runtime_root)
    page = next(p.page_id for p in svc.web_pages() if p.page_id.startswith("meshcom"))
    config.save_stackweb_config(svc._paths, page, mode="lan", port=8444, access_mode=page_access, allowed_cidrs=["10.42.0.0/24"])
    nginx_fixture.console_open(svc, *networks, access_mode=console)
    monkeypatch.setattr(ControllerService, "webserver_apply", lambda self: ActionResult(True, "applied"))
    monkeypatch.setattr(lcmod, "current_boot_id", lambda: "boot-1")
    return page


def _opened(svc, page):
    """[console, page]: does the nginx config LHPC renders let the joined network in?"""
    from lhpc.core import webserver
    svc._invalidate_config()
    saved = svc.config()
    conf = webserver.render_nginx_config(svc._paths, saved.webserver, svc._stack_web_proxies())
    lists = [HOTEL in saved.webserver.allowed_cidrs, HOTEL in saved.stackweb[page].allowed_cidrs]
    assert conf.count(f"allow {HOTEL};") == sum(lists)
    return lists


@pytest.mark.parametrize("console, page_access, names", [
    (LOGIN, LOGIN, None), (LOGIN, "auth-everywhere", None), (LOGIN, "no-auth", "PAGE"),
    ("no-auth", LOGIN, "the console"), ("no-auth", "no-auth", "the console, PAGE")])
@pytest.mark.parametrize("tick", [True, False])
def test_a_join_opens_what_has_no_login_only_after_a_tick_beside_its_name(web, csrf, tmp_path, monkeypatch, console,
                                                                          page_access, names, tick):
    """From the panel's form over the question to the finished join. The question has the tick, off at first; with something
    open without a login it stands in a red box with the names, and it opens everything or nothing."""
    svc, _order, _pw = _finalize_svc(tmp_path)
    page = _open_box(svc, monkeypatch, console, page_access)
    names = names and names.replace("PAGE", next(p.label for p in svc.web_pages() if p.page_id == page))
    monkeypatch.setattr(ControllerService, "_network_authorized", lambda self: True)
    monkeypatch.setattr(ControllerService, "firewall_gate_activation", lambda self, ports, action_hint="": (True, "", []))
    helper: list = []
    monkeypatch.setattr(lcmod.Lifecycle, "_real_spawn", lambda self, argv, log, cwd=None, env=None: helper.append(argv) or 4242)
    c = web(service_factory=lambda: svc)

    def ticks(form):
        return [(e["type"], e.has_attr("checked")) for e in form.find("input", name="allow_console")]

    def press(form, **typed):
        """What a browser sends: the hidden fields, and the tick's box when it is ticked."""
        sent = {e["name"]: e["value"] for e in form.find("input") if e["name"] and (e["type"] != "checkbox" or tick)}
        return htmlq.parse(c.post("/network/connect", data={**sent, **typed}).get_data(as_text=True))

    def shown():
        svc._net_view_invalidate()
        return htmlq.parse(c.get("/stacks").get_data(as_text=True))
    panel = shown()
    [form] = [f for e in panel.find("form", action="/network/connect") if (f := panel.within(e)).find("input", name="ssid")]
    assert ticks(form) == []
    asked = press(form, ssid="", uuid="CL-UUID-2")
    form = asked.within(asked.find("form", action="/network/connect")[0])
    assert ticks(form) == [("checkbox", False)]
    assert ("LHPC does not open itself to HomeNet" in asked.text) is (names is None)      # else the red box says it
    red = form.by_id("without-login")
    assert (red is not None) is (names is not None)
    if names:
        assert f"everybody in this Wi-Fi could open {names}." in red.text and ticks(form.within(red))
    press(form)
    [argv] = helper
    assert svc.network_finalize(uuid="CL-UUID-2", op_id=argv[argv.index("--op-id") + 1], delay=0.0) == 0

    assert _opened(svc, page) == [tick, tick]
    said = shown().by_id("controller-network").text
    opened = said.partition("Opened to")[2][:60]
    assert (HOTEL in opened, "LHPC" in opened) == (tick, tick) and "Not all" not in said and "Not opened" not in said
    assert ("the tick was off" in said) is not tick
    assert (f"Allowed from there without a login: {names}." in said) is (tick and names is not None)


@pytest.mark.parametrize("tick", [True, False])
@pytest.mark.parametrize("console, page, already", [
    ("192.168.0.0/16", HOTEL, True), (HOTEL, "10.42.0.0/24", False), ("10.42.0.0/24", HOTEL, False), (None, None, False)])
def test_a_join_says_when_the_network_was_allowed_before(web, tmp_path, monkeypatch, console, page, already, tick):
    """All that was opened to a network lets this one in already; with one that does not, or with nothing opened, it is no news."""
    svc, _order, _pw = _finalize_svc(tmp_path)
    if console:
        config.save_stackweb_config(svc._paths, _open_box(svc, monkeypatch, LOGIN, LOGIN, networks=(console,)), allowed_cidrs=[page])
        nginx_fixture.runs_saved(svc)
    monkeypatch.setattr(lcmod, "current_boot_id", lambda: "boot-1")
    monkeypatch.setattr(ControllerService, "_network_authorized", lambda self: True)
    _pend(svc, allow_console=tick)
    assert svc.network_finalize(uuid="CL-UUID-2", op_id="tok1", delay=0.0) == 0
    svc._net_view_invalidate()
    said = htmlq.parse(web(service_factory=lambda: svc).get("/stacks").get_data(as_text=True)).by_id("controller-network").text
    assert (f"Already open: {HOTEL} was allowed before" in said) is already
    assert ("the tick was off" in said) is not (already or tick)


@pytest.mark.parametrize("tick", [True, False], ids=["ticked", "not ticked"])
@pytest.mark.parametrize("firewall, says", [
    ("the list", f"cannot confirm that the firewall lets {HOTEL} in"), ("the look breaks off", f"cannot confirm that the firewall lets {HOTEL} in"),
    ("a page waits", "before the firewall is applied"), ("a page without a login waits", "before the firewall is applied"), ("not known", "before the firewall is applied"), ("waits for the Apply alone", ""),
    ("the list, a page without a login", f"cannot confirm that the firewall lets {HOTEL} in"), ("waits for the Apply alone, a page without a login", "")],
    ids=["the list", "the look breaks off", "a page waits", "a page without a login waits", "not known", "waits for the Apply alone",
         "the list, a page without a login", "waits for the Apply alone, a page without a login"])
def test_a_join_does_not_call_a_network_open_that_the_firewall_keeps_out(web, tmp_path, monkeypatch, firewall, says, tick):
    """nginx let it in before."""
    svc, _order, _pw = _finalize_svc(tmp_path)
    others = ("0.0.0.0/0", "10.42.0.0/24") if firewall.startswith("the list") else ("192.168.0.0/16",)
    no_login = "without a login" in firewall
    page = _open_box(svc, monkeypatch, LOGIN, "no-auth" if no_login else LOGIN, networks=others)
    applied = ControllerService.firewall_candidate(svc) if firewall.startswith("a page") else None
    monkeypatch.setattr(ControllerService, "_fw_applied_candidate", lambda self: applied)
    config.save_stackweb_config(svc._paths, page, allowed_cidrs=["192.168.0.0/16"])
    nginx_fixture.runs_saved(svc)
    green = [firewall.startswith("the list")]
    monkeypatch.setattr(ControllerService, "_fw_integration_state", lambda self: "present")
    monkeypatch.setattr(ControllerService, "firewall_status", lambda self: {
        "config_ok": green[0], "live_ok": green[0], "candidate": self.firewall_candidate()})
    joined = []
    if firewall == "the look breaks off":
        monkeypatch.setattr(ControllerService, "_fw_applied_candidate", lambda self: None if joined else 1 / 0)
    if firewall.startswith("waits for the Apply alone"):
        monkeypatch.setattr(ControllerService, "webserver_apply", lambda self: green.__setitem__(0, True) or ActionResult(True, "applied"))
    monkeypatch.setattr(ControllerService, "_network_authorized", lambda self: True)
    _pend(svc, allow_console=tick)
    assert svc.network_finalize(uuid="CL-UUID-2", op_id="tok1", delay=0.0) == 0
    joined.append(True)
    svc._net_view_invalidate()
    page = htmlq.parse(web(service_factory=lambda: svc).get("/stacks").get_data(as_text=True))
    said = " ".join(page.by_id("network-outcome").text.split())
    assert "Already open" not in said and "Open there before" not in said
    told = "Allowed from there" if tick and not says else "That also opens" if tick and "before" in says else "The web server settings allow from there"
    assert [w for w in ("Allowed from there", "That also opens", "The web server settings allow from there") if f"{w} without a login: MeshCom" in said] == [told] * no_login
    assert "another network." in said or not (tick and "the list" in firewall), said
    if tick and not says:
        assert f"Opened to {HOTEL}: LHPC and MeshCom" in said and "firewall" not in said, said
    elif tick:
        assert page.present("network-fw-apply") is ("before" in says) and "Press Apply" not in said, said
        head, _, why = said.partition(f"Not all counts as open to {HOTEL}")[2].partition(": ")
        assert says in why and ("LHPC and MeshCom" in head) is ("before" in says) and "onsole" not in said, said
    else:
        head, _, why = said.partition("At the join: ")
        assert "Nothing more was opened to that network (the tick was off)." in head and says in why, said
        assert "the web server lets it into LHPC and MeshCom" in why, said


@pytest.mark.parametrize("before", [True, False], ids=["the page alone", "LHPC too"])
def test_a_join_names_what_waits_for_the_firewall(web, tmp_path, monkeypatch, before):
    """LHPC's own settings let the network in already, the tick adds the page. `before`: the firewall lets it into LHPC too."""
    svc, _order, _pw = _finalize_svc(tmp_path)
    _open_box(svc, monkeypatch, LOGIN, LOGIN, networks=("192.168.0.0/16",))
    nginx_fixture.runs_saved(svc)
    applied = ControllerService.firewall_candidate(svc)
    if not before:
        applied["proxy_ingress"] = [{**e, "allow_cidrs": ["10.42.0.0/24"]} for e in applied["proxy_ingress"]]
    monkeypatch.setattr(ControllerService, "_fw_applied_candidate", lambda self: applied)
    monkeypatch.setattr(ControllerService, "_fw_integration_state", lambda self: "present")
    monkeypatch.setattr(ControllerService, "firewall_status", lambda self: {
        "config_ok": False, "live_ok": False, "candidate": self.firewall_candidate()})
    monkeypatch.setattr(ControllerService, "_network_authorized", lambda self: True)
    _pend(svc, allow_console=True)
    assert svc.network_finalize(uuid="CL-UUID-2", op_id="tok1", delay=0.0) == 0
    svc._net_view_invalidate()
    page = htmlq.parse(web(service_factory=lambda: svc).get("/stacks").get_data(as_text=True))
    said = " ".join(page.by_id("network-outcome").text.split())
    head, _, why = said.partition(f"Not all counts as open to {HOTEL}")[2].partition(": ")
    assert "MeshCom" in head and ("LHPC" in head) is not before and "before the firewall is applied" in why, said
    assert page.present("network-fw-apply") and "onsole" not in said, said


def _answered(svc, **record):
    """The record of a join whose tick was set under the red box."""
    _pend(svc, allow_console=True)
    svc._net_pending_path().write_text(json.dumps({**json.loads(svc._net_pending_path().read_text()), "without_login": ["console", *svc.config().stackweb], **record}))


@pytest.mark.parametrize("access, named, state", [
    (LOGIN, False, "applied"), (LOGIN, False, "pending"), (LOGIN, True, "applied"),
    ("no-auth", False, "refused"), ("no-auth", True, "refused")])
def test_the_panel_names_a_page_that_lost_its_login_while_the_box_joined(web, tmp_path, monkeypatch, access, named, state):
    """The question did not name it, so it stays closed in the joined network; one that was named opens and is not called
    left out. A console that lost its login keeps all closed."""
    from lhpc.core.services import ActionResult
    svc, _order, _pw = _finalize_svc(tmp_path)
    page = _open_box(svc, monkeypatch, access, "no-auth")
    monkeypatch.setattr(ControllerService, "_network_authorized", lambda self: True)
    if state == "pending":
        monkeypatch.setattr(ControllerService, "webserver_apply", lambda self: ActionResult(
            False, "the firewall waits", next_commands=["sudo lhpc firewall-apply"]))
    _answered(svc, without_login=[page] if named else [])
    assert svc.network_finalize(uuid="CL-UUID-2", op_id="tok1", delay=0.0) == 0
    svc._net_view_invalidate()
    assert svc.network_view()["outcome"]["console"] == state and _opened(svc, page) == [state != "refused", named and state != "refused"]
    said = htmlq.parse(web(service_factory=lambda: svc).get("/stacks").get_data(as_text=True)).by_id("controller-network").text
    label = next(p.label for p in svc.web_pages() if p.page_id == page)
    left = said.partition("Not opened")[2][:60]
    assert (label in left, "the console" in left) == (not named, access == "no-auth")


def test_a_tick_that_opened_nothing_does_not_say_opened(web, tmp_path, monkeypatch):
    """LHPC was open there before, and the page lost its login after the question."""
    svc, _order, _pw = _finalize_svc(tmp_path)
    _open_box(svc, monkeypatch, LOGIN, "no-auth", networks=("192.168.0.0/16",))
    nginx_fixture.runs_saved(svc)
    monkeypatch.setattr(ControllerService, "_network_authorized", lambda self: True)
    _answered(svc, without_login=[])
    assert svc.network_finalize(uuid="CL-UUID-2", op_id="tok1", delay=0.0) == 0
    svc._net_view_invalidate()
    said = htmlq.parse(web(service_factory=lambda: svc).get("/stacks").get_data(as_text=True)).by_id("network-outcome").text
    assert "Not opened: MeshCom" in said and "Opened to" not in said, said


@pytest.mark.parametrize("commands, said", [
    (["sudo bash /x/firewall-apply.sh"], "That also opens without a login: the console, "), ([], "Not all counts as open")])
def test_a_join_that_is_not_in_force_yet_is_not_called_allowed(web, tmp_path, monkeypatch, commands, said):
    """The lists are saved, nginx does not have them: a firewall step waits, or the apply failed."""
    from lhpc.core.services import ActionResult
    svc, _order, _pw = _finalize_svc(tmp_path)
    _open_box(svc, monkeypatch, "no-auth", "no-auth")
    monkeypatch.setattr(ControllerService, "_network_authorized", lambda self: True)
    monkeypatch.setattr(ControllerService, "webserver_apply", lambda self: ActionResult(False, "no", next_commands=commands))
    _answered(svc)
    assert svc.network_finalize(uuid="CL-UUID-2", op_id="tok1", delay=0.0) == 0
    svc._net_view_invalidate()
    page = htmlq.parse(web(service_factory=lambda: svc).get("/stacks").get_data(as_text=True))
    shown = page.by_id("controller-network").text
    assert said in shown and "Allowed from there" not in shown
    assert ("The web server settings allow from there without a login: the console, " in shown) is not bool(commands)
    assert ("is let in at the next Apply" in shown) is not bool(commands)            # the firewall's step names its own way
    box = page.by_id("network-outcome")
    assert box.has_class("depnote-warn") and page.present("network-fw-apply") is bool(commands)


@pytest.mark.parametrize("tick, state, why, told", [
    (True, "refused", "an install runs.", "The web server settings allow from there"),
    (True, "error", "disk full", "The web server settings allow from there"),
    (True, "refused", open_network.UNAPPLIED, "The web server settings allow from there"), (False, "", "", "Allowed from there")],
    ids=["busy", "the save fails", "settings not applied", "not ticked"])
def test_a_join_that_opens_nothing_names_what_is_open_without_a_login(web, tmp_path, monkeypatch, tick, state, why, told):
    """It was open there before. The words after such a tick speak of the settings: nginx may still run others."""
    svc, _order, _pw = _finalize_svc(tmp_path)
    page = _open_box(svc, monkeypatch, LOGIN, "no-auth", networks=("192.168.0.0/16",))
    config.save_stackweb_config(svc._paths, page, allowed_cidrs=["192.168.0.0/16"])
    if why != open_network.UNAPPLIED:
        nginx_fixture.runs_saved(svc)
    monkeypatch.setattr(ControllerService, "_network_authorized", lambda self: True)
    monkeypatch.setattr(open_network, "let_in", lambda *_a, **_k: (state, why))
    _pend(svc, allow_console=tick)
    assert svc.network_finalize(uuid="CL-UUID-2", op_id="tok1", delay=0.0) == 0
    svc._net_view_invalidate()
    said = " ".join(htmlq.parse(web(service_factory=lambda: svc).get("/stacks").get_data(as_text=True)).by_id("network-outcome").text.split())
    known = why != open_network.UNAPPLIED
    assert ("Already open" in said) is known and ("Not all counts as open" in said) is not known, said
    assert (f"{'Nothing more was opened' if known else 'Not all counts as open'} to {HOTEL}: {why.rstrip('.')}. The" in said) is tick, said
    assert f"{told} without a login: MeshCom" in said and said.count("without a login") == 1, said


def test_a_join_whose_tick_is_refused_shows_in_the_warning_colour(web, tmp_path, monkeypatch):
    svc, _order, _pw = _finalize_svc(tmp_path)
    _open_box(svc, monkeypatch, LOGIN, LOGIN)
    monkeypatch.setattr(ControllerService, "_network_authorized", lambda self: True)
    monkeypatch.setattr(open_network, "let_in", lambda *_a, **_k: ("refused", "more is open now"))
    _answered(svc)
    assert svc.network_finalize(uuid="CL-UUID-2", op_id="tok1", delay=0.0) == 0
    svc._net_view_invalidate()
    page = htmlq.parse(web(service_factory=lambda: svc).get("/stacks").get_data(as_text=True))
    box = page.by_id("network-outcome")
    assert box.has_class("depnote-warn") and "Not all counts as open" in box.text and "more is open now" in box.text


@pytest.mark.parametrize("console, opened", [(LOGIN, [True, False]), ("no-auth", [False, False])])
def test_a_record_without_the_answer_opens_nothing_without_a_login(tmp_path, monkeypatch, console, opened):
    """The record of an older version, or of a question that had no red box."""
    svc, _order, _pw = _finalize_svc(tmp_path)
    page = _open_box(svc, monkeypatch, console, "no-auth")
    _pend(svc, allow_console=True)
    assert svc.network_finalize(uuid="CL-UUID-2", op_id="tok1", delay=0.0) == 0
    assert _opened(svc, page) == opened
    assert json.loads(svc._net_outcome_path().read_text())["without_login"] == []


def test_a_ticked_join_leaves_a_console_closed_that_was_never_opened(tmp_path, monkeypatch):
    """Only the page was opened to a network; the access point's tick alone opens such a console."""
    svc, _order, _pw = _finalize_svc(tmp_path)
    page = _open_box(svc, monkeypatch, LOGIN, LOGIN)
    config.save_webserver_config(svc._paths, bind="127.0.0.1", remote_exposed=False)
    nginx_fixture.runs_saved(svc)
    _pend(svc, allow_console=True)
    assert svc.network_finalize(uuid="CL-UUID-2", op_id="tok1", delay=0.0) == 0
    assert _opened(svc, page) == [False, True] and not svc.config().webserver.remote_exposed


@pytest.mark.parametrize("tick, named, starts", [(True, [], False), (True, ["console"], False), (True, ["console", "PAGE"], True),
                                                 (False, [], True)])
def test_a_join_is_refused_when_more_has_no_login_than_its_question_named(tmp_path, monkeypatch, tick, named, starts):
    """A login was switched off after the question: nothing is changed, and the refusal names what is new. A join without
    the tick opens nothing, so it is not refused."""
    svc, *_ = _finalize_svc(tmp_path)
    page = _open_box(svc, monkeypatch, "no-auth", "no-auth")
    monkeypatch.setattr(ControllerService, "_network_authorized", lambda self: True)
    helper = []
    monkeypatch.setattr(lcmod.Lifecycle, "_real_spawn", lambda self, argv, log, cwd=None, env=None: helper.append(argv) or 4242)
    res = svc.network_connect(uuid="CL-UUID-2", allow_console=tick, without_login=[page if n == "PAGE" else n for n in named], apply=True)
    label = next(p.label for p in svc.web_pages() if p.page_id == page)
    assert res.ok is starts and len(helper) == starts and svc._net_pending_path().exists() is starts
    assert starts or (label in res.summary and ("the console" in res.summary) is (not named))


@pytest.mark.parametrize("console", [LOGIN, "no-auth"])
def test_a_console_open_to_every_network_does_not_keep_its_pages_closed(tmp_path, monkeypatch, console):
    """The step adds nothing to such a console's list, and opens the pages the question named."""
    svc, _order, _pw = _finalize_svc(tmp_path)
    page = _open_box(svc, monkeypatch, console, "no-auth", networks=("0.0.0.0/0",))
    _answered(svc)
    assert svc.network_finalize(uuid="CL-UUID-2", op_id="tok1", delay=0.0) == 0
    assert _opened(svc, page) == [False, True] and svc.config().webserver.allowed_cidrs == ("0.0.0.0/0",)
    out = json.loads(svc._net_outcome_path().read_text())
    assert out["console"] == "applied" and ("the console" in out["without_login"]) is (console == "no-auth")


@pytest.mark.parametrize("console", [LOGIN, "no-auth"])
def test_the_answer_never_makes_the_console_public(tmp_path, monkeypatch, console):
    """The joined network and the saved list together cover the whole address space: refused, nothing saved."""
    svc, _order, _pw = _finalize_svc(tmp_path)
    page = _open_box(svc, monkeypatch, console, "no-auth", networks=("0.0.0.0/1",))
    assert svc._network_extend_console("128.0.0.0/1", without_login=["console", page])[0] == "refused"
    svc._invalidate_config()
    assert svc.config().webserver.allowed_cidrs == ("0.0.0.0/1",) and svc.config().stackweb[page].allowed_cidrs == ("10.42.0.0/24",)


def test_wlan_join_decides_provisional_under_the_pki_lock(tmp_path, monkeypatch):
    """P1 (0.7.0 audit): the WLAN-join reissue decided `provisional` BEFORE taking the PKI lock.
    Joining a WLAN is exactly what brings the first NTP sync, so the watchdog can normalise and
    clear the marker while this call waits for the lock -- a stale decision then mints a
    provisional leaf with the marker gone, which nothing ever normalises again."""
    from lhpc.core import pki as pki_mod
    from lhpc.core import service_system
    svc = _svc(tmp_path)
    monkeypatch.setattr(service_system, "read_kernel_time_state",
                        lambda: {"synced": False, "maxerror_us": 1000})
    assert svc.webserver_init().ok and pki_mod.provisional_pending(svc._paths)
    monkeypatch.setattr(service_system, "read_kernel_time_state",   # verified by join time
                        lambda: {"synced": True, "maxerror_us": 1000})
    nginx_fixture.console_open(svc, "10.42.0.0/24")
    monkeypatch.setattr(ControllerService, "webserver_apply", lambda self: __import__(
        "lhpc.core.services", fromlist=["ActionResult"]).ActionResult(True, "applied"))
    real_lock = svc._pki_lock

    def the_watchdog_wins_the_lock_first(operation, target=""):
        if operation == "wlan-join-reissue":
            assert svc.pki_clock_normalise() == "normalised"   # marker cleared while we waited
        return real_lock(operation, target)
    monkeypatch.setattr(svc, "_pki_lock", the_watchdog_wins_the_lock_first)

    state, _cmd, _msg = svc._network_extend_console("192.168.178.0/24", ip="192.168.178.42",
                                                    extra_dns=["h.local"])
    assert state == "applied"
    assert not pki_mod.provisional_pending(svc._paths)
    assert pki_mod.server_cert_is_provisional(svc._paths) is False, \
        "a provisional leaf was minted after normalisation had cleared the marker"



def test_wlan_join_under_a_verified_clock_dates_the_leaf_while_the_marker_is_set(tmp_path, monkeypatch):
    """C13: the marker is still set (commissioned without a verified clock, not yet normalised),
    but the clock is verified by join time. As `init`, the join's reissue is dated from the clock,
    not the fixed provisional window; the marker stays for the normalisation."""
    from lhpc.core import pki as pki_mod
    from lhpc.core import service_system
    svc = _svc(tmp_path)
    monkeypatch.setattr(service_system, "read_kernel_time_state",
                        lambda: {"synced": False, "maxerror_us": 1000})
    assert svc.webserver_init().ok and pki_mod.provisional_pending(svc._paths)
    monkeypatch.setattr(service_system, "read_kernel_time_state",
                        lambda: {"synced": True, "maxerror_us": 1000})
    nginx_fixture.console_open(svc, "198.51.100.0/24")
    monkeypatch.setattr(ControllerService, "webserver_apply", lambda self: __import__(
        "lhpc.core.services", fromlist=["ActionResult"]).ActionResult(True, "applied"))
    state, _cmd, msg = svc._network_extend_console("192.0.2.0/24", ip="192.0.2.42",
                                                   extra_dns=["h.local"])
    assert state == "applied", msg
    assert pki_mod.server_cert_is_provisional(svc._paths) is False
    assert pki_mod.provisional_pending(svc._paths)

# --- audit round: parser, preflight, finalize gate, retry stamp -----------------------------------


def test_nm_split_handles_escaped_colons():
    """AUDIT: NM escapes literal colons as \\: in terse output — names/SSIDs with colons
    must survive parsing."""
    s = ControllerService._nm_split
    assert s("UUID-1:Cafe\\: Lounge:802-11-wireless:yes:10") == \
        ["UUID-1", "Cafe: Lounge", "802-11-wireless", "yes", "10"]
    assert s("plain:no-escape") == ["plain", "no-escape"]
    assert s("tail\\\\:x") == ["tail\\", "x"]


def test_a_join_that_keeps_the_console_is_refused_while_the_settings_do_not_read(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    calls = _fake_nmcli(svc, _std_replies())
    monkeypatch.setattr(lcmod, "current_boot_id", lambda: "boot-1")
    config.save_webserver_config(svc._paths, bind="0.0.0.0", remote_exposed=True, allowed_cidrs=["10.42.0.0/24"])
    settings_fixture.spoil(tmp_path)
    svc._invalidate_config()
    res = svc.network_connect(ssid="HomeNet2", psk="x", allow_console=True, apply=True)
    assert not res.ok and open_network.UNREAD in res.summary and "; compare with " in res.summary and "clear the tick" in res.summary
    assert svc._net_console_gate()[0] is False                                           # nor by the defaults, which open no port
    assert not svc._net_pending_path().exists() and not any("add" in c for c in calls)     # the access point stays
    svc.network_connect(ssid="HomeNet2", psk="x", allow_console=False, apply=True)
    assert any("add" in c for c in calls)                                                # with SSH only the join goes on


def test_connect_refuses_while_old_firewall_rules_loaded(tmp_path, monkeypatch):
    """AUDIT (lockout): an existing install still running the old AP-scoped nft rules must
    NOT drop its AP — the join is refused with the migration command until the one-time
    firewall apply ran. Checkbox-off joins skip the gate (SSH-only accepted)."""
    svc = _svc(tmp_path)
    nginx_fixture.console_open(svc, "10.42.0.0/24")
    _fake_nmcli(svc, _std_replies())
    monkeypatch.setattr(lcmod, "current_boot_id", lambda: "boot-1")
    monkeypatch.setattr(ControllerService, "firewall_gate_activation",
                        lambda self, ports, action_hint="":
                        (False, "firewall pending", ["sudo bash /rt/firewall-apply.sh"]))
    res = svc.network_connect(ssid="HomeNet2", psk="x", allow_console=True, apply=True)
    assert not res.ok and "firewall" in res.summary
    assert any("firewall-apply" in c for c in res.next_commands)
    assert not svc._net_pending_path().exists()            # AP untouched, nothing armed
    # checkbox off -> the gate is skipped (operator accepted SSH-only)
    spawned = []
    monkeypatch.setattr(lcmod.Lifecycle, "_real_spawn",
                        lambda self, argv, log, cwd=None, env=None:
                        (spawned.append(argv) or 4242))
    _fake_nmcli(svc, {**_std_replies(),
        "connection add": (0, "Connection 'X' "
                              "(33333333-4444-5555-6666-777777777777) successfully added.\n",
                           "")})
    res2 = svc.network_connect(ssid="X", psk="x", allow_console=False, apply=True)
    assert res2.ok and spawned


def test_finalize_requires_a_matching_record(tmp_path, monkeypatch):
    """AUDIT (fail-open): NO record, or a record for a DIFFERENT uuid, must refuse — and
    the record's own allow_console decides."""
    svc, _order, _pw = _finalize_svc(tmp_path)
    monkeypatch.setattr(lcmod, "current_boot_id", lambda: "boot-1")
    # no record at all -> refuse, nothing activated, no outcome
    rc = svc.network_finalize(uuid="CL-UUID-2", op_id="tok1", delay=0.0)
    assert rc == 1 and not svc._net_outcome_path().exists()
    # record for ANOTHER uuid with the same token -> refuse
    _pend(svc, op_id="tok1", uuid="OTHER-UUID")
    rc = svc.network_finalize(uuid="CL-UUID-2", op_id="tok1", delay=0.0)
    assert rc == 1 and svc._net_pending_path().exists()
    svc._net_pending_path().unlink()
    # record says allow_console FALSE -> no console extension
    _pend(svc, op_id="tok1", allow_console=False)
    called = []
    monkeypatch.setattr(ControllerService, "_network_extend_console",
                        lambda self, cidr, ip="", extra_dns=(), **kw:
                        (called.append(True) or ("applied", "", "x")))
    rc = svc.network_finalize(uuid="CL-UUID-2", op_id="tok1", delay=0.0)
    assert rc == 0 and not called                          # record decides: console off


def test_finalize_refuses_stale_and_other_boot_records_even_with_token(tmp_path,
                                                                       monkeypatch):
    """a revived helper past the TTL, or one from another boot, must never act
    even with a matching token — freshness is checked in finalize itself (never via the
    pruning gate), and the record is left alone."""
    svc, _order, _pw = _finalize_svc(tmp_path)
    monkeypatch.setattr(lcmod, "current_boot_id", lambda: "boot-1")
    # stale same-boot: uptime 100 now, requested at -200 => age 300 > TTL 180
    _pend(svc, op_id="tok1", uptime0=-200.0)
    rc = svc.network_finalize(uuid="CL-UUID-2", op_id="tok1", delay=0.0)
    assert rc == 1
    assert svc._net_pending_path().exists()                # untouched
    assert not svc._net_outcome_path().exists()
    # other boot, matching token
    _pend(svc, op_id="tok1", boot="other-boot")
    rc = svc.network_finalize(uuid="CL-UUID-2", op_id="tok1", delay=0.0)
    assert rc == 1 and not svc._net_outcome_path().exists()


def test_connect_preflight_exception_fails_closed(tmp_path, monkeypatch):
    """an unverifiable firewall refuses the join — never allowed=True."""
    svc = _svc(tmp_path)
    nginx_fixture.console_open(svc, "10.42.0.0/24")
    _fake_nmcli(svc, _std_replies())
    monkeypatch.setattr(lcmod, "current_boot_id", lambda: "boot-1")

    def boom(self, ports, action_hint=""):
        raise RuntimeError("receipt unreadable")
    monkeypatch.setattr(ControllerService, "firewall_gate_activation", boom)
    res = svc.network_connect(ssid="HomeNet2", psk="x", allow_console=True, apply=True)
    assert not res.ok and any("unverifiable" in d for d in res.details)
    assert not svc._net_pending_path().exists()


def test_finalize_refuses_malformed_record_shape(tmp_path, monkeypatch):
    """the record is the sole authority, so its shape is strict — truthy
    non-bool allow_console, a non-canonical pwfile path, an unknown op, and an ap record
    claiming console/secret are all refused without acting."""
    svc, order, _pw = _finalize_svc(tmp_path)
    monkeypatch.setattr(lcmod, "current_boot_id", lambda: "boot-1")
    was = {"card": "wlan0", "address": "", "armed": False}

    def rec(**over):
        base = {"op": "connect", "uuid": "CL-UUID-2", "ssid": "HomeNet",
                "boot_id": "boot-1", "requested_uptime": 100.0, "op_id": "tok1",
                "allow_console": False, "pwfile": "", "was": was}
        base.update(over)
        svc._net_pending_path().write_text(json.dumps(base))

    for bad in ({"allow_console": "false"},              # bool("false") is True
                {"pwfile": "/etc/shadow"},               # record-supplied path
                {"op": "bogus"},
                {"op": "ap", "allow_console": True},
                {"allow_console": True, "without_login": "console"},
                {"allow_console": True, "without_login": True},          # a yes that names nothing
                {"allow_console": True, "without_login": ["console", 1]},
                {"without_login": ["console"]},          # the answer without the tick
                {"op": "ap", "without_login": ["console"]},
                {"allow_console": True, "pages": "console"},
                {"op": "ap", "pwfile": str(tmp_path / "state" / "network-psk-tok1")},
                {"op": "ap", "was": None}, {"op": "ap", "was": "wlan0"},         # no way back after a failed start
                {"op": "ap", "was": was | {"armed": "no"}}, {"op": "ap", "was": {"card": "wlan0"}},
                {"op": "ap", "was": None, "made": True}):                        # `lhpc-ap` is never made by a start
        rec(**bad)
        assert svc.network_finalize(uuid="CL-UUID-2", op_id="tok1", delay=0.0) == 1, bad
        assert order == [] and not svc._net_outcome_path().exists(), bad


def test_network_view_reports_the_ap_ssid(tmp_path):
    # On the own AP the dashboard's Network row shows its SSID: the profile name "lhpc-ap" is not what a phone sees.
    svc = _svc(tmp_path)
    _fake_nmcli(svc, {**_std_replies(active="AP-UUID-1:lhpc-ap:802-11-wireless:wlan0\n"
                                            "ETH-UUID:Wired connection 1:802-3-ethernet:eth0\n"),
                      "802-11-wireless.ssid connection show AP-UUID-1": (0, "zero2w-ref\n", "")})
    nv = svc.network_view()
    assert nv["mode"] == "ap" and nv["ap_ssid"] == "zero2w-ref"


def test_network_view_shows_the_first_address_of_the_wifi(tmp_path):
    svc = _svc(tmp_path)
    _fake_nmcli(svc, _std_replies(active="CL-UUID-2:HomeNet:802-11-wireless:wlan0\n"
                                         "ETH-UUID:Wired connection 1:802-3-ethernet:eth0\n",
                                  addr=("192.0.2.66/24", "198.51.100.7/24")))
    nv = svc.network_view()
    assert nv["active"]["address"] == "192.0.2.66/24"


def test_network_view_on_another_network_has_no_ap_ssid(tmp_path):
    svc = _svc(tmp_path)
    _fake_nmcli(svc, _std_replies(active="CL-UUID-2:HomeNet:802-11-wireless:wlan0\n"))
    nv = svc.network_view()
    assert nv["mode"] == "client" and nv["ap_ssid"] == ""


def test_the_network_view_lists_the_active_connections_once(tmp_path):
    # The Wi-Fi in use and the stored networks in use come from one answer: one moment instead of two.
    svc = _svc(tmp_path)
    active = ("AP-UUID-1:lhpc-ap:802-11-wireless:wlan0\n"
              "ETH-UUID-3:Wired connection 1:802-3-ethernet:eth0\n")
    calls = _fake_nmcli(svc, _std_replies(active=active))
    view = svc.network_view()
    assert sum("--active" in c for c in calls) == 1
    assert (view["mode"], view["active"]["name"], view["active"]["address"]) == \
        ("ap", "lhpc-ap", "10.42.0.1/24")


# --- CO-16: an AP whose clients the firewall drops --------------------------------------------------

AP_PROFILE_Q = "connection.interface-name,ipv4.method,ipv4.addresses connection show AP-UUID-1"


def _ap_fw_svc(tmp_path, monkeypatch, *, firewall="present", live=False, profile="wlan0\nshared\n\n",
               active="CL-UUID-2:HomeNet:802-11-wireless:wlan0\n"):
    """An AP-managed box with the managed firewall "present", "partial" or "absent"; `live` = the root helper's
    verified receipt is for an accepted candidate whose AP rules are (wlan0, 10.42.0.0/24) — the
    AP-specific check itself is tested on its own below. The AP profile reads back
    interface/method/addresses (`profile` None = that read fails)."""
    svc = _svc(tmp_path)
    detail = (0, profile, "") if profile is not None else (1, "", "Error: could not read")
    calls = _fake_nmcli(svc, {AP_PROFILE_Q: detail,
                              **_std_replies(active=active), "connection modify": (0, "", "")})
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: firewall)
    monkeypatch.setattr(svc, "firewall_status", lambda: {"config_ok": False, "live_ok": False})
    monkeypatch.setattr(svc, "_fw_ap_live",
                        lambda iface, cidr: live and (iface, cidr) == ("wlan0", "10.42.0.0/24"))
    monkeypatch.setattr(lcmod, "current_boot_id", lambda: "boot-1")
    return svc, calls


def test_an_ap_without_the_firewall_ap_rules_is_named_by_doctor_and_the_panel(tmp_path, monkeypatch):
    """CO-16: the AP came up, phone and PC got no address: secure-default dropped
    their DHCP/DNS because the firewall's AP option was off. Doctor and the Network view say so,
    with the commands that make the AP usable."""
    svc, _ = _ap_fw_svc(tmp_path, monkeypatch, active="AP-UUID-1:lhpc-ap:802-11-wireless:wlan0\n")
    line = ("AP profile lhpc-ap present but the firewall's AP rules are off (wlan0, 10.42.0.0/24): "
            "AP clients get no DHCP/DNS")
    assert f"  ! {line}" in svc.doctor().details
    gap = svc.network_view()["ap_firewall"]
    assert gap["line"] == line and gap["saved"] is False
    assert gap["commands"][0] == "lhpc firewall --ap on --ap-interface wlan0 --ap-cidr 10.42.0.0/24"
    assert f"lhpc firewall --script > /dev/null && sudo bash {svc._paths.under('config/files/firewall/firewall-apply.sh')}" in gap["commands"]
    assert svc.firewall_configure(ap_enabled=True, ap_interface="wlan0", ap_cidr="10.42.0.0/24").ok
    saved = svc.ap_firewall_gap()
    assert saved["saved"] is True and saved["commands"] == gap["commands"][1:] == svc._fw_apply_lines()


def _cli_status(svc, monkeypatch, capsys):
    from lhpc.adapters.cli import main as cli
    monkeypatch.setattr(cli, "ControllerService", lambda *a, **k: svc)
    assert cli.main(["firewall"]) == 0
    return [line.strip() for line in capsys.readouterr().out.split("Apply:\n")[1].splitlines()]


def _kept_outcome(svc, monkeypatch):
    from lhpc.core.service_base import ActionResult
    monkeypatch.setattr(svc, "webserver_apply", lambda: ActionResult(False, "gated", next_commands=svc._fw_apply_lines()))
    nginx_fixture.console_open(svc, "10.42.0.0/24")
    return [svc._network_extend_console("192.168.178.0/24")[1]]


def _start_plan(svc, monkeypatch, capsys):
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "partial")
    return svc.firewall_gate_stack_start("kiss", render=False)[2]


@pytest.mark.parametrize("shown", [
    lambda svc, mp, cap: [svc.firewall_settings_view()["apply_cmd"]],
    lambda svc, mp, cap: [firewall_auto.advice(svc, svc.firewall_status())[1]],
    _cli_status,
    lambda svc, mp, cap: svc.firewall_reapply_notice({"helper_stale": True})["commands"],
    lambda svc, mp, cap: svc.ap_firewall_gap()["commands"],
    lambda svc, mp, cap: svc.network_ap_now(apply=True).next_commands,
    lambda svc, mp, cap: svc.network_set_ap_cidr("10.43.0.0/24", svc.AP_CIDR_CONFIRM).next_commands,
    lambda svc, mp, cap: _kept_outcome(svc, mp),
    _start_plan,
], ids=["Firewall page", "Home", "lhpc firewall", "after an update", "AP rules not live", "Back to AP", "AP subnet",
        "a joined network's result", "a start's plan"])
def test_the_apply_command_is_shown_with_the_write_of_its_script_before_it(tmp_path, monkeypatch, capsys, shown):
    """The settings were saved some time ago: the script on disk is of older ones by now."""
    svc, _ = _ap_fw_svc(tmp_path, monkeypatch)
    assert svc.firewall_configure(ap_enabled=True, ap_interface="wlan0", ap_cidr="10.42.0.0/24").ok
    status = {"config_ok": False, "live_ok": False, "boot_ok": False, "installed": True, "line": "x", "foreign": []}
    monkeypatch.setattr(svc, "firewall_status", lambda: status)
    script = tmp_path / "config/files/firewall/firewall-apply.sh"
    script.write_text("# older settings\n")
    commands = shown(svc, monkeypatch, capsys)
    assert list(dict.fromkeys(c for c in commands if "firewall-apply.sh" in c)) == [f"lhpc firewall --script > /dev/null && sudo bash {script}"]


def test_back_to_ap_saves_the_ap_rules_and_refuses_until_they_are_live(tmp_path, monkeypatch):
    """CO-16: an AP nobody can join strands the operator -> the switch is refused while the rules
    are not live. The unprivileged half (the saved intent + rendered scripts) is done for the
    operator; the box stays on its current network and no helper is spawned."""
    svc, _ = _ap_fw_svc(tmp_path, monkeypatch)
    spawned = []
    monkeypatch.setattr(lcmod.Lifecycle, "_real_spawn",
                        lambda self, argv, log, cwd=None, env=None: spawned.append(argv) or 4242)
    dr = svc.network_ap_now(apply=False)
    assert any(d.startswith("  [warn] ") and "only if they are live" in d for d in dr.details)    # rule-10: a sentence's end; the result carries no typed field
    res = svc.network_ap_now(apply=True)
    assert not res.ok and res.summary.startswith("Cannot switch the access point on: ")    # rule-10: a sentence's opening; the result carries no typed field
    assert "saved, not applied (wlan0, 10.42.0.0/24)" in res.summary
    fw = svc.config().firewall
    assert (fw.ap_enabled, fw.ap_interface, fw.ap_cidr) == (True, "wlan0", "10.42.0.0/24")
    assert f"lhpc firewall --script > /dev/null && sudo bash {svc._paths.under('config/files/firewall/firewall-apply.sh')}" in res.next_commands
    assert spawned == [] and not svc._net_pending_path().exists()


@pytest.mark.parametrize("ap_enabled, interface, named", [(False, "wlan0", False), (True, "wlan9", True),
                                                          (True, "wlan0", False)])
def test_a_refused_switch_names_the_command_that_brings_the_ap_rules(tmp_path, monkeypatch, ap_enabled, interface,
                                                                     named):
    """Rules that are on for another interface stay: the refused switch saves nothing, and an apply alone would leave it
    refused. Rules that are saved need the apply only, also those that the switch saved now."""
    from lhpc.core import config as cfgmod
    svc, _ = _ap_fw_svc(tmp_path, monkeypatch)
    cfgmod.save_firewall_config(svc._paths, ap_enabled=ap_enabled, ap_interface=interface, ap_cidr="10.42.0.0/24")
    svc._invalidate_config()
    res = svc.network_ap_now(apply=True)
    command = "lhpc firewall --ap on --ap-interface wlan0 --ap-cidr 10.42.0.0/24"
    assert not res.ok and res.next_commands == [command] * named + svc._fw_apply_lines()
    assert [d.strip() for d in res.details[1:]] == res.next_commands
    fw = svc.config().firewall
    assert (fw.ap_enabled, fw.ap_interface) == (True, interface)


def test_live_ap_rules_for_the_profile_let_the_switch_go_on(tmp_path, monkeypatch):
    from lhpc.core import config as cfgmod
    svc, _ = _ap_fw_svc(tmp_path, monkeypatch, live=True,
                        profile="wlan0\nshared\n10.42.0.1/24\n")
    cfgmod.save_firewall_config(svc._paths, ap_enabled=True, ap_interface="wlan0",
                                ap_cidr="10.42.0.0/24")
    svc._invalidate_config()
    assert svc.ap_firewall_gap() is None
    spawned = []
    monkeypatch.setattr(lcmod.Lifecycle, "_real_spawn",
                        lambda self, argv, log, cwd=None, env=None: spawned.append(argv) or 4242)
    assert svc.network_ap_now(apply=True).ok and spawned


@pytest.mark.parametrize("profile, iface, cidr", [("wlan1\nshared\n\n", "wlan1", "10.42.0.0/24"),
                                                  ("wlan0\nshared\n192.168.4.1/24\n", "wlan0", "")])
def test_rules_for_another_interface_or_subnet_do_not_cover_the_profile(tmp_path, monkeypatch,
                                                                        profile, iface, cidr):
    """Saved and live AP rules for wlan0 / 10.42.0.0/24 leave a profile on another interface without DHCP/DNS: a gap,
    and the switch is refused. A profile on another subnet is moved to the set one, which the rules cover: no gap."""
    from lhpc.core import config as cfgmod
    svc, calls = _ap_fw_svc(tmp_path, monkeypatch, live=True, profile=profile)
    cfgmod.save_firewall_config(svc._paths, ap_enabled=True, ap_interface="wlan0",
                                ap_cidr="10.42.0.0/24")
    svc._invalidate_config()
    gap = svc.ap_firewall_gap()
    assert (gap and (gap["interface"], gap["cidr"], gap["live"])) == ((iface, cidr, False) if cidr else None)
    monkeypatch.setattr(lcmod.Lifecycle, "_real_spawn", lambda self, argv, log, cwd=None, env=None: 4242)
    assert svc.network_ap_now(apply=True).ok is (iface == "wlan0")
    if iface == "wlan0":                                     # the detached helper writes the profile
        rec = json.loads(svc._net_pending_path().read_text())
        svc.network_finalize(uuid=rec["uuid"], op_id=rec["op_id"], delay=0.0)
    assert any(argv[-2:] == ["ipv4.addresses", "10.42.0.1/24"] for argv in calls) is (iface == "wlan0")


@pytest.mark.parametrize("profile", [None, "\nshared\n\n"])
def test_an_unreadable_profile_or_one_without_an_interface_refuses_the_switch(tmp_path, monkeypatch,
                                                                              profile):
    """round 1 F1 (fail closed) + N1: the profile is listed but its settings cannot be read, or
    it names no interface. Nothing proves the AP rules, so nothing is guessed or saved and the
    switch is refused."""
    svc, _ = _ap_fw_svc(tmp_path, monkeypatch, profile=profile)
    spawned = []
    monkeypatch.setattr(lcmod.Lifecycle, "_real_spawn",
                        lambda self, argv, log, cwd=None, env=None: spawned.append(argv) or 4242)
    gap = svc.ap_firewall_gap()
    assert gap is not None and gap["live"] is False and gap["commands"] == []
    assert ("could not be read (nmcli rc 1)" in gap["line"]) == (profile is None)
    res = svc.network_ap_now(apply=True)
    assert not res.ok and ("profile could not be read" in res.summary) is (profile is None)
    assert svc.config().firewall.ap_enabled is False                # nothing saved on a guess
    assert res.next_commands == ([] if profile is None else svc._fw_apply_lines())      # and no command with a guessed interface
    assert spawned == [] and not svc._net_pending_path().exists()


def test_a_profile_deleted_since_the_listing_is_no_profile(tmp_path, monkeypatch):
    """The listing (cached) still named lhpc-ap, the detail read says "no such connection"
    (nmcli exit 10): the profile is gone, so there is no AP to flag."""
    svc, _ = _ap_fw_svc(tmp_path, monkeypatch)
    _fake_nmcli(svc, {AP_PROFILE_Q: (10, "", "Error: lhpc-ap - no such connection profile."),
                      **_std_replies()})
    assert svc.ap_firewall_gap() is None
    assert not any("AP profile" in d for d in svc.doctor().details)


@pytest.mark.parametrize("applied, named", [({"off": True}, False), ({}, True), (None, True)])
def test_an_ap_is_flagged_only_while_the_applied_firewall_blocks(tmp_path, monkeypatch, applied, named):
    """Switched off and applied, the firewall drops nothing, so the AP's clients get their address. Switched on
    again, or with nothing proven to be applied, the missing AP rules are named."""
    svc, _ = _ap_fw_svc(tmp_path, monkeypatch)
    monkeypatch.setattr(svc, "_fw_applied_candidate", lambda: applied)
    assert (svc.ap_firewall_gap() is not None) is named
    assert any("AP profile" in d for d in svc.doctor().details) is named


def test_live_ap_rules_not_yet_saved_let_the_switch_go_on_and_get_saved(tmp_path, monkeypatch):
    """round 1 F2: the AP rules are live (the accepted candidate) while the saved intent and the
    whole-firewall status disagree; the AP is usable, so the switch goes on, and the rules are
    saved so the next apply keeps them."""
    svc, _ = _ap_fw_svc(tmp_path, monkeypatch, live=True)
    assert svc.ap_firewall_gap()["live"] is True                   # live, not saved: still named
    spawned = []
    monkeypatch.setattr(lcmod.Lifecycle, "_real_spawn",
                        lambda self, argv, log, cwd=None, env=None: spawned.append(argv) or 4242)
    assert svc.network_ap_now(apply=True).ok and spawned
    fw = svc.config().firewall
    assert (fw.ap_enabled, fw.ap_interface, fw.ap_cidr) == (True, "wlan0", "10.42.0.0/24")
    assert svc.ap_firewall_gap() is None


@pytest.mark.parametrize("firewall, goes_on", [("partial", False), ("absent", True)])
def test_the_switch_to_the_ap_waits_while_a_firewall_change_is_unfinished(tmp_path, monkeypatch, firewall, goes_on):
    """Each change leaves a journal on the disk for a moment, a broken one until it is repaired: nothing then proves
    that the AP's clients get an address. Without a firewall there is nothing to wait for."""
    svc, calls = _ap_fw_svc(tmp_path, monkeypatch, firewall=firewall)
    spawned, before = [], svc.config().firewall
    monkeypatch.setattr(lcmod.Lifecycle, "_real_spawn",
                        lambda self, argv, log, cwd=None, env=None: spawned.append(argv) or 4242)
    r = svc.network_ap_now(apply=True)
    assert r.ok is goes_on and bool(spawned) is goes_on and svc._net_pending_path().exists() is goes_on, r.summary
    assert not any("ipv4.addresses" in argv for argv in calls) and svc.config().firewall == before
    if not goes_on:
        assert r.data == {"reason": "firewall-partial"} and r.next_commands == svc._fw_apply_lines()


@pytest.mark.parametrize("profile", ["wlan0\nshared\n\n", "wlan0\nmanual\n10.42.0.1/24\n"], ids=["shared", "manual"])
@pytest.mark.parametrize("behind", [False, True], ids=["at the gate", "behind the gate"])
@pytest.mark.parametrize("firewall, live, reason", [
    ("absent", False, None), ("present", True, None), ("present", False, "ap-rules-not-live"),
    ("partial", True, "firewall-partial")], ids=["no firewall", "rules live", "rules not live", "unfinished change"])
def test_both_checks_before_the_switch_to_the_ap_decide_alike(tmp_path, monkeypatch, firewall, live, reason, behind,
                                                              profile):
    """The firewall can change between the gate and the last look before the switch: what the gate refuses is refused
    there too, whatever the AP profile's method."""
    svc, calls = _ap_fw_svc(tmp_path, monkeypatch, live=True, profile=profile)
    assert svc.firewall_configure(ap_enabled=True, ap_interface="wlan0", ap_cidr="10.42.0.0/24").ok
    spawned, gate = [], ap_network.ap_start_gate
    monkeypatch.setattr(lcmod.Lifecycle, "_real_spawn",
                        lambda self, argv, log, cwd=None, env=None: spawned.append(argv) or 4242)

    def change():
        monkeypatch.setattr(svc, "_fw_integration_state", lambda: firewall)
        monkeypatch.setattr(svc, "_fw_ap_live", lambda iface, cidr: live)

    def passed(svc):
        assert gate(svc) is None
        change()
    if behind:
        monkeypatch.setattr(ap_network, "ap_start_gate", passed)
    else:
        change()
    r = svc.network_ap_now(apply=True)
    assert r.ok is (reason is None) and r.data.get("reason") == reason, r.summary
    assert bool(spawned) is r.ok and svc._net_pending_path().exists() is r.ok
    assert not any("ipv4.addresses" in argv for argv in calls)           # the helper's part, never the page's
    assert r.ok or r.next_commands == svc._fw_apply_lines()


@pytest.mark.parametrize("profile", ["wlan0\nshared\n\n", "wlan0\nmanual\n10.42.0.1/24\n",
                                     "wlan0\nshared\n192.168.4.1/24\n"], ids=["shared", "manual", "on the old subnet"])
@pytest.mark.parametrize("firewall, live, saved, off, says", [
    ("absent", False, None, False, ""), ("present", True, (True, "10.42.0.0/24"), False, ""),
    ("present", False, (True, "10.42.0.0/24"), False, "refusal"),
    ("partial", True, (True, "10.42.0.0/24"), False, "refusal"),
    ("present", True, (True, "10.43.0.0/24"), False, "refusal"), ("present", True, None, False, ""),
    ("present", False, None, False, "depends"), ("present", False, None, True, "depends"),
    ("present", False, (False, "10.42.0.0/24"), True, "depends"),
    ("present", False, (True, "10.42.0.0/24"), True, "refusal")],
    ids=["no firewall", "rules live", "rules not live", "unfinished change", "another subnet saved",
         "live rules the gate saves", "rules never saved", "off, rules never saved", "off, AP rules saved as off",
         "off, saved rules not live"])
def test_the_question_before_the_switch_says_what_the_gate_will_decide(tmp_path, monkeypatch, firewall, live, saved,
                                                                       off, says, profile):
    """Silent where the switch goes on, else the gate's own refusal, whatever the AP profile's method and old subnet.
    Where the gate saves the AP rules first, their apply decides, and the question says so."""
    svc, _ = _ap_fw_svc(tmp_path, monkeypatch, firewall=firewall, live=live, profile=profile)
    monkeypatch.setattr(svc, "_fw_applied_candidate", lambda: {"off": off})
    monkeypatch.setattr(lcmod.Lifecycle, "_real_spawn", lambda self, argv, log, cwd=None, env=None: 4242)
    if saved:
        assert svc.firewall_configure(ap_enabled=saved[0], ap_interface="wlan0", ap_cidr=saved[1]).ok
    leaves, *warned = [line.strip() for line in svc.network_ap_now().details if "[warn]" in line]
    assert "leaves the Wi-Fi" in leaves
    if says == "depends":
        assert len(warned) == 1 and "only if they are live" in warned[0]
        monkeypatch.setattr(svc, "_fw_ap_live", lambda iface, cidr: (                        # live once the gate saved
            svc.config().firewall.ap_enabled, svc.config().firewall.ap_cidr) == (True, cidr))
        assert svc.network_ap_now(apply=True).ok
        return
    r = svc.network_ap_now(apply=True)
    assert r.ok is (says == "") and warned == ([] if r.ok else [f"[warn] {r.summary}"])


@pytest.mark.parametrize("firewall", ["absent", "present"])
def test_an_unreadable_configuration_is_named_before_the_switch_to_the_ap(tmp_path, monkeypatch, firewall):
    """The AP subnet is unknown then: the question gives the gate's refusal, not the firewall's and not nothing."""
    svc, _ = _ap_fw_svc(tmp_path, monkeypatch, firewall=firewall)
    local = svc._paths.under("config", "local.toml")
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_text("[network\n")
    svc._invalidate_config()
    asked = [line.strip() for line in svc.network_ap_now().details if "[warn]" in line]
    r = svc.network_ap_now(apply=True)
    assert not r.ok and r.data == {"reason": "config-unreadable"}
    assert "leaves the Wi-Fi" in asked[0] and asked[1:] == [f"[warn] {r.summary}"]


@pytest.mark.parametrize("still", [True, False], ids=["still saved", "taken out meanwhile"])
def test_an_apply_that_fails_after_the_firewalls_step_says_what_stays_saved(web, tmp_path, monkeypatch, still):
    from lhpc.core.services import ActionResult
    svc = _svc(tmp_path)
    _fake_nmcli(svc, _std_replies())
    config.save_webserver_config(svc._paths, bind="0.0.0.0", remote_exposed=True, allowed_cidrs=["192.168.178.0/24" if still else "10.9.0.0/24"])
    svc._invalidate_config()
    svc._net_outcome_path().write_text(json.dumps(
        {"ok": True, "uuid": "U", "ssid": "HomeNet", "address": "192.168.178.5/24", "cidr": "192.168.178.0/24",
         "console": "pending", "firewall_cmd": "sudo bash /x/firewall-apply.sh"}))
    monkeypatch.setattr(ControllerService, "firewall_status", lambda self: {"config_ok": True, "live_ok": True})
    monkeypatch.setattr(ControllerService, "webserver_apply", lambda self, automatic=False, wait=True: ActionResult(False, "port 8443 is in use"))
    svc._network_watch_tick()
    said = htmlq.parse(web(service_factory=lambda: svc).get("/stacks").get_data(as_text=True)).by_id("controller-network").text
    assert "Not all counts as open" in said and ("port 8443 is in use" in said, "do not let 192.168.178.0/24 in any more" in said) == (still, not still)
    assert ("192.168.178.0/24 is saved in the Allowed CIDRs and is let in at the next Apply" in said) is still


@pytest.mark.parametrize("applied", [None, {"off": True}])
def test_an_unfinished_firewall_change_is_named_where_the_ap_rules_are(tmp_path, monkeypatch, applied):
    """Doctor, the Network panel and the question before the switch. What was applied before proves nothing."""
    svc, _ = _ap_fw_svc(tmp_path, monkeypatch, firewall="partial", live=True)
    monkeypatch.setattr(svc, "_fw_applied_candidate", lambda: applied)
    gap = svc.network_view()["ap_firewall"]
    assert (gap["saved"], gap["live"], gap["commands"]) == (False, False, svc._fw_apply_lines())
    for shown in (gap["line"], " ".join(svc.doctor().details)):
        assert "AP profile lhpc-ap" in shown and "not finished" in shown
    assert "not finished" in " ".join(svc.network_ap_now().details)


def _accepted(svc, ap):
    from lhpc.core import firewall as fw
    from lhpc.core.config import FirewallConfig
    cand = svc.firewall_candidate(fwcfg=FirewallConfig(ap_enabled=bool(ap), ap_interface=ap[0] if ap else "",
                                                       ap_cidr=ap[1] if ap else ""))
    return cand, fw.intent_hash(cand)


@pytest.mark.parametrize("case, live", [("match", True), ("other-cidr", False), ("ap-off", False),
                                        ("stale", False), ("not-verified", False),
                                        ("hash-mismatch", False), ("unreadable", False)])
def test_the_ap_rules_are_live_only_by_the_accepted_candidate_and_a_fresh_verified_receipt(
        tmp_path, monkeypatch, case, live):
    """round 1 F2: what makes the AP rules live is the candidate the root helper accepted (its
    AP pair) under a fresh, verified receipt for exactly that candidate — not the whole
    firewall's saved-vs-applied state."""
    from lhpc.core import firewall as fw
    svc = _svc(tmp_path)
    ap = {"other-cidr": ("wlan0", "192.168.4.0/24"), "ap-off": None}.get(case, ("wlan0", "10.42.0.0/24"))
    cand, h = _accepted(svc, ap)
    receipt = {"verdict": "not-verified" if case == "not-verified" else "verified",
               "intent_hash": "0" * 64 if case == "hash-mismatch" else h}
    monkeypatch.setattr(svc, "_fw_read_receipt", lambda: receipt)
    monkeypatch.setattr(svc, "_fw_receipt_fresh", lambda r: case != "stale")
    files = {} if case == "unreadable" else {fw.SNAPSHOT_DEST: {"candidate": cand}}
    monkeypatch.setattr("lhpc.core.service_firewall._read_root_json", lambda path, max_bytes: files.get(path))
    assert svc._fw_ap_live("wlan0", "10.42.0.0/24") is live


@pytest.mark.parametrize("firewall, profile", [("absent", "wlan0\nshared\n\n"),
                                               ("present", "wlan0\nmanual\n10.0.0.1/24\n"),
                                               ("partial", "wlan0\nmanual\n10.0.0.1/24\n")])
def test_no_managed_firewall_or_no_shared_ap_means_no_flag(tmp_path, monkeypatch, firewall, profile):
    svc, _ = _ap_fw_svc(tmp_path, monkeypatch, firewall=firewall, profile=profile)
    assert svc.ap_firewall_gap() is None
    assert not any("AP profile lhpc-ap" in d for d in svc.doctor().details)


def test_the_saved_ap_rules_render_dhcp_and_dns_for_the_profile(tmp_path, monkeypatch):
    """The intent Back to AP saves is exactly what the root helper turns into the DHCP server
    (udp 67 on the interface, no source condition) and DNS (udp + tcp 53 from the subnet) rules."""
    from lhpc.core import firewall_helper as fh
    svc, _ = _ap_fw_svc(tmp_path, monkeypatch)
    svc.network_ap_now(apply=True)
    cand = svc.firewall_candidate()
    assert cand["ap"] == {"enabled": True, "interface": "wlan0", "cidr": "10.42.0.0/24"}
    rules = fh.resolve_model(cand, ownership_id="t")["rules"]
    dhcp = [r for r in rules if r.get("match") == "ap-dhcp-server"]
    dns = [r for r in rules if r.get("match") == "ap-dns"]
    assert dhcp and all(r["iif"] == "wlan0" and "saddr" not in r for r in dhcp)
    assert {(r["proto"], r["iif"], r["saddr"]) for r in dns} == {("udp", "wlan0", "10.42.0.0/24"),
                                                                ("tcp", "wlan0", "10.42.0.0/24")}


def test_the_network_panel_shows_the_unusable_ap_banner(web, tmp_path):
    from unittest.mock import patch
    _, c = _web(web, tmp_path)
    gap = {"interface": "wlan0", "cidr": "10.42.0.0/24", "saved": False,
           "line": "AP profile lhpc-ap present but the firewall's AP rules are off (wlan0, "
                   "10.42.0.0/24): AP clients get no DHCP/DNS",
           "commands": ["lhpc firewall --ap on --ap-interface wlan0 --ap-cidr 10.42.0.0/24",
                        "sudo bash /x/firewall-apply.sh"]}
    with patch.object(ControllerService, "network_view",
                      lambda self: {**VIEW, "ap_firewall": gap}), \
         patch.object(ControllerService, "_ap_profile", lambda self: "lhpc-ap"):
        body = c.get("/stacks").get_data(as_text=True)
        assert 'id="network-ap-firewall"' in body and "AP not usable:" in body
        assert "lhpc firewall --ap on --ap-interface wlan0 --ap-cidr 10.42.0.0/24" in body
        with patch.object(ControllerService, "network_view", lambda self: dict(VIEW)):
            assert 'id="network-ap-firewall"' not in c.get("/stacks").get_data(as_text=True)
