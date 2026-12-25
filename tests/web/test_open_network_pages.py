"""The pages on which LHPC is opened to a network: what they name, what they warn of, and what their buttons then do."""
from __future__ import annotations

import nginx_fixture
import pytest
import radios_fixture
from htmlq import parse

from lhpc.core import ap_switch, config, net_devices, open_network
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService

HOME = "192.168.1.0/24"
PAGE = "graywolf@r1"


@pytest.fixture
def svc(tmp_path, monkeypatch):
    """A box that may join a Wi-Fi on its card wlan0."""
    (tmp_path / "config" / "stacks").mkdir(parents=True)
    radios_fixture.write(tmp_path)
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    monkeypatch.setattr(ap_switch, "actions", lambda svc: {"connect", "ap", "ap-on"})
    monkeypatch.setattr(net_devices, "join_card", lambda *a: ("wlan0", ""))
    monkeypatch.setattr(net_devices, "wifi_card", lambda svc: "wlan0")
    return svc


def _page_open(svc, access):
    config.save_stackweb_config(svc._paths, PAGE, port=8451, mode="lan", access_mode=access, allowed_cidrs=[HOME])


@pytest.fixture
def asked(svc, web, csrf):
    def ask(op="connect", **form):
        c = web(service_factory=lambda: svc)
        doc = parse(c.post(f"/network/{op}", data={"_csrf": csrf(c), **form}).get_data(as_text=True))
        [tick] = doc.find("input", name="allow_console")
        return doc, tick, " ".join(doc.text.split())
    return ask


@pytest.mark.parametrize("own_ap", [True, False], ids=["on the access point's card", "beside it"])
def test_the_join_page_names_what_its_tick_opens_and_the_tick_is_off(svc, asked, monkeypatch, own_ap):
    monkeypatch.setattr(svc, "network_supported", lambda: own_ap)
    _page_open(svc, "auth-everywhere")
    nginx_fixture.console_open(svc, HOME)
    doc, tick, text = asked(ssid="Camp")
    assert not tick.has_attr("checked") and not tick.has_attr("disabled") and doc.by_id("without-login") is None
    assert "Also open LHPC and my opened stacks to this network" in text
    assert "That is LHPC and Graywolf APRS @r1, each with its login" in text
    [red] = [e for e in doc.find("div") if "unless-ticked" in (e["class"] or "").split()]
    assert "LHPC does not open itself to Camp" in red.text and ("over SSH" in red.text) is own_ap


@pytest.mark.parametrize("console, page, label, names", [
    (HOME, None, "Also open LHPC and my", "That is LHPC, with its login"), (None, "auth-everywhere", "Also open my", "That is Graywolf APRS @r1, with its login")])
def test_lhpc_is_named_only_when_it_opens_itself(svc, asked, console, page, label, names):
    if page:
        _page_open(svc, page)
    nginx_fixture.console_open(svc, console) if console else nginx_fixture.runs_saved(svc)
    _doc, _tick, text = asked(ssid="Camp")
    assert label in text and names in text


@pytest.mark.parametrize("ready, why", [("never opened", "is not open to any network yet"), ("not applied", "Press Apply on the Webserver page first")])
@pytest.mark.parametrize("access", ["local-open-remote-auth", "no-auth"])
def test_a_tick_that_cannot_work_is_greyed_out_and_says_why(svc, asked, ready, why, access):
    if ready == "not applied":
        nginx_fixture.console_open(svc, HOME, access_mode=access)
        config.save_webserver_config(svc._paths, allowed_cidrs=[HOME, "10.0.0.0/8"])
        svc._invalidate_config()
    _doc, tick, text = asked(ssid="Camp")
    assert tick.has_attr("disabled") and not tick.has_attr("checked") and why in text


def test_a_red_box_stands_alone(svc, asked):
    """What has no login: one red box, with the tick in it, and it stays when the tick is set."""
    _page_open(svc, "no-auth")
    nginx_fixture.console_open(svc, HOME)
    doc, tick, text = asked(ssid="Camp")
    red = doc.by_id("without-login")
    assert not tick.has_attr("checked") and doc.within(red).find("input", name="allow_console")
    assert "everybody in this Wi-Fi could open Graywolf APRS @r1." in text and "Also open LHPC and my opened stacks" in red.text
    assert not [e for e in doc.find("div") if "unless-ticked" in (e["class"] or "").split()]


@pytest.mark.parametrize("access", ["local-open-remote-auth", "no-auth"])
@pytest.mark.parametrize("ready", [True, False], ids=["applied", "saved, not applied"])
def test_the_access_points_tick_is_on_at_first_unless_an_apply_waits(svc, asked, monkeypatch, access, ready):
    """A console that was never opened is named too: this tick opens it."""
    monkeypatch.setattr(ap_switch.net_devices, "choice", lambda view, for_ap: [{"device": "wlan0", "label": "Wi-Fi"}])
    config.save_webserver_config(svc._paths, access_mode=access)
    nginx_fixture.runs_saved(svc)
    if not ready:
        config.save_webserver_config(svc._paths, port=9443)
        svc._invalidate_config()
    doc, tick, text = asked("ap")
    assert (tick.has_attr("checked"), tick.has_attr("disabled")) == (ready, not ready)
    assert (open_network.UNAPPLIED in text) is not ready
    assert (doc.by_id("without-login") is not None) is (access == "no-auth")
    assert ("everybody on this access point could open the console." in text) is (access == "no-auth")
