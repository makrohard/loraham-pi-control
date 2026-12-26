"""A radio is switched or removed in the console, and its web pages go or come back without an Apply, unless other web
server settings are saved and not applied. Asserted on what the fake nginx loaded (nginx_fixture)."""
from __future__ import annotations

import dataclasses
import html
import json
import re

import pytest

import nginx_fixture
import radios_fixture
import settings_fixture
from lhpc.core import config, proxy_rerender, radio_start, radios, webserver
from lhpc.core.probes.backends import CommandResult
from lhpc.core.services import ControllerService
from nginx_fixture import PUBLIC

WAITS = "Press Apply on the Webserver page: other web server settings are saved"
R1, R3 = "meshtastic@r1", "meshtastic@r3"


class Console(nginx_fixture.Box):
    def __init__(self, root, web, csrf):
        radios_fixture.write(root, radios_fixture.BOX_H)
        super().__init__(root)
        self.client = web(service_factory=self.svc)
        self.token = csrf(self.client)

    def post(self, path, **form):
        """The answer's message."""
        r = self.client.post(path, data={"_csrf": self.token, **form})
        assert r.status_code == 302, r.status_code
        with self.client.session_transaction() as cookie:
            [(_level, message)] = cookie.pop("_flashes")
        return message

    def switch(self, rid, on):
        return self.post("/hardware/enabled", rid=rid, **({"enabled": "on"} if on else {}))

    def remove(self, rid, phrase=""):
        page = self.client.get(f"/hardware/remove/{rid}").get_data(as_text=True)
        revision = html.unescape(re.search(r'name="revision" value="([^"]+)"', page)[1])
        return self.post("/hardware/remove", rid=rid, confirm_phrase=phrase or f"remove-{rid}", revision=revision)

    def node_on(self, rid):
        """Reticulum's node runs on `rid`: its page is that radio's."""
        radios_fixture.launch_record(self.root, "reticulum", "rns", rid, "868", 200)
        rec = self.root / "state" / "owned" / f"rns__868__200__{rid}.json"
        rec.write_text(json.dumps({**json.loads(rec.read_text()), "node_owner": True}))

    def radio_off(self, rid):
        """The hardware list says off, nginx still has the pages: what a Disable of LHPC 0.17.0 leaves."""
        rows = radios.load(self.paths).radios
        assert not radios.save(self.paths, [dataclasses.replace(r, enabled=r.enabled and r.id != rid) for r in rows])

    def new_radio(self):
        rows = radios.load(self.paths).radios
        new = radios.next_id(rows, self.paths)
        assert not radios.save(self.paths, [*rows, radios.Radio(new, "new", "meshstick-1262", "868", usb_serial="NEWSTICK1")])
        return new

    def record_of_0170(self):
        """The applied record as LHPC 0.17.0 wrote it: the served pages only."""
        ev = {k: v for k, v in webserver.read_evidence(self.paths).items() if k != "schema"}
        ev["applied_snapshot"].pop("saved", None)
        webserver.write_evidence(self.paths, ev)


@pytest.fixture
def box(tmp_path, web, csrf):
    return Console(tmp_path, web, csrf)


@pytest.fixture
def two(box):
    """r1's and r3's page saved and applied."""
    box.save(R1, 8445)
    box.save(R3, 8446)
    box.apply()
    assert box.served() == {8445: False, 8446: False}
    box.nginx.calls.clear()
    return box


# ---- a switch and a removal are applied ----------------------------------------------------------------------------

def test_a_disabled_radios_page_goes_and_comes_back_with_the_radio(two):
    assert two.switch("r3", False) == "r3 disabled"
    assert two.served() == {8445: False}
    assert two.nginx.nginx_calls().count("nginx -s reload") == 1
    assert two.switch("r3", True) == "r3 enabled"
    assert two.served() == {8445: False, 8446: False}


def test_a_radio_that_is_enabled_again_names_its_page_without_a_login(two):
    """The page opens to its networks at once; the other radio's page, also without a login, was open all the time."""
    for page in (R1, R3):
        config.save_stackweb_config(two.paths, page, access_mode="no-auth")
    two.apply()
    assert two.switch("r3", False) == "r3 disabled"
    said = two.switch("r3", True)
    assert two.served() == {8445: False, 8446: False}
    assert "r3 enabled" in said and "without a login to 192.168.1.0/24" in said and "@r3" in said and "@r1" not in said


