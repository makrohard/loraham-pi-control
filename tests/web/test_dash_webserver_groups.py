"""Home's Webserver box in the groups Running and Stopped: which row stands in which group, what a stopped stack's row
says, and what a closed group's headline names in red. The rows themselves: tests/web/test_stackweb.py."""
import pytest
from firewall_fixture import meshtastic_svc
from htmlq import parse

from lhpc.core import config, stack_groups
from lhpc.core.probes.backends import Listener

CONSOLE = {"kind": "console", "name": "LHPC", "port": 8443, "posture": None, "in_summary": True}


def _page_row(name, sid, rid, port, auth="remote-auth", level="ok", **over):
    return {"kind": "stack", "name": name, "sid": sid, "rid": rid, "port": port, "in_summary": True, "live": True,
            "posture": {"auth": auth, "auth_level": level}, **over}


def _port_row(name, sid, rid, port, level="ok", **over):
    return {"kind": "port", "name": name, "sid": sid, "rid": rid, "port": str(port), "in_summary": True,
            "exposure": {"level": level, "label": ""}, **over}


def _groups(tmp_path, *rows, running=("r1",), endpoints=(), console=CONSOLE):
    svc = meshtastic_svc(tmp_path, running=running)
    return stack_groups.webserver(svc, [console, *rows], svc.build_snapshot(), endpoints)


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


@pytest.mark.parametrize("over", [{"stopped": True}, {"radio_off": "disabled"}])
def test_a_row_that_only_still_listens_is_not_shown_as_running(tmp_path, over):
    g = _groups(tmp_path, _page_row("Meshtastic @r1", "meshtastic", "r1", 9443, **over))
    assert g["running"]["count"] == 0 and _names(g["stopped"]) == [("", ["Meshtastic @r1"])]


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
    ends = [{"id": "meshtastic-r2.tcp-4403", "port": 4536, "auth": "none"},
            {"id": "loraham-kiss-tnc-r1.tcp-8001", "port": 8001, "auth": "none"}]
    g = _groups(tmp_path, endpoints=ends, console={**CONSOLE, "unread": unread})["stopped"]
    [(_heading, [row])] = g["radios"]                                            # no stack that is not installed
    assert row["name"] == "Meshtastic @r2"
    assert row["quiet"] == ["page 9450 · login · stack stopped", f":4536 · no password · {port_says}"]


def test_a_stopped_stack_has_one_row_and_a_page_that_is_off_is_not_named(tmp_path, monkeypatch):
    monkeypatch.setattr(stack_groups.radio_start, "stack_installed", lambda svc, stack, comps: stack.id == "meshtastic")
    config.save_stackweb_config(meshtastic_svc(tmp_path)._paths, "meshtastic@r2", port=0, mode="lan")
    ends = [{"id": "meshtastic-r2.tcp-4403", "port": 4536, "auth": "none"}]
    [(_heading, [row])] = _groups(tmp_path, endpoints=ends)["stopped"]["radios"]
    assert row["quiet"] == [":4536 · no password · not listening"]
    listens = _port_row("Meshtastic @r2", "meshtastic", "r2", 4536, level="bad")
    assert _names(_groups(tmp_path, listens, endpoints=ends)["stopped"]) == [("", ["Meshtastic @r2"])]


def test_home_shows_running_open_and_stopped_closed_with_its_risk_and_hides_the_reasons_until_a_click(tmp_path, web):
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
    lines = [doc.by_id(i) for i in pill["aria-controls"].split()]                     # the open box's and the folded one's
    assert len(lines) == 2 and all(el.has_attr("hidden") and "8001" in el.text for el in lines)
