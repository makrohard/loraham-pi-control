"""Home's Webserver box in the groups Running and Stopped: which row stands in which group, what a stopped stack's row
says, and what a closed group's headline names in red. The rows themselves: tests/web/test_stackweb.py."""
import pytest
from firewall_fixture import meshtastic_svc
from htmlq import parse

from lhpc.core import commands, config, stack_groups, webserver
from lhpc.core.probes.backends import Listener

CONSOLE = {"kind": "console", "name": "LHPC", "port": 8443, "posture": None, "in_summary": True}


def _page_row(name, sid, rid, port, auth="remote-auth", level="ok", **over):
    return {"kind": "stack", "name": name, "sid": sid, "rid": rid, "port": port, "in_summary": True, "live": True, "direct_scope": "absent",
            "posture": {"auth": auth, "auth_level": level}, **over}


def _port_row(name, sid, rid, port, level="ok", **over):
    return {"kind": "port", "name": name, "sid": sid, "rid": rid, "port": str(port), "in_summary": True, "live_scope": "exposed",
            "exposure": {"level": level, "label": ""}, **over}


def _groups(tmp_path, *rows, running=("r1",), console=CONSOLE):
    svc = meshtastic_svc(tmp_path, running=running)
    return stack_groups.webserver(svc, [console, *rows], svc.build_snapshot())


def _names(group):
    return [(heading, [w["name"] for w in rows]) for heading, rows in group["radios"]]


def test_a_row_stands_in_the_group_of_its_radios_instance(tmp_path):
    g = _groups(tmp_path, _page_row("Meshtastic @r2", "meshtastic", "r2", 9444), _port_row("Meshtastic", "meshtastic", "", 4403),
                _page_row("Meshtastic @r1", "meshtastic", "r1", 9443), _port_row("Meshtastic @r1", "meshtastic", "r1", 4404))
    assert g["console"] is CONSOLE
    assert _names(g["running"]) == [("", ["Meshtastic @r1", "Meshtastic @r1", "Meshtastic"])]
    assert _names(g["stopped"]) == [("", ["Meshtastic @r2"])]
    assert (g["running"]["count"], g["stopped"]["count"]) == (2, 1)            # a stack's page and port count once


def test_the_radios_have_headings_only_when_there_are_several(tmp_path):
    rows = [_port_row("Meshtastic @r2", "meshtastic", "r2", 4536), _port_row("Meshtastic @r1", "meshtastic", "r1", 4403),
            _port_row("Meshtastic", "meshtastic", "", 4999)]
    assert _names(_groups(tmp_path, *rows, running=("r1", "r2"))["running"]) == [
        ("Radio r1", ["Meshtastic @r1"]), ("Radio r2", ["Meshtastic @r2"]), ("No radio", ["Meshtastic"])]


@pytest.mark.parametrize("over, order", [({"stopped": True}, ["r1", "r2"]), ({"radio_off": "disabled"}, ["r2", "r1"])])
def test_a_row_that_only_still_listens_is_not_shown_as_running(tmp_path, over, order):       # a radio that is off: last
    g = _groups(tmp_path, _page_row("Meshtastic @r1", "meshtastic", "r1", 9443, **over))
    assert g["running"]["count"] == 0
    assert _names(g["stopped"]) == [(f"Radio {rid}", [f"Meshtastic @{rid}"]) for rid in order]


@pytest.mark.parametrize("row, quiet, risks", [
    (_page_row("Meshtastic @r2", "meshtastic", "r2", 9444), ["page 9444 · login · stack stopped"], []),
    (_page_row("Meshtastic @r2", "meshtastic", "r2", 9444, auth="no-auth", level="bad"), [],
     ["Meshtastic @r2: port 9444 still listens, open without a password"]),
    (_port_row("Meshtastic @r2", "meshtastic", "r2", 4536, level="bad"), [],
     ["Meshtastic @r2: port 4536 still listens, open without a password"]),
    (_port_row("Meshtastic @r2", "meshtastic", "r2", 4536, level="bad", foreign=True), [], []),       # not the stack's
    (_port_row("Meshtastic @r2", "meshtastic", "r2", 4536, level="warn"), [], []),                    # your networks
    (_page_row("Meshtastic @r2", "meshtastic", "r2", 9444, auth="no-auth", level="bad", in_summary=False), [], []),
])
def test_a_stopped_stacks_listener_is_red_only_without_a_password(tmp_path, row, quiet, risks):
    g = _groups(tmp_path, row)["stopped"]
    [(_heading, [shown])] = g["radios"]
    assert (shown["quiet"], g["risks"]) == (quiet, risks)


