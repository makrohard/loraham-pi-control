"""The groups of the Firewall lists in a real browser: Running is open when the viewer clicks down to the list (the Apps
page's accordions close panels, not groups), and what the viewer opens or closes is remembered, on the Apps page and on
the list's own page (`lhpc:fwgrp-<list>-<group>`, as Home's boxes)."""
import pytest

STATE = "() => Object.fromEntries(['running', 'stopped'].map(g => [g, document.getElementById('fwgrp-policy-' + g).open]))"


def _click(page, *ids):
    for i in ids:
        page.locator(f"#{i} > summary").click()


def test_running_is_open_when_the_viewer_gets_there_by_clicks(flask_page):
    page, _posts = flask_page(path="/stacks")
    _click(page, "controller-row", "firewall-row", "firewall-row--policy")
    assert page.evaluate(STATE) == {"running": True, "stopped": False}
    assert page.locator("#fwgrp-policy-running > summary").is_visible()
    page.context.close()


@pytest.mark.parametrize("path", ["/stacks", "/stacks/controller/menu/firewall-row--policy"])
def test_what_the_viewer_opens_or_closes_is_remembered(flask_page, path):
    page, _posts = flask_page(path=path)
    if path == "/stacks":
        _click(page, "controller-row", "firewall-row", "firewall-row--policy")
    _click(page, "fwgrp-policy-running", "fwgrp-policy-stopped")
    page.wait_for_function("() => localStorage.getItem('lhpc:fwgrp-policy-running') === '0'"
                           " && localStorage.getItem('lhpc:fwgrp-policy-stopped') === '1'")
    page.reload(wait_until="load")
    assert page.evaluate(STATE) == {"running": False, "stopped": True}
    page.context.close()