@pytest.mark.parametrize("change", ["switch", "remove"])
def test_a_radio_change_right_after_three_nginx_restarts_leaves_nginx_to_the_apply(two, monkeypatch, fake_clock, change):
    """The web request would have to sit out the pause of up to a minute, longer than nginx waits for an answer."""
    from lhpc.core import webserver_restart
    monkeypatch.setattr(webserver_restart, "time", fake_clock, raising=False)
    (two.paths.runtime_root / "state" / "nginx-restart.times").write_text("[990, 995, 1000]")
    message = two.switch("r3", False) if change == "switch" else two.remove("r3")
    assert "r3" not in {row.id for row in radios.load(two.paths).radios if row.enabled}      # the change itself is done
    assert proxy_rerender.PRESS_APPLY_LATER in message and message.lower().count("press apply") == 1
    assert two.served() == {8445: False, 8446: False}
    if change == "switch":
        fake_clock.advance(61)                                            # the pause is over
        assert two.switch("r3", True) == "r3 enabled" and two.switch("r3", False) == "r3 disabled"
        assert two.served() == {8445: False}


def test_a_removed_radios_page_goes_and_the_answer_asks_for_nothing(two):
    message = two.remove("r3")
    assert two.served() == {8445: False}
    assert "r3 and all its data removed" in message and "nginx" not in message and "Apply" not in message


def test_the_command_line_removes_a_radio_and_leaves_nginx_to_the_apply(two):
    res = radio_start.remove_radio(two.svc(), "r3", "remove-r3")
    assert res.ok and "nginx may still have a web page of r3" in res.summary
    assert res.next_commands == ["lhpc webserver apply"]
    assert two.nginx.nginx_calls() == [] and two.served() == {8445: False, 8446: False}


def test_a_removal_takes_the_radios_own_page_and_keeps_reticulums(box):
    # both pages are saved on r2, Reticulum's node runs on r4
    box.node_on("r4")
    box.save("reticulum@r2", 8460)
    box.save("meshtastic@r2", 8446)
    box.apply()
    assert box.served() == {8446: False, 8460: False}
    assert "Apply" not in box.remove("r2")
    assert box.served() == {8460: False}


def test_the_removal_of_one_of_two_saved_entries_opens_reticulums_page_to_nobody_new(box):
    box.node_on("r4")
    box.save("reticulum@r2", 8460)
    box.save("reticulum@r4", 8461, PUBLIC)
    box.apply()
    assert box.served() == {8460: False}
    box.remove("r2")
    assert box.served() == {8460: False}
    box.apply()
    assert box.served() == {8460: False}


def test_a_removal_with_every_radio_off_opens_reticulums_other_entry_to_nobody(box):
    box.node_on("r2")
    box.save("reticulum@r2", 8460)
    box.save("reticulum@r4", 8461, PUBLIC)
    box.apply()
    for rid in ("r1", "r2", "r4"):                                        # every radio Reticulum can use
        box.radio_off(rid)
    assert "all its data removed" in box.remove("r2")
    assert box.switch("r4", True) == "r4 enabled"
    assert box.served() == {8460: False}


def test_the_last_radios_removal_opens_the_entry_of_an_unlisted_radio_to_nobody(box):
    box.node_on("r2")
    box.save("reticulum@r2", 8460)
    box.save("reticulum@r4", 8461, PUBLIC)
    box.apply()
    assert not radios.save(box.paths, [r for r in radios.load(box.paths).radios if r.id == "r2"])     # r4: by hand
    assert "all its data removed" in box.remove("r2")
    new = box.new_radio()
    box.node_on(new)
    box.switch(new, False)
    assert box.switch(new, True) == f"{new} enabled"
    assert box.served() == {8460: False}


def test_a_verify_does_not_bring_back_a_page_whose_radio_was_replaced_during_its_checks(box, monkeypatch):
    box.save(R3, 8446)
    box.save(R1, 8445, PUBLIC)
    box.switch("r1", False)
    box.apply()                                                           # r1's page is in the record
    real, new = webserver.listener_scope, []

    def replaced(*a, **kw):
        monkeypatch.setattr(webserver, "listener_scope", real)
        assert radio_start.remove_radio(box.svc(), "r1", "remove-r1").ok
        new.append(box.new_radio())
        box.save(R1, 8445, PUBLIC)                                        # the same settings, no Apply
        return real(*a, **kw)
    monkeypatch.setattr(webserver, "listener_scope", replaced)
    box.svc().webserver_verify()
    assert new == ["r1"]
    assert WAITS in box.switch("r3", False)
    assert box.served() == {8446: False}