@pytest.mark.parametrize("row, port, login", [
    (_page_row("Meshtastic @r2", "meshtastic", "r2", 9444, live=False), "9444", True),                # the listeners were not read
    (_page_row("Meshtastic @r2", "meshtastic", "r2", 9444, live=False, direct_scope="loopback"), "9444", True),    # only the stack's own port
    (_page_row("Meshtastic @r2", "meshtastic", "r2", 9444, auth="no-auth", level="bad", live=False), "9444", False),
    (_port_row("Meshtastic @r2", "meshtastic", "r2", 4536, level="bad", live_scope="unverified"), "4536", False),  # its process does not show it
])
def test_a_listener_that_nobody_has_seen_is_not_called_listening(tmp_path, row, port, login):
    g = _groups(tmp_path, row, console={**CONSOLE, "unread": True})["stopped"]
    [(_heading, [shown])] = g["radios"]
    [says], other = (shown["quiet"], g["risks"]) if login else (g["risks"], shown["quiet"])      # red only without a password
    assert port in says and other == []
    assert ("login" in says, "without a password" in says) == (login, not login)
    assert "still listens" not in says and "may still listen" in shown["listens"]
    assert "unverified" in says or "may" in says


def test_a_stopped_stacks_page_without_a_proxy_goes_by_its_own_port(tmp_path):
    row = _page_row("Meshtastic @r2", "meshtastic", "r2", None, posture=None, live=False, direct_scope="exposed")
    [(_heading, [shown])] = _groups(tmp_path, row)["stopped"]["radios"]
    assert shown["listens"] == "still listens"


def test_a_stopped_stacks_page_is_shut_when_the_listeners_were_read_and_it_has_none(tmp_path):
    row = _page_row("Meshtastic @r2", "meshtastic", "r2", 9444, live=False, direct_scope="exposed")     # its own port listens
    [(_heading, [shown])] = _groups(tmp_path, row, console={**CONSOLE, "unread": False})["stopped"]["radios"]
    [says] = shown["quiet"]
    assert "9444" in says and "login" in says and "not listening" in says and shown["listens"] == "does not listen"
    [(_heading, [off])] = _groups(tmp_path, {**row, "radio_off": "disabled"}, console={**CONSOLE, "unread": False})["stopped"]["radios"]
    assert off["listens"] != "does not listen"                 # that row's hint goes on with "until Apply"


@pytest.mark.parametrize("mode", ["no-auth", "local-open-remote-auth"])
def test_home_tells_a_stopped_stacks_shut_page_from_its_port_that_still_listens(tmp_path, web, mode):
    svc = meshtastic_svc(tmp_path, running=["r1"])
    config.save_stackweb_config(svc._paths, "meshtastic@r2", port=9450, mode="lan", access_mode=mode, allowed_cidrs=["10.0.0.0/8"])
    cfg = svc.config()
    webserver.write_evidence(svc._paths, {"effective": {}})
    webserver.record_applied(svc._paths, svc._ws_policy(svc._stack_web_proxies(cfg), cfg))
    [own] = [w["direct_port"] for w in svc.dashboard_webservers() if w["kind"] == "stack" and w["rid"] == "r2"]
    svc._system.procfs.listeners[:] = [Listener("ipv4", "127.0.0.1", int(own), 5)]
    doc = parse(web(service_factory=lambda: svc).get("/").get_data(as_text=True))
    says = [e["title"] for e in doc.within(doc.by_id("wsgrp-stopped")).find("span", **{"data-state": "instance-stopped"}) if e["title"]]
    assert [("page" in t, "port" in t, "does not listen" in t, "still listens" in t) for t in says] == [
        (True, False, True, False), (False, True, False, True)], says


def test_a_running_groups_risk_is_named_too_also_of_a_port_shown_on_its_pages_line(tmp_path):
    page = _page_row("Meshtastic @r1", "meshtastic", "r1", None, posture=None)
    g = _groups(tmp_path, page, _port_row("Meshtastic @r1", "meshtastic", "r1", 4403, level="bad", merged=True))["running"]
    assert g["risks"] == ["Meshtastic @r1: port 4403 is open without a password"]
    assert _names(g) == [("", ["Meshtastic @r1"])] and g["count"] == 1


