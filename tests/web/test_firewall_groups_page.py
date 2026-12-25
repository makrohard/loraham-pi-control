"""The Firewall page's Policy and Configure in the groups Always, Running and Stopped: Running stands open and Stopped
closed, a headline names in red what its group opens without a password, a row says what is open and what asks for no
password, and the form keeps every tick, whichever group it is in. Which row is in which group: tests/host/test_firewall_groups.py."""
import pytest
from firewall_fixture import NET, meshtastic_svc as _svc
from htmlq import parse

from lhpc.core import commands, config
from lhpc.core.services import ControllerService

LEVELS = ("firewall-row--policy", "firewall-row--configure")


def _page(web, svc, level):
    r = web(service_factory=lambda: svc).get(f"/stacks/controller/menu/{level}")
    assert r.status_code == 200
    doc = parse(r.get_data(as_text=True))
    return doc.within(doc.by_id(level))


def _groups(page):
    """{name: (the group's element, its headline's text, its red marks, its table's text)}"""
    out = {}
    for el in page.find("details", class_="fwgrp"):
        group = page.within(el)
        head = group.find("summary")[0]
        out[head.text.split(" (")[0]] = (el, head.text, [p.text for p in group.within(head).find("span", class_="pill-bad")],
                                         group.find("table")[0].text)
    return out


@pytest.mark.parametrize("level", LEVELS)
def test_running_stands_open_and_stopped_closed(tmp_path, web, level):
    groups = _groups(_page(web, _svc(tmp_path, running=["r1"]), level))
    assert {name: el.has_attr("open") for name, (el, *_rest) in groups.items()} == {"Running": True, "Stopped": False}
    assert "Meshtastic @r1" in groups["Running"][3] and "Meshtastic @r2" in groups["Stopped"][3]
    assert [reds for _el, _head, reds, _table in groups.values()] == [[], []]


@pytest.mark.parametrize("level", LEVELS)
def test_the_headline_of_a_closed_group_names_an_open_port_without_a_password_in_red(tmp_path, web, level):
    svc = _svc(tmp_path, running=["r1"])
    assert svc.firewall_configure(allow_endpoints=["meshtastic-r2.tcp-4403"]).ok
    assert {name: reds for name, (_el, _head, reds, _table) in _groups(_page(web, svc, level)).items()} == {
        "Running": [], "Stopped": ["Meshtastic @r2: port 4536 is open without a password"]}


def test_nothing_is_called_safe_while_the_firewall_is_not_verified(tmp_path, web):
    groups = _groups(_page(web, _svc(tmp_path), LEVELS[0]))        # never applied on this box
    assert "nothing open" not in groups["Stopped"][1]


def test_the_form_has_the_ticks_of_both_groups(tmp_path, web):
    svc = _svc(tmp_path, running=["r1"])
    ticked = ["meshtastic-r1.tcp-4403", "meshtastic-r2.tcp-9443"]
    assert svc.firewall_configure(allow_endpoints=ticked).ok
    page = _page(web, svc, LEVELS[1])
    boxes = [b for b in page.within(page.find("form")[0]).find("input") if b["name"].startswith("allow_")]
    assert sorted(b["name"] for b in boxes) == sorted(f"allow_{e['id']}" for e in svc.firewall_settings_view()["endpoints"])
    assert sorted(b["name"] for b in boxes if "checked" in b.attrs) == [f"allow_{t}" for t in ticked]


