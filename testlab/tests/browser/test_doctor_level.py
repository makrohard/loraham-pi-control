"""The Doctor level (Apps › LoRaHAM Pi Control › Doctor) in a real browser: doctor.js runs doctor only on a user's open
of the level, on its Run / Run again buttons and on the level's own page; never on the Apps page load nor on a scripted
open (a #controller-doctor link). A fix's result block moves under its finding, or stays at the top when that finding
is gone, also on an in-page Run again. A reissue posts its form and its result lands on the Doctor page. Every busy
form shows its busy label on submit: the fetched Doctor forms and the confirm page's form."""
from __future__ import annotations

import pytest

from lhpc.core.doctor_findings import Finding, Fix, as_data
from lhpc.core.service_base import ActionResult
from lhpc.core.services import ControllerService

BASE = "http://127.0.0.1:9"
REPAIR = "lhpc self-update --repair-integration"
BOOT = Finding("boot", "boot-restore", "warn", "BOOT RESTORE WILL BE SKIPPED — the units differ", "  ! ", (), True,
               (Fix("run", REPAIR, confirm=True, action=("repair-integration",)),))
CERT = Finding("certs", "client-cert", "warn", "client certificate 'phone': expires in 20 days", " !", (), False,
               (Fix("run", "lhpc webserver cert reissue phone", action=("reissue", "phone")),))
REPAIRED = "Web + one-click updater integration installed/repaired."
REISSUED = "Client certificate 'phone' reissued"
# Every toggle of the Doctor level, recorded from before the scripted open (it fires one too).
TOGGLES = ("document.addEventListener('toggle', e => { if (e.target.id === 'controller-doctor') "
           "window.lhpcToggles = (window.lhpcToggles || 0) + 1; }, true);")
# After confirm.js's document listener (window comes last in the bubble): the button's state it left; `hold` stops
# the POST, so the page stays to be read.
BUSY = ("window.addEventListener('submit', e => { const b = e.target.querySelector('button[type=submit]');"
        " window.lhpcBusy = [b.textContent, b.disabled, e.target.getAttribute('aria-busy')];"
        " if (window.lhpcHold) e.preventDefault(); });")


@pytest.fixture()
def doctor(monkeypatch, flask_page):
    """(open(path) -> page, state): the console's doctor returns state["findings"] and counts each run in
    state["runs"]; its repair returns ok and records its (restart, bus_check) flags in state["repairs"]; a reissue
    returns ok and records its label in state["reissues"]."""
    state = {"findings": [BOOT, CERT], "runs": 0, "repairs": [], "reissues": []}

    def run_doctor(self):
        state["runs"] += 1
        return ActionResult(True, "doctor", data=as_data(state["findings"], []))

    def repair(self, *, restart=True, bus_check=False):
        state["repairs"].append((restart, bus_check))
        return ActionResult(True, REPAIRED, details=["lhpc-web.service: rewritten"])
    monkeypatch.setattr(ControllerService, "doctor", run_doctor)

    def reissue(self, label, passphrase, accept_unverified=False):
        state["reissues"].append(label)
        return ActionResult(True, REISSUED)
    monkeypatch.setattr(ControllerService, "self_update_repair_integration", repair)
    monkeypatch.setattr(ControllerService, "webserver_cert_reissue", reissue)

    def open_(path):
        page, _posts = flask_page(path=path, run_posts=True)
        page.wait_for_load_state("networkidle")
        return page
    return open_, state


def _ran(page, click):
    """Click `click` and wait for the doctor fragment it fetches to land in the output."""
    with page.expect_response(lambda r: "/doctor/result" in r.url):
        page.click(click)
    page.wait_for_selector("#controller-doctor .doctor-out li.doctor-finding")


def test_doctor_runs_only_on_a_users_open_its_buttons_and_its_own_page(doctor):
    open_, state = doctor
    page = open_("/stacks")
    assert page.evaluate("() => document.readyState") == "complete" and page.query_selector("#controller-doctor")
    assert state["runs"] == 0                                        # the Apps page load never runs doctor

    page.evaluate(f"() => {{ {TOGGLES} location.hash = '#controller-doctor'; }}")   # a link's hashchange
    page.wait_for_function("() => document.getElementById('controller-doctor').open && window.lhpcToggles > 0")
    page.wait_for_load_state("networkidle")
    assert state["runs"] == 0                                        # a scripted open: opened, not run
    _ran(page, "#controller-doctor .doctor-out button.doctor-rerun")  # the shell's Run
    assert state["runs"] == 1
    _ran(page, "#controller-doctor .doctor-out button.doctor-rerun")  # the fragment's Run again
    assert state["runs"] == 2

    page.click("#controller-doctor > summary")                        # a user's close: no run
    page.wait_for_function("() => !document.getElementById('controller-doctor').open")
    _ran(page, "#controller-doctor > summary")                        # a user's open: one run
    assert state["runs"] == 3

    with page.expect_response(lambda r: "/doctor/result" in r.url):
        page.goto(BASE + "/stacks/controller/menu/controller-doctor", wait_until="load")
    page.wait_for_selector("#controller-doctor .doctor-out li.doctor-finding")
    assert state["runs"] == 4                                        # its own page runs it once


