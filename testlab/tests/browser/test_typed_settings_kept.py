"""What a person typed into a settings form stays on the page until it is saved or discarded: after a save the box
refused, after a reload, and when the row is closed and opened again. Never kept: a key, the fixed position, a consent,
a Remove tick, a tick that opens a port. Real Chromium over the real console app; the tab's storage is read only to show what is NOT in it."""
from __future__ import annotations

import re

ORIGIN = "http://127.0.0.1:9"
KISS = "/stacks?open=kiss&cfg=kiss&radio=r1"
PORT = 'input[name="c_kiss_port"]'
RXF = 'input[name="c_rx_freq"]'
TXF = 'input[name="c_tx_freq"]'
VERBOSE = 'input[name="c_verbose"]'
LOG = 'select[name="c_rf_log"]'
SAVE = 'button[form="cfg-form-kiss"]'
RESULT = ".depnote.panel-result, .depnote.flash"
NOTE = ".unsaved-note"
CALLSIGN = "/stacks/controller/menu/operator-callsign"
FIREWALL = "/stacks/controller/menu/firewall-row--configure"
GPS = "/stacks/controller/menu/gps-settings"
WEBSERVER = "/stacks/controller/menu/webserver-row--lhpc-webgui"


def _open(flask_page, path=KISS, **kw):
    page, _posts = flask_page(path=path, installed=("kiss", "meshtastic"), run_posts=True, **kw)
    return page


def _send(page, button):
    """Press a form's button and wait for the page that shows the result."""
    with page.expect_response(lambda r: r.request.method == "POST"):
        page.click(button)
    page.locator(RESULT).first.wait_for()


def _not_saved(page) -> int:
    """The number of changed values the line under the form names."""
    return int(re.search(r"\d+", page.locator(NOTE).inner_text()).group())


def _tab_storage(page) -> str:
    return page.evaluate("() => JSON.stringify(Object.entries(sessionStorage))")


def test_a_refused_save_shows_the_typed_values_again_marked_as_not_saved(flask_page):
    page = _open(flask_page)
    page.fill(RXF, "nonsense")
    page.fill(TXF, "433.900")
    _send(page, SAVE)
    assert page.locator(".depnote-warn.panel-result").count() == 1              # the box refused it
    assert (page.input_value(RXF), page.input_value(TXF)) == ("nonsense", "433.900")
    assert page.locator(".unsaved").count() == 2 and page.locator(TXF + ".unsaved").count() == 1
    note = page.locator(NOTE)
    assert _not_saved(page) == 2 and "Passwords" not in note.inner_text()
    assert note.get_by_role("button", name="Discard changes").count() == 1
    fresh = page.context.new_page()                                             # another tab: the stored values
    fresh.goto(page.url)
    assert (fresh.input_value(RXF), fresh.input_value(TXF)) == ("433.775", "433.775")
    assert fresh.locator(SAVE).count() == 1 and fresh.locator(NOTE).count() == 0


def test_a_save_that_worked_leaves_no_mark_and_no_draft(flask_page):
    page = _open(flask_page, path=CALLSIGN)
    save, field = 'button[value="slot-callsign"]', 'input[name="callsign"]'
    page.fill(field, "DL1ABC")
    _send(page, save)
    page.fill(field, "dl1abc")                                                  # stored in another spelling
    assert _not_saved(page) == 1
    _send(page, save)
    assert page.locator(".depnote-ok").count() >= 1 and page.input_value(field) == "DL1ABC"
    assert page.locator(".unsaved").count() == 0 and page.locator(NOTE).count() == 0
    assert "dl1abc" not in _tab_storage(page)


def test_typed_values_of_every_kind_survive_a_reload_and_a_closed_row(flask_page):
    page = _open(flask_page)
    page.fill(PORT, "8017")
    assert _not_saved(page) == 1                                                # at once, the cursor still in the field
    page.check(VERBOSE)
    page.select_option(LOG, "off")
    page.reload()
    assert page.input_value(PORT) == "8017" and page.is_checked(VERBOSE) and page.input_value(LOG) == "off"
    assert page.locator(".unsaved").count() == 3 and _not_saved(page) == 3
    page.click("#stack-settings-kiss > summary")
    page.click("#stack-settings-kiss > summary")
    assert page.input_value(PORT) == "8017" and page.locator(PORT + ".unsaved").count() == 1
    page.goto(ORIGIN + FIREWALL)                                                # a radio group is one value
    page.check('input[name="mode"][value="compatibility"]')
    page.reload()
    assert page.is_checked('input[name="mode"][value="compatibility"]')
    assert page.locator(".unsaved").count() == 1 and _not_saved(page) == 1