@pytest.mark.parametrize("unread, port_says", [(False, "not listening"), (True, "stack stopped")])
def test_a_stopped_stack_without_a_listener_says_what_it_would_open(tmp_path, monkeypatch, unread, port_says):
    # Without a read of the listeners none is called absent.
    monkeypatch.setattr(stack_groups.radio_start, "stack_installed", lambda svc, stack, comps: stack.id == "meshtastic")
    config.save_stackweb_config(meshtastic_svc(tmp_path)._paths, "meshtastic@r2", port=9450, mode="local")
    g = _groups(tmp_path, console={**CONSOLE, "unread": unread})["stopped"]
    [(_heading, [row])] = g["radios"]                                            # no stack that is not installed
    assert row["name"] == "Meshtastic @r2"
    assert row["quiet"] == ["page 9450 · login · stack stopped",
                            f":4536 · no password · {port_says}", f":9576 · no password · {port_says}"]


def test_a_stopped_stack_that_opens_its_port_on_the_box_alone_has_its_row_too(tmp_path, monkeypatch):
    # Running, KISS stands there with its port on 127.0.0.1; a Stop must not take it out of the box.
    monkeypatch.setattr(stack_groups.radio_start, "stack_installed", lambda svc, stack, comps: stack.id in ("kiss", "graywolf"))
    config.save_stackweb_config(meshtastic_svc(tmp_path)._paths, "graywolf@r1", port=9447, mode="local", access_mode="no-auth")
    says = {w["name"]: w["quiet"] for _heading, ws in _groups(tmp_path)["stopped"]["radios"] for w in ws}
    assert says["LoRaHAM KISS TNC @r1"] == [":8001 · no password · not listening"]
    assert says["Graywolf APRS @r1"] == ["page 9447 · no password · stack stopped", ":8080 · login · not listening"]


def test_a_stopped_stack_whose_settings_cant_be_read_says_so_and_the_box_keeps_its_rows(tmp_path, monkeypatch):
    monkeypatch.setattr(stack_groups.radio_start, "stack_installed", lambda svc, stack, comps: stack.id == "kiss")
    broken = meshtastic_svc(tmp_path)._paths.under("config", "stacks", "kiss.toml")
    broken.parent.mkdir(parents=True, exist_ok=True)
    broken.write_text("a = [\n")
    g = _groups(tmp_path, _page_row("Meshtastic @r1", "meshtastic", "r1", 9443))
    assert g["console"] is CONSOLE and _names(g["running"]) == [("", ["Meshtastic @r1"])]
    rows = [w for _heading, ws in g["stopped"]["radios"] for w in ws]
    assert rows and all(w["quiet"] == ["settings can't be read"] for w in rows)


def test_a_stopped_stacks_port_that_cant_be_used_is_named_at_its_row_and_the_box_keeps_its_rows(tmp_path, web, monkeypatch):
    # A save refuses it: r2 listens 133 above its base, on 65633.
    monkeypatch.setattr(stack_groups.radio_start, "stack_installed", lambda svc, stack, comps: stack.id == "kiss")
    svc = meshtastic_svc(tmp_path, running=["r1"])
    r2 = next(i for i in commands.stack_instances(svc.stack("kiss"), svc._paths) if i.rid == "r2")
    config.save_stack_config(svc._paths, "kiss", {"kiss_port": "65500"}, inst=r2)
    doc = parse(web(service_factory=lambda: svc).get("/").get_data(as_text=True))
    text = {g["id"]: g.text for g in doc.find("details", class_="wsgrp")}
    assert set(text) == {"wsgrp-running", "wsgrp-stopped"}
    assert "LHPC" in text["wsgrp-running"] and ":8001 · no password" in text["wsgrp-stopped"]
    assert "65500 on r2" in text["wsgrp-stopped"]


def test_a_stopped_stack_has_one_row_and_a_page_that_is_off_is_not_named(tmp_path, monkeypatch):
    monkeypatch.setattr(stack_groups.radio_start, "stack_installed", lambda svc, stack, comps: stack.id == "meshtastic")
    config.save_stackweb_config(meshtastic_svc(tmp_path)._paths, "meshtastic@r2", port=0, mode="lan")
    [(_heading, [row])] = _groups(tmp_path)["stopped"]["radios"]
    assert row["quiet"] == [":4536 · no password · not listening", ":9576 · no password · not listening"]
    listens = _port_row("Meshtastic @r2", "meshtastic", "r2", 4536, level="bad")
    assert _names(_groups(tmp_path, listens)["stopped"]) == [("", ["Meshtastic @r2"])]