def test_a_row_says_what_is_open_and_what_asks_for_no_password(tmp_path, web):
    svc = _svc(tmp_path, running=["r1"])
    ports = svc._page_ports()
    for pid, mode, access in (("meshtastic@r1", "lan", "local-open-remote-auth"), ("meshcom@r1", "lan", "no-auth"),
                              ("graywolf@r1", "local", "no-auth")):
        config.save_stackweb_config(svc._paths, pid, mode=mode, port=ports[pid], scheme="https", access_mode=access,
                                    allowed_cidrs=(NET,) if mode == "lan" else ())
    svc = ControllerService(system=svc._system, paths=svc._paths)
    assert svc.firewall_configure(allow_endpoints=["meshtastic-r1.tcp-4403"]).ok
    groups = _groups(_page(web, svc, LEVELS[0]))
    running, stopped = groups["Running"][3], groups["Stopped"][3]
    assert f"page {ports['meshtastic@r1']} · login" in running
    assert "direct tcp/4403 · no password · OPEN" in running and "direct tcp/9443 · no password · blocked" in running
    assert f"page {ports['meshcom@r1']} · no password" in stopped
    assert f"page {ports['graywolf@r1']} · port open, page local only" in stopped
    assert "Graywolf APRS @r1 not installed" in stopped and "not installed" not in running
    assert groups["Stopped"][2] == [f"MeshCom (QEMU) @r1: port {ports['meshcom@r1']} is open without a password"]


def test_nothing_open_is_said_only_of_a_firewall_that_is_on_and_verified(tmp_path, web, monkeypatch):
    svc = _svc(tmp_path)
    real = ControllerService.firewall_status
    monkeypatch.setattr(ControllerService, "firewall_status", lambda self, *a, **k: {**real(self, *a, **k), "live_ok": True})
    said = []
    for on in (True, False):
        assert svc.firewall_configure(enabled=on, confirm_close_ssh=True).ok
        said.append(["nothing open without a password" in _groups(_page(web, svc, level))["Stopped"][1] for level in LEVELS])
    assert said == [[True, True], [False, False]]


def test_always_names_the_console_ssh_and_the_opened_ports(tmp_path, web):
    svc = _svc(tmp_path)
    rows = [{"name": "SSH", "port": "22", "proto": "tcp", "from": "anywhere", "on": True},
            {"name": "Waev", "port": "8792", "proto": "tcp", "from": "home", "on": True}]
    assert svc.firewall_configure(open_ports=rows, confirm_close_ssh=True).ok
    said = _page(web, svc, LEVELS[0]).find("div", class_="fwgrp")[0].text
    assert "Console page 8443 · login · your networks SSH tcp/22 (anywhere) Ports you opened Waev tcp/8792 (home) Access" in said
    config.save_webserver_config(svc._paths, remote_exposed=True, bind="0.0.0.0", allowed_cidrs=(NET,), access_mode="no-auth")
    svc = ControllerService(system=svc._system, paths=svc._paths)
    assert "Console page 8443 · no password" in _page(web, svc, LEVELS[0]).find("div", class_="fwgrp")[0].text


def test_an_opened_port_of_no_listed_page_is_named_with_its_address(tmp_path, web):
    svc = _svc(tmp_path)
    config.save_stackweb_config(svc._paths, "meshcom@r9", mode="lan", port=9999, scheme="https", access_mode="auth-everywhere",
                                allowed_cidrs=(NET,))
    page = _page(web, ControllerService(system=svc._system, paths=svc._paths), LEVELS[0])
    always = page.within(page.find("div", class_="fwgrp")[0])
    [row] = [r for e in always.find("tr") if (r := always.within(e)).find("th")[0].text == "Other page ports"]
    assert [pill.text for pill in row.find("span", class_="pill")] == ["tcp/9999 @ *"]                    # every address


def test_a_stack_port_that_cant_be_used_is_the_reason_that_the_firewall_form_saves_nothing(tmp_path, web, csrf):
    svc = _svc(tmp_path)                                   # by hand: r2 listens 133 above its base, on 65633
    r2 = next(i for i in commands.stack_instances(svc.stack("kiss"), svc._paths) if i.rid == "r2")
    config.save_stack_config(svc._paths, "kiss", {"kiss_port": "65500"}, inst=r2)
    client = web(service_factory=lambda: svc)
    for form in ({"mode": "secure-default"}, {"recommended": "yes"}):
        r = client.post("/firewall/configure", data={"_csrf": csrf(client), **form}, follow_redirects=True)
        assert r.status_code == 200 and "not saved" in r.get_data(as_text=True) and "65500" in r.get_data(as_text=True)