def test_discard_changes_goes_back_to_the_stored_values_for_good(flask_page):
    page = _open(flask_page)
    page.fill(PORT, "8017")
    page.check(VERBOSE)
    page.get_by_role("button", name="Discard changes").click()
    assert page.input_value(PORT) == "8001" and not page.is_checked(VERBOSE)
    assert page.locator(SAVE).count() == 1 and page.locator(".unsaved").count() == 0 and page.locator(NOTE).count() == 0
    page.reload()
    assert page.input_value(PORT) == "8001" and page.locator(SAVE).count() == 1 and page.locator(NOTE).count() == 0


def test_a_value_stored_meanwhile_wins_over_the_typed_one(flask_page):
    page = _open(flask_page)
    page.fill(PORT, "8017")
    page.fill(TXF, "433.900")
    other = page.context.new_page()                                             # the same setting saved elsewhere
    other.goto(page.url)
    other.fill(PORT, "8020")
    _send(other, SAVE)
    page.reload()
    assert page.input_value(PORT) == "8020" and page.locator(PORT + ".unsaved").count() == 0
    assert page.input_value(TXF) == "433.900" and _not_saved(page) == 1


def test_a_choice_stored_meanwhile_wins_over_the_typed_one(flask_page):
    page = _open(flask_page)
    stored = ["a"]                                                              # a made-up form: the console has no group of three

    def form(route):
        buttons = "".join(f'<input type="radio" name="way" value="{v}"{" checked" if v == stored[0] else ""}>' for v in "abc")
        route.fulfill(content_type="text/html", body=f'<form data-keep>{buttons}</form><script src="/static/keep.js"></script>')

    page.route("**/three-choices", form)
    way = "() => new FormData(document.forms[0]).get('way')"
    page.goto(ORIGIN + "/three-choices")
    page.check('input[value="b"]')
    page.reload()
    assert page.evaluate(way) == "b" and page.locator(".unsaved").count() == 1   # still stored: a
    stored[0] = "c"
    page.reload()
    assert page.evaluate(way) == "c" and page.locator(".unsaved").count() == 0


def test_firewall_rows_keep_a_draft_only_while_they_are_the_same_rows(flask_page):
    page = _open(flask_page, path=FIREWALL)                                     # row 0 is the stored SSH rule, row 1 the empty new one
    save = 'button[value="slot-fw-save"]'
    page.fill('input[name="op_name_1"]', "web")
    page.fill('input[name="op_port_1"]', "8080")
    _send(page, save)
    assert page.locator(".depnote-ok").count() >= 1 and page.locator(NOTE).count() == 0
    assert page.input_value('input[name="op_name_1"]') == "web"                 # stored: rows 0 and 1, row 2 is new
    page.fill('input[name="op_name_2"]', "mqtt")
    page.select_option('select[name="op_proto_2"]', "udp")
    page.check('input[name="op_remove_1"]')
    page.reload()
    assert page.input_value('input[name="op_name_2"]') == "mqtt"                # the same rows: the draft is back
    assert not page.is_checked('input[name="op_remove_1"]')                     # a Remove tick never is
    other = page.context.new_page()
    other.goto(page.url)
    other.fill('input[name="op_name_2"]', "dns")
    other.fill('input[name="op_port_2"]', "53")
    _send(other, save)
    page.reload()
    assert page.input_value('input[name="op_name_2"]') == "dns" and page.input_value('input[name="op_name_3"]') == ""
    assert page.input_value('select[name="op_proto_2"]') == "tcp"               # the new row's draft is not put on that rule
    assert page.locator(".unsaved").count() == 0 and page.locator(NOTE).count() == 0


def test_a_tick_that_opens_a_port_is_not_put_back_into_its_closed_group(flask_page):
    page = _open(flask_page, path=FIREWALL)
    allow = page.locator('#fwgrp-configure-stopped input[name^="allow_"]').first
    assert not allow.is_visible() and not allow.is_checked()                    # Stopped stands closed, the port too
    page.click("#fwgrp-configure-stopped > summary")
    allow.check()
    page.click("#fwgrp-configure-stopped > summary")
    page.fill('input[name="op_name_1"]', "web")
    page.fill('input[name="op_port_1"]', "8080")
    page.reload()
    assert page.input_value('input[name="op_name_1"]') == "web" and not allow.is_visible()     # the draft is back
    _send(page, 'button[value="slot-fw-save"]')
    assert page.locator(".depnote-ok").count() >= 1 and page.input_value('input[name="op_port_1"]') == "8080"
    assert allow.count() == 1 and not allow.is_checked()                        # stored: that rule, and no open port
    page.click("#fwgrp-configure-stopped > summary")
    allow.check()
    page.goto(ORIGIN + KISS)
    page.go_back()                                                              # here the browser itself fills forms again
    assert page.input_value('input[name="op_name_1"]') == "web" and not allow.is_checked()