# ---- a setting that is only saved waits for the operator's Apply ---------------------------------------------------

def test_a_saved_edit_of_another_page_is_not_pushed_live(two):
    two.save(R1, 8445, PUBLIC)
    message = two.switch("r3", False)
    assert message.startswith("r3 disabled. ") and WAITS in message       # rule-10: the switch's own words come first
    assert two.served() == {8445: False, 8446: False} and "nginx -s reload" not in two.nginx.nginx_calls()
    assert not next(r for r in radios.load(two.paths).radios if r.id == "r3").enabled


def test_a_page_switched_off_and_not_applied_is_not_closed_by_another_radio(two):
    two.save(R1, 0)
    assert WAITS in two.switch("r3", False)
    assert two.served() == {8445: False, 8446: False}


def test_a_changed_console_setting_is_not_pushed_live(two):
    assert two.svc().webserver_configure(server_cert_days=100).ok        # not in nginx's config: it holds nothing back
    assert two.switch("r3", False) == "r3 disabled" and two.switch("r3", True) == "r3 enabled"
    assert two.svc().webserver_configure(port=8450).ok
    assert WAITS in two.switch("r3", False)
    assert two.served() == {8445: False, 8446: False}


@pytest.mark.parametrize("gone", ["disabled", "deleted by hand"])
def test_a_page_that_left_the_settings_waits_for_its_apply_through_a_verify(box, gone):
    box.node_on("r4")
    box.save("reticulum@r2", 8460)
    box.save("reticulum@r4", 8461, PUBLIC)
    box.apply()
    if gone == "disabled":                                                # both entries go, the page has one
        assert box.svc().stack_web_configure("reticulum@r4", port=0).ok
    else:
        local = box.root / "config" / "local.toml"
        local.write_text("".join(line for line in local.read_text().splitlines(True) if "reticulum" not in line))
    assert not [c for c in box.svc().config().stackweb.values() if c.enabled]
    box.svc().webserver_verify()
    assert WAITS in box.switch("r4", False)
    assert box.served() == {8460: False}
    box.apply()                                                           # the operator's
    assert box.served() == {}


def test_an_edit_of_the_switched_radios_own_page_waits_through_off_and_on(two):
    two.save(R3, 8446, PUBLIC)
    assert WAITS in two.switch("r3", False)
    assert WAITS in two.switch("r3", True)
    assert two.served() == {8445: False, 8446: False}
    two.apply()
    assert two.served() == {8445: False, 8446: True}


def test_a_page_never_applied_is_not_opened_by_its_radios_switch(box):
    box.save(R3, 8446)
    box.apply()
    box.save(R1, 8445, PUBLIC)
    assert box.switch("r1", False) == "r1 disabled"                       # nginx has no page of r1: nothing to say
    assert WAITS in box.switch("r1", True)
    assert box.served() == {8446: False}
    box.apply()
    assert box.switch("r1", False) == "r1 disabled" and box.served() == {8446: False}
    assert box.switch("r1", True) == "r1 enabled" and box.served() == {8445: True, 8446: False}


def test_an_apply_confirms_the_page_of_a_radio_that_is_off(box):
    box.save(R3, 8446)
    box.switch("r3", False)
    box.apply()
    assert box.served() == {}
    assert box.switch("r3", True) == "r3 enabled"
    assert box.served() == {8446: False}


def test_the_confirmed_page_of_one_radio_confirms_no_other_radios_page(box):
    box.save(R1, 8445, PUBLIC)
    box.switch("r1", False)
    box.switch("r3", False)
    box.apply()                                                           # confirms r1's page while r1 is off
    assert radio_start.remove_radio(box.svc(), "r1", "remove-r1").ok      # the command line's: no Apply
    box.save(R3, 8445, PUBLIC)                                            # r1's settings, on another radio
    assert WAITS in box.switch("r3", True)
    assert box.served() == {}