def test_a_fetched_doctor_form_shows_its_busy_label(doctor):
    open_, _state = doctor
    page = open_("/stacks/controller/menu/controller-doctor")
    page.wait_for_selector("#controller-doctor .doctor-out li.doctor-finding")
    page.evaluate(f"() => {{ {BUSY} window.lhpcHold = true; }}")
    form = "#controller-doctor form[action='/webserver/cert']"
    page.check(form + " input[name=confirmed]")
    page.click(form + " button[type=submit]")
    assert page.evaluate("() => window.lhpcBusy") == ["Reissuing…", True, "true"]


def test_a_repair_result_lands_under_its_finding_or_at_the_top_when_it_is_gone(doctor):
    open_, state = doctor
    page = open_("/stacks/controller/menu/controller-doctor")
    page.wait_for_selector("#controller-doctor .doctor-out li.doctor-finding")
    form = "#controller-doctor form[action='/doctor/repair-integration']"
    page.check(form + " input[name=confirmed]")
    page.click(form + " button[type=submit]")
    block = page.wait_for_selector("[data-fix-slot='repair-integration'] > .doctor-fix-result")
    assert REPAIRED in block.inner_text() and state["repairs"] == [(False, True)]
    assert page.evaluate("() => location.search") == "?fix=repair-integration"

    state["findings"] = [CERT]                                       # the repair fixed it: the next run lacks it
    page.check(form + " input[name=confirmed]")
    page.click(form + " button[type=submit]")
    page.wait_for_function("() => location.search === '?fix=repair-integration' && !document.querySelector("
                           "\"[data-fix-slot='repair-integration']\") && document.querySelector('li.doctor-finding')")
    tops = page.query_selector_all("#controller-doctor > .body > .doctor-fix-result")
    assert len(tops) == 1 and REPAIRED in tops[0].inner_text() and len(state["repairs"]) == 2


def test_a_reissue_posts_its_form_and_lands_its_result_on_the_doctor_page(doctor):
    open_, state = doctor
    page = open_("/stacks/controller/menu/controller-doctor")
    page.wait_for_selector("#controller-doctor .doctor-out li.doctor-finding")
    form = "#controller-doctor form[action='/webserver/cert']"
    page.check(form + " input[name=confirmed]")
    page.click(form + " button[type=submit]")
    block = page.wait_for_selector("#controller-doctor .doctor-fix-result")
    assert REISSUED in block.inner_text() and state["reissues"] == ["phone"]
    assert "fix=reissue" in page.evaluate("() => location.search")


def test_run_again_keeps_a_repair_result_at_the_top_when_its_finding_is_gone(doctor):
    open_, state = doctor
    page = open_("/stacks/controller/menu/controller-doctor")
    page.wait_for_selector("#controller-doctor .doctor-out li.doctor-finding")
    form = "#controller-doctor form[action='/doctor/repair-integration']"
    page.check(form + " input[name=confirmed]")
    page.click(form + " button[type=submit]")
    page.wait_for_selector("[data-fix-slot='repair-integration'] > .doctor-fix-result")

    state["findings"] = [CERT]                                       # the next run lacks the repaired finding
    page.click("#controller-doctor .doctor-out button.doctor-rerun")  # an in-page run, no reload
    page.wait_for_function("() => !document.querySelector(\"[data-fix-slot='repair-integration']\") && "
                           "document.querySelector('#controller-doctor .doctor-out li.doctor-finding')")
    tops = page.query_selector_all("#controller-doctor > .body > .doctor-fix-result")
    assert len(tops) == 1 and REPAIRED in tops[0].inner_text()


def test_the_confirm_pages_form_shows_its_busy_label(doctor):
    open_, _state = doctor
    page = open_("/stacks")
    # The confirm page of a stop, reached by the same POST a Stop button sends.
    page.evaluate("""() => { const f = document.createElement('form'); f.method = 'post'; f.action = '/action';
      for (const [k, v] of [['_csrf', document.querySelector('input[name=_csrf]').value], ['op', 'stop'],
                            ['target', 'kiss@r1']]) {
        const i = document.createElement('input'); i.type = 'hidden'; i.name = k; i.value = v; f.appendChild(i); }
      document.body.appendChild(f); f.submit(); }""")
    page.wait_for_selector("form[data-busy-form] input[name=confirmed]", state="attached")
    page.evaluate(f"() => {{ {BUSY} window.lhpcHold = true; }}")
    page.click("form[data-busy-form] button[type=submit]")
    assert page.evaluate("() => window.lhpcBusy") == ["Stopping… the page updates when it is done", True, "true"]