def test_reset_to_defaults_drops_what_was_typed(flask_page):
    page = _open(flask_page)
    page.fill(RXF, "nonsense")
    _send(page, SAVE)
    assert page.input_value(RXF) == "nonsense"                                  # refused: the typed value is back
    _send(page, 'form[action="/stacks/kiss/config/reset"] button')
    assert page.input_value(RXF) == "433.775" and page.locator(SAVE).count() == 1
    assert page.locator(".unsaved").count() == 0 and page.locator(NOTE).count() == 0


def test_a_reset_that_did_not_work_drops_what_was_typed_too(flask_page):
    page = _open(flask_page, path="/stacks/controller/menu/webserver-row--lhpc-webgui")
    names = 'input[name="dns_sans"]'
    page.fill(names, "typed.example")
    assert page.locator(NOTE).count() == 1
    _send(page, 'button[value="slot-ws-reset"]')                                 # refused: without the word "reset"
    assert page.locator(".depnote-ok").count() == 0
    assert page.locator(names).count() == 1 and page.input_value(names) != "typed.example"
    assert page.locator(NOTE).count() == 0
    daemon, freq = "/stacks/daemon/menu/stack-daemon-params-daemon?radio=r1", '[name="dp_FREQ"]'
    page.goto(ORIGIN + daemon)
    page.fill(freq, "433.900")
    page.route("**/stacks/daemon/daemon-params/reset", lambda route: route.fulfill(body="another page"))
    with page.expect_navigation():                                              # a button inside its form; no result page
        page.click('button[formaction="/stacks/daemon/daemon-params/reset"]')
    page.goto(ORIGIN + daemon)
    assert page.locator(freq).count() == 1 and page.input_value(freq) != "433.900"
    assert page.locator(NOTE).count() == 0


def test_a_draft_comes_back_when_the_row_body_is_fetched_later(flask_page):
    page = _open(flask_page)
    page.fill(PORT, "8017")
    page.goto(ORIGIN + "/stacks?radio=r1")                                      # the row is closed: its body is not in the page
    assert page.locator(PORT).count() == 0 and page.locator("#stackrow-kiss").count() == 1
    page.click("#stackrow-kiss > summary")
    page.locator(PORT).wait_for(state="attached")
    assert page.input_value(PORT) == "8017" and page.locator(PORT + ".unsaved").count() == 1


def test_a_key_the_fixed_position_and_a_consent_are_never_kept(flask_page):
    page = _open(flask_page, path="/stacks?open=meshtastic&cfg=meshtastic&radio=r1")
    key, name = 'input[name="f_ssl_key"]', 'input[name="c_node_name"]'
    rendered = page.input_value(key)
    page.fill(key, "/typed/secret-key.pem")
    page.fill(name, "Shack")
    assert _not_saved(page) == 1 and "Passwords" in page.locator(NOTE).inner_text()
    assert page.locator(key + ".unsaved").count() == 0
    page.reload()
    assert page.input_value(name) == "Shack"                                    # the anchor: the draft itself is back
    assert page.input_value(key) == rendered and "secret-key" not in _tab_storage(page)
    page.goto(ORIGIN + KISS)
    page.fill(PORT, "8017")
    page.check('input[name="confirm_ssh_port"]')
    page.reload()
    assert page.input_value(PORT) == "8017" and not page.is_checked('input[name="confirm_ssh_port"]')
    page.goto(ORIGIN + GPS)
    page.select_option('select[name="gps_source"]', "fixed")
    page.fill('input[name="gps_lat"]', "48.137")
    page.reload()
    assert page.input_value('select[name="gps_source"]') == "fixed"
    assert page.input_value('input[name="gps_lat"]') == "" and "48.137" not in _tab_storage(page)


def test_a_form_that_stores_no_setting_is_left_alone(flask_page):
    page = _open(flask_page, path="/hardware/add")
    page.select_option("#hw-setup select[name=hardware]", index=1)
    assert page.locator(".unsaved").count() == 0 and page.locator(NOTE).count() == 0
    assert "lhpc:draft" not in _tab_storage(page)
    page.goto(ORIGIN + KISS)
    page.fill(PORT, "8017")
    assert page.locator(NOTE).count() == 1                                      # a settings form does get the line