@pytest.mark.parametrize("read", [True, False])
def test_home_says_that_a_stopped_stacks_page_still_listens_only_when_it_was_seen(tmp_path, web, read):
    svc = meshtastic_svc(tmp_path, running=["r1"])
    config.save_stackweb_config(svc._paths, "meshtastic@r2", port=9450, mode="lan", access_mode="no-auth", allowed_cidrs=["10.0.0.0/8"])
    cfg = svc.config()
    webserver.write_evidence(svc._paths, {"effective": {}})
    webserver.record_applied(svc._paths, svc._ws_policy(svc._stack_web_proxies(cfg), cfg))
    svc._system.procfs.listeners[:] = [Listener("ipv4", "0.0.0.0", 9450, 5)] if read else []
    doc = parse(web(service_factory=lambda: svc).get("/").get_data(as_text=True))
    stopped = doc.within(doc.by_id("wsgrp-stopped"))
    [red] = stopped.within(stopped.find("summary")[0]).find("span", class_="pill-bad")
    [pill] = [e for e in stopped.find("span", **{"data-state": "instance-stopped"}) if "page" in e["title"]]
    for text in (red.text, pill["title"]):
        assert ("still listens" in text, "may still listen" in text) == (read, not read)
    assert "9450" in red.text
    said = {link.text for link in stopped.find("a", class_="wsurl")}
    assert ("listener unverified" in said) is not read and "proxy not active — Apply" not in said, said


def test_a_stack_that_runs_stands_under_running_while_the_hardware_list_cant_be_read(tmp_path, web):
    svc = meshtastic_svc(tmp_path, running=["r1"])
    svc._system.procfs.listeners[:] = [Listener("ipv4", "0.0.0.0", 4403, 5), Listener("ipv4", "0.0.0.0", 8001, 6)]
    svc._paths.under("config", "radios.toml").write_text("[[radio]\n")
    doc = parse(web(service_factory=lambda: svc).get("/").get_data(as_text=True))
    names = {g["id"]: {n.text for n in doc.within(g).find("a", class_="wsname")} for g in doc.find("details", class_="wsgrp")}
    assert any("Meshtastic" in n for n in names["wsgrp-running"]) and not any("Meshtastic" in n for n in names["wsgrp-stopped"])
    assert any("KISS" in n for n in names["wsgrp-stopped"])                           # its port listens, it isn't started


def test_home_shows_running_open_and_stopped_closed_with_its_risk_and_hides_the_reasons_until_a_click(tmp_path, web, monkeypatch):
    monkeypatch.setattr(stack_groups.radio_start, "stack_installed", lambda svc, stack, comps: stack.id == "meshtastic")
    svc = meshtastic_svc(tmp_path, running=["r1"])
    svc._system.procfs.listeners[:] = [Listener("ipv4", "0.0.0.0", 8001, 5)]          # the KISS port, its stack stopped
    doc = parse(web(service_factory=lambda: svc).get("/").get_data(as_text=True))
    box = doc.within(doc.by_id("wsbox"))
    groups = {g["id"]: (g.has_attr("open"), box.within(g)) for g in box.find("details", class_="wsgrp")}
    assert {i: is_open for i, (is_open, _g) in groups.items()} == {"wsgrp-running": True, "wsgrp-stopped": False}
    assert groups["wsgrp-running"][1].find("a", class_="wsname")[0].text == "LHPC"
    [red] = groups["wsgrp-stopped"][1].within(groups["wsgrp-stopped"][1].find("summary")[0]).find("span", class_="pill-bad")
    assert "KISS" in red.text and "port 8001 still listens, open without a password" in red.text
    [pill] = box.find("button", class_="hintpill")
    assert pill["aria-expanded"] == "false" and "pill-bad" in pill.classes
    assert groups["wsgrp-running"][1].find("span", class_="names")[0].text == "Meshtastic @r1"
    assert [h.text for h in groups["wsgrp-stopped"][1].find("div", class_="radio")] == ["Radio r1", "Radio r2"]
    lines = [doc.by_id(i) for i in pill["aria-controls"].split()]                     # the open box's and the folded one's
    assert len(lines) == 2 and all(el.has_attr("hidden") and "8001" in el.text for el in lines)
