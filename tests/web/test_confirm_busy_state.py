"""Week item 8 (W203): a confirm page's Apply button shows a busy state the moment it is clicked.

A confirmed stop runs inside the POST (no detached job), so the page used to sit unchanged until the stop
ended and looked frozen. The confirmed form now names its busy label and loads confirm.js, which disables
the button and shows that label on submit; the click itself is the browser lane's. Here: what the page
hands the script, for every op whose confirm page renders the form.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest
from htmlq import parse

from lhpc.adapters.web import app as web_app
from lhpc.core import service_webserver

# op -> (target whose plan renders the confirmed form, the label's word)
OPS = {"stop": ("kiss@r1", "Stopping"),                  # W2: a stop names its instance "update": ("kiss", "Updating"), "uninstall": ("kiss", "Uninstalling"),
       "clean": ("kiss", "Cleaning"), "build": ("kiss", "Building")}


def _confirm_page(web, csrf, op, target):
    c = web()
    r = c.post("/action", data={"_csrf": csrf(c), "op": op, "target": target})
    assert r.status_code == 200, r.status_code
    return parse(r.data.decode())


def _confirmed_form(doc):
    forms = [f for f in doc.find("form") if any(i["name"] == "confirmed" and i["value"] == "yes"
                                                 for i in doc.within(f).find("input"))]
    assert len(forms) == 1, f"{len(forms)} confirmed forms"
    return forms[0]


@pytest.mark.parametrize("op", sorted(OPS))
def test_the_confirmed_form_names_its_busy_label(web, csrf, op):
    target, word = OPS[op]
    doc = _confirm_page(web, csrf, op, target)
    form = _confirmed_form(doc)
    assert form.has_attr("data-busy-form")
    buttons = [b for b in doc.within(form).find("button") if b["type"] == "submit"]
    assert len(buttons) == 1
    assert buttons[0]["data-busy-label"] == f"{word}…"                                # the op's own word, nothing after it


@pytest.mark.parametrize("op", sorted(OPS))
def test_the_confirm_page_loads_the_busy_script(web, csrf, op):
    doc = _confirm_page(web, csrf, op, OPS[op][0])
    assert any(re.fullmatch(r"/static/confirm\.js\?v=[0-9a-f]{12}", s["src"] or "") for s in doc.find("script"))   # rule-10: a versioned URL: the fixed path and a generated file hash


def test_control_cancel_stays_a_link_outside_the_busy_form(web, csrf):
    doc = _confirm_page(web, csrf, "stop", "kiss@r1")
    form = _confirmed_form(doc)
    cancel = doc.within(form).find("a", class_="cancel")
    assert len(cancel) == 1 and cancel[0]["href"] and not cancel[0].has_attr("data-busy-label")


# --- every form whose POST can take a while -------------------------------------------------------------------------
# Routes that wait without a call this test can follow: the radio switch and Remove, the clock and the network Retry (a
# reload of the CRL), a new server certificate, the firewall's helper.
WAITS = {"hardware_enabled", "hardware_remove", "clock_action", "network_action", "webserver_tls_renew", "firewall_configure",
         "firewall_apply"}
# The Network panel's own forms open a question or answer at once; its question page (network_confirm.html) counts.
# Buttons that only open a confirm page.
ASKS = {("_ws_cert_client.html", "Renew"), ("_doctor_result.html", "Reissue {{ fx.action[1] }}")}


def _calls(node, *owners):
    """The names called on one of `owners` (`self.x()`, `service.x()`) inside `node`."""
    return {n.func.attr for n in ast.walk(node) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
            and isinstance(n.func.value, ast.Name) and n.func.value.id in owners}


def _functions(module):
    tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
    return [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]


def _applying_routes():
    """The functions of app.py that call a service method which ends in an Apply or a reload of nginx."""
    methods = {f.name: _calls(f, "self", "_ws") for f in _functions(service_webserver)}
    reach, size = {"webserver_apply", "reload"}, 0
    while len(reach) != size:
        size = len(reach)
        reach |= {name for name, called in methods.items() if called & reach}
    return {f.name for f in _functions(web_app) if _calls(f, "service") & reach}


def test_every_form_that_can_apply_or_reload_shows_that_it_works():
    """A whole-console invariant no driven path can prove for every form, so it reads the routes' and the service's
    source (tests/README.md rule 1, exception). Its behavioural twin:
    test_a_switched_radio_shows_that_it_works_and_takes_no_second_click (testlab/tests/browser/test_hardware_page.py)."""
    routes = _applying_routes()
    assert {"webserver_apply", "webserver_configure", "webserver_reset", "stack_web_configure", "stack_webs_configure",
            "webserver_cert"} <= routes
    seen, plain = set(), []
    for path in sorted((Path(web_app.__file__).parent / "templates").glob("*.html")):
        doc = parse(path.read_text(encoding="utf-8"))
        for form in doc.find("form", method="post"):
            route = re.search(r"url_for\('(\w+)'(?:, op='([\w-]+)')?", form["action"] or "")
            if not route or route[1] not in routes | WAITS or (route[1] == "network_action" and path.name != "network_confirm.html"):
                continue
            seen.add(route[1])
            for button in doc.within(form).find("button", type="submit"):
                if (path.name, button.text) not in ASKS and not (form.has_attr("data-busy-form")
                                                                 and button.has_attr("data-busy-label")):
                    plain.append((path.name, route[1], button.text))
    assert seen >= WAITS | {"webserver_apply", "webserver_configure", "webserver_cert"}
    assert not plain, f"buttons that look frozen while they work: {plain}"