def test_without_the_tabs_storage_a_save_still_works(flask_page):
    blocked = "Object.defineProperty(window, 'sessionStorage', { get() { throw new Error('storage blocked'); } });"
    page = _open(flask_page, init_script=blocked)
    page.fill(PORT, "8017")
    assert page.locator(PORT + ".unsaved").count() == 1 and "cannot keep" in page.locator(NOTE).inner_text()
    _send(page, SAVE)
    assert page.locator(".depnote-ok.panel-result").count() == 1 and page.input_value(PORT) == "8017"
    assert page.locator(NOTE).count() == 0


def test_a_full_storage_is_said_and_leaves_no_older_draft(flask_page):
    page = _open(flask_page)
    page.fill(PORT, "8017")
    assert "8017" in _tab_storage(page) and "cannot keep" not in page.locator(NOTE).inner_text()
    page.add_init_script("Storage.prototype.setItem = () => { throw new DOMException('full', 'QuotaExceededError'); };")
    page.reload()                                                               # put back once, then it cannot be stored
    assert page.input_value(PORT) == "8017" and "cannot keep" in page.locator(NOTE).inner_text()
    assert "8017" not in _tab_storage(page)
    page.reload()
    assert page.input_value(PORT) == "8001" and page.locator(NOTE).count() == 0


def test_an_apply_that_restarts_the_web_server_leaves_no_draft_at_this_address(flask_page, monkeypatch):
    """The settings are saved, but the result may come at another address (http in place of https): back at this one, with
    the old settings in force again, their form showed the values of that Apply as not saved."""
    from lhpc.adapters.web import app
    from lhpc.core.services import ActionResult, ControllerService
    monkeypatch.setattr(app, "_defer", lambda delay, fn: None)                  # the restart is still to run
    monkeypatch.setattr(ControllerService, "webserver_configure_apply", lambda self, **kw: ActionResult(
        True, "saved", data={"restart": lambda: ActionResult(True, "applied")}))
    page = _open(flask_page, path=WEBSERVER)
    form = page.locator('form[action="/webserver/configure"]')
    form.locator('[name="scheme"]').select_option("http")
    form.locator('[name="access_mode"]').select_option("no-auth")
    assert _not_saved(page) == 2
    form.get_by_role("button", name="Apply").click()
    page.get_by_text("The web server settings are being applied").wait_for()
    page.goto(ORIGIN + WEBSERVER)                                               # the stored settings are the old ones
    assert form.locator('[name="scheme"]').input_value() == "https" and page.locator(NOTE).count() == 0
    assert "lhpc:draft" not in _tab_storage(page)


def test_apply_beside_one_value_leaves_the_other_typed_values(flask_page):
    rid = "r3"
    direct = {f"/fake/state/loraham/loraconf-{rid}.sock": f"STATUS RADIO=READY ID={rid} BOUND=- TXMODE=DIRECT\n".encode()}
    page, _posts = flask_page(path=f"/stacks/daemon/menu/stack-daemon-params-daemon?radio={rid}", unix_replies=direct,
                              run_posts=True)
    freq = '[name="dp_FREQ"]'
    page.fill(freq, "433.900")
    page.select_option('select[name="dp_TXMODE"]', "DIRECT")
    _send(page, f'button[formaction="/radio/{rid}/set/TXMODE"]')
    assert page.locator(".depnote-ok").count() >= 1                              # the one value was applied
    assert page.input_value(freq) == "433.900" and page.locator(freq + ".unsaved").count() == 1
    _send(page, 'button[formaction="/stacks/daemon/daemon-params/reset"]')       # the Reset inside the form
    assert page.input_value(freq) != "433.900" and page.locator('select[name="dp_TXMODE"]').count() == 1
    assert page.locator(".unsaved").count() == 0 and page.locator(NOTE).count() == 0


def test_every_reset_button_names_a_form_that_keeps_a_draft(flask_page):
    page = _open(flask_page)
    for path in (KISS, FIREWALL, WEBSERVER, "/stacks/daemon/menu/stack-daemon-params-daemon?radio=r1"):
        page.goto(ORIGIN + path)
        resets = page.evaluate("""() => [...document.querySelectorAll('[data-keep-reset]')].map(e => {
            const id = e.getAttribute('data-keep-reset'), f = id ? document.getElementById(id) : e.form;
            return !!f && f.tagName === 'FORM' && f.hasAttribute('data-keep'); })""")
        assert resets and all(resets), path