def test_the_applied_settings_of_one_page_saved_for_another_wait(box):
    box.save(R1, 8445)
    box.apply()
    box.save(R1, 0)
    box.save(R3, 8445)
    assert WAITS in box.switch("r2", False)
    assert "meshtastic@r1" in box.nginx.loaded and "meshtastic@r3" not in box.nginx.loaded


def test_an_edit_of_reticulums_page_waits_through_its_radios_removal(box):
    box.node_on("r4")
    box.save("reticulum@r2", 8460)
    box.apply()
    box.save("reticulum@r2", 8461, PUBLIC)
    message = box.remove("r2")
    assert WAITS in message and message.count("Press Apply") == 1
    assert "nginx may still have a web page of r2" in message
    assert box.served() == {8460: False}


@pytest.mark.parametrize("apply", ["ran", "waits for the firewall", "waits for it since LHPC 0.17.0"])
def test_a_new_radio_with_a_removed_radios_id_does_not_inherit_its_apply(box, monkeypatch, apply):
    box.save(R3, 8446)
    box.apply()
    box.save(R1, 8445, PUBLIC)
    with monkeypatch.context() as gate:
        if apply != "ran":
            gate.setattr(ControllerService, "firewall_gate_activation", lambda self, ports: (False, "not covered", []))
        assert box.svc().webserver_apply().ok == (apply == "ran")
    if "0.17.0" in apply:                                                 # its marker names the pages to serve only
        marker = box.root / "state" / "webserver-apply-pending.json"
        policy = json.loads(marker.read_text())["policy"]
        del policy["saved"]
        marker.write_text(json.dumps({"policy": policy}))
    box.switch("r1", False)
    assert "all its data removed" in box.remove("r1")
    assert box.new_radio() == "r1"
    box.save(R1, 8445, PUBLIC)                                            # the defaults again, no Apply
    assert WAITS in box.switch("r3", False)
    assert box.served() == {8446: False}


# ---- a save meanwhile ----------------------------------------------------------------------------------------------

def test_a_page_saved_between_the_switch_and_its_apply_waits(two, monkeypatch):
    real = ControllerService.webserver_apply

    def saved_before(self, **kw):
        two.save(R1, 8445, PUBLIC)
        self._invalidate_config()
        return real(self, **kw)
    monkeypatch.setattr(ControllerService, "webserver_apply", saved_before)
    assert WAITS in two.switch("r3", False)
    assert two.served() == {8445: False, 8446: False}


@pytest.mark.parametrize("command", ["switch", "webserver_apply", "webserver_start_service"])
def test_a_page_saved_while_the_settings_are_read_is_not_served_past_the_firewall_check(two, monkeypatch, command):
    # the settings are read, then the pages: here a page is saved between the two
    pages, gate, asked = ControllerService._stack_web_proxies, ControllerService.firewall_gate_activation, []

    def saved_before(self, *a):
        if "meshtastic@r2" not in two.svc().config().stackweb:
            two.save("meshtastic@r2", 8447, PUBLIC)
            self._invalidate_config()
        return pages(self, *a)

    def checked(self, ports, *a, **kw):
        asked.append(set(ports))
        return gate(self, ports, *a, **kw)
    with monkeypatch.context() as patch:
        patch.setattr(ControllerService, "firewall_gate_activation", checked)
        if command == "switch":
            follow = ControllerService.webserver_apply

            def armed(self, **kw):
                patch.setattr(ControllerService, "_stack_web_proxies", saved_before)
                return follow(self, **kw)
            patch.setattr(ControllerService, "webserver_apply", armed)
            two.switch("r3", False)
        else:
            patch.setattr(ControllerService, "_stack_web_proxies", saved_before)
            assert getattr(two.svc(), command)().ok
    assert "meshtastic@r2" in two.svc().config().stackweb                 # anchor: it was saved
    assert two.served() == ({8445: False} if command == "switch" else {8445: False, 8446: False})
    assert asked and all(set(two.served()) <= ports for ports in asked)
    assert WAITS in two.switch("r3", command == "switch")


def test_an_apply_serves_reticulums_page_from_the_settings_it_read(box, monkeypatch):
    pages = ControllerService._stack_web_proxies
    box.node_on("r2")
    box.save("reticulum@r2", 8460)

    def saved_before(self, *a):
        box.save("reticulum@r1", 8461, PUBLIC)                            # the lowest radio's entry: in use from now on
        self._invalidate_config()
        return pages(self, *a)
    monkeypatch.setattr(ControllerService, "_stack_web_proxies", saved_before)
    box.apply()
    assert box.served() == {8460: False}


