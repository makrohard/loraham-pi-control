"""The "Use <port>" button of a refused port on a page that is open to the network, in a real browser: it fills the form
and goes to the Confirm field; nothing is sent before the operator presses Apply."""
from __future__ import annotations

import os

from lhpc.core import webserver
from lhpc.core.probes.backends import Listener

PANEL = "/stacks/meshcom/menu/stack-webserver-meshcom@r1--settings"
FORM = "form[action='/stacks/meshcom/webserver']"


def test_the_button_puts_the_free_port_into_the_form_and_goes_to_confirm(flask_page, monkeypatch):
    monkeypatch.setattr(webserver, "nginx_installed", lambda system: True)
    page, posts = flask_page(path=PANEL, run_posts=True, installed=("meshcom",), listeners=(
        Listener("ipv4", "127.0.0.1", 9000, 7, uid=os.getuid() + 1),))
    page.select_option(f"{FORM} select[name=mode]", "lan")
    for name, value in (("port", "9000"), ("cidrs", "192.168.1.0/24"), ("confirm_phrase", "enable-remote")):
        page.fill(f"{FORM} [name={name}]", value)
    page.click(f"{FORM} button:text-is('Apply')")
    page.wait_for_selector("button:text-is('Use 9001')")              # shown by banners.js
    # the answer's address names a section: the browser's jump to it takes the focus away, so click once that is over
    page.wait_for_load_state("load")
    page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
    page.click("button:text-is('Use 9001')")
    form = page.locator(FORM)
    assert form.locator("[name=port]").input_value() == "9001"
    assert form.locator("[name=mode]").input_value() == "lan" and form.locator("[name=cidrs]").input_value() == "192.168.1.0/24"
    assert page.evaluate("() => document.activeElement.name") == "confirm_phrase"
    assert form.locator("[name=confirm_phrase]").input_value() == "" and len(posts) == 1        # the first Apply's
    page.context.close()