def test_the_pages_for_nginx_come_from_the_settings_the_caller_read(box):
    box.node_on("r2")
    box.save("reticulum@r2", 8460)
    svc = box.svc()
    config = svc.config()
    box.save("reticulum@r1", 8461, PUBLIC)                                # the lowest radio's entry: in use from now on
    svc._invalidate_config()
    assert [p.swc.port for p in svc._stack_web_proxies(config)] == [8460]
    assert [p.swc.port for p in svc._stack_web_proxies()] == [8461]       # anchor: it was saved


@pytest.mark.parametrize("allowed", [True, False])
def test_a_page_saved_during_the_firewall_check_is_neither_served_nor_confirmed(two, monkeypatch, allowed):
    def gate(self, ports):
        two.save(R1, 8445, PUBLIC)
        self._invalidate_config()
        return allowed, "" if allowed else "the firewall does not cover it", []
    with monkeypatch.context() as patch:
        patch.setattr(ControllerService, "firewall_gate_activation", gate)
        message = two.switch("r3", False)
    assert ("follow once the firewall" in message) == (not allowed)
    assert two.served() == ({8445: False} if allowed else {8445: False, 8446: False})
    policy = two.record() if allowed else two.svc()._ws_apply_pending_policy()
    assert [p["port"] for p in policy["saved"]] == [8445, 8446]           # anchor: both pages are in it
    assert not any(p["public"] for p in policy["saved"] + policy["proxies"])
    assert WAITS in two.switch("r3", True)


@pytest.mark.parametrize("command", ["webserver_reset_defaults", "webserver_start_service", "webserver_apply"])
def test_a_page_saved_while_nginx_loads_is_not_confirmed(two, command):
    two.nginx.on_reload = lambda: two.save(R1, 8447, PUBLIC)
    res = getattr(two.svc(), command)()
    assert res.ok, res.summary
    assert two.nginx.on_reload is None                                    # anchor: the page was saved
    assert 8447 not in [p["port"] for p in two.record()["saved"]]
    assert WAITS in two.switch("r2", False)
    assert 8447 not in two.served()


# ---- an Apply that nginx or the firewall refuses -------------------------------------------------------------------

def test_a_config_that_nginx_refuses_leaves_the_pages_and_the_answer_says_why(two):
    two.nginx.nginx_t = CommandResult(1, "", "nginx: [emerg] unknown directive")
    message = two.switch("r3", False)
    assert message.startswith("r3 disabled. ") and "unknown directive" in message     # rule-10: as above
    assert two.served() == {8445: False, 8446: False}


def test_an_error_in_the_apply_is_a_note_and_no_error_page(two, monkeypatch):
    def broken(self, **kw):
        raise OSError("no space left")
    monkeypatch.setattr(ControllerService, "webserver_apply", broken)
    message = two.switch("r3", False)
    assert message.startswith("r3 disabled. ") and "no space left" in message         # rule-10: as above


def test_the_pages_stay_and_the_answer_names_the_file_while_the_settings_do_not_read(two):
    repair = settings_fixture.spoil(two.root)
    said = two.switch("r3", False)
    assert settings_fixture.LINE in said and "(at line " in said and two.served() == {8445: False, 8446: False}
    repair()
    two.switch("r3", True)
    two.switch("r3", False)
    assert two.served() == {8445: False}


def test_an_apply_the_firewall_defers_confirms_what_it_would_have_served(two, monkeypatch):
    two.save(R1, 8447)
    with monkeypatch.context() as patch:
        patch.setattr(ControllerService, "firewall_gate_activation", lambda self, ports: (False, "not covered", []))
        assert not two.svc().webserver_apply().ok                         # the operator's Apply waits for the firewall
        assert "follow once the firewall" in two.remove("r4")             # no page of its own: the Apply keeps waiting
        assert "follow once the firewall" in two.switch("r3", False)
    assert two.switch("r3", True) == "r3 enabled"
    assert two.served() == {8446: False, 8447: False}


def test_a_warning_of_the_firewall_check_is_in_the_answer_of_a_switch_that_was_applied(two, monkeypatch):
    monkeypatch.setattr(ControllerService, "firewall_gate_activation",
                        lambda self, ports: (True, "the scripts are stale", ["lhpc firewall --script"]))
    message = two.switch("r3", False)
    assert "the scripts are stale" in message and re.search(r"Run: (.+)$", message)[1] == "lhpc firewall --script"
    assert two.served() == {8445: False}


# ---- nothing to do -------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("case", ["nginx stopped", "no page of the radio", "refused switch", "refused removal"])
def test_a_change_that_nginx_does_not_see_runs_no_nginx_command(two, case):
    if case.startswith("refused"):
        two.radio_off("r1")                                               # an Apply would find something to do
    if case == "nginx stopped":
        two.paths.under(*webserver.NGINX_PID).unlink()
        assert two.switch("r3", False) == "r3 disabled"
    elif case == "no page of the radio":
        assert two.switch("r4", False) == "r4 disabled"
    elif case == "refused switch":
        assert "there is no radio r9" in two.switch("r9", False)
    else:
        assert "Not removed" in two.remove("r3", phrase="wrong")
        assert "r3" in [r.id for r in radios.load(two.paths).radios]
    assert two.nginx.nginx_calls() == []


def test_a_new_radio_has_no_page_to_apply(two):
    # why Add runs no Apply: its id has no saved page
    assert two.new_radio() == "r5"
    fresh = webserver.render_nginx_config(two.paths, two.svc().config().webserver, two.svc()._stack_web_proxies())
    assert fresh == two.nginx.loaded


# ---- a box that comes from LHPC 0.17.0 -----------------------------------------------------------------------------

@pytest.mark.parametrize("then", ["another switch", "the update"])
@pytest.mark.parametrize("page", [R3, "reticulum@r2"])
def test_a_page_left_behind_by_a_disabled_radio_goes_with_the_next_change(box, page, then):
    if page != R3:
        box.node_on("r4")                                                 # so Reticulum's page stays, r2 on or off
    box.save(R1, 8445)
    box.save(page, 8460)
    box.save("meshtastic@r2", 8446)
    box.apply()
    box.record_of_0170()
    box.radio_off("r2")
    box.radio_off("r3")
    left = {8460: False} if page != R3 else {}
    if then == "the update":
        proxy_rerender.mark(box.paths)
        ok, why = proxy_rerender.reconcile(box.svc())
        assert ok, why
        assert box.served() == {8445: False, **left}
    else:
        assert box.switch("r1", False) == "r1 disabled"
        assert box.served() == left


def test_a_removal_is_applied_on_an_older_record_too(two):
    two.record_of_0170()
    assert "Apply" not in two.remove("r3")
    assert two.served() == {8445: False}


@pytest.mark.parametrize("removed", [False, True])
def test_reticulums_page_is_shown_while_nginx_serves_it_under_another_radio(box, removed):
    box.node_on("r4")
    if not removed:                                                       # as LHPC 0.17.0 applied it
        box.save("reticulum@r4", 8461, PUBLIC)
        box.apply()
        box.save("reticulum@r2", 8460)
        view = box.svc().stack_web_view("reticulum@r4")
        assert (view["listen_scope"], view["live_port"]) == ("exposed", 8461)
    else:
        box.save("reticulum@r2", 8461, PUBLIC)
        box.apply()
        assert radio_start.remove_radio(box.svc(), "r2", "remove-r2").ok
    assert box.svc().stack_web_configure("reticulum@r4", port=0).ok
    view = box.svc().stack_web_view("reticulum@r4")
    assert (view["listen_scope"], view["live_port"], view["pending_disable"]) == ("exposed", 8461, True)
    assert box.served() == {8461: True}


def test_one_radios_page_is_not_shown_as_another_radios(two):
    two.save(R1, 0)
    two.save(R3, 0)
    two.apply()
    two.save(R1, 8445)
    two.apply()
    assert two.svc().stack_web_view(R1)["live_port"] == 8445
    assert two.svc().stack_web_view(R3)["listen_scope"] == "absent"


def test_an_older_record_does_not_confirm_another_entry_of_reticulums_page(box):
    # LHPC 0.17.0 served the entry of the node's radio, this release the lowest radio's: that one waits for an Apply
    box.node_on("r4")
    box.save("reticulum@r4", 8461)
    box.save(R3, 8446)
    box.apply()
    box.record_of_0170()
    box.save("reticulum@r2", 8460)
    assert WAITS in box.switch("r3", False)
    assert box.served() == {8446: False, 8461: False}
