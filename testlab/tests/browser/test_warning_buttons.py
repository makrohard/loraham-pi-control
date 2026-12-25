"""The yellow of a warning button (`.warnbtn`), in a real browser: an action form (`form.act`) has a colour of its own for its
buttons, and only the rendered page shows which of the two wins."""
from __future__ import annotations

import pytest

from lhpc.core.services import ControllerService

_LOOK = "b => { const s = getComputedStyle(b); return [s.backgroundColor, s.color, s.borderTopColor, s.fontWeight]; }"


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_a_warning_button_in_an_action_form_keeps_its_yellow(flask_page, monkeypatch, theme):
    monkeypatch.setattr(ControllerService, "power_supported", lambda self, kind=None: True)
    page, _posts = flask_page(path="/", run_posts=True, context_options={"color_scheme": theme})
    with page.expect_navigation():
        page.locator('form[action="/power/reboot"] button').evaluate("b => b.form.requestSubmit(b)")
    # beside it: a warning button in no form, and an ordinary button of an action form
    page.evaluate("""() => document.querySelector('main').insertAdjacentHTML('beforeend',
        '<button id="alone" class="warnbtn">a</button><form class="act"><button id="plain" type="button">b</button></form>')""")
    asked = page.locator("form.act button.warnbtn")
    alone, plain = page.locator("#alone"), page.locator("#plain")
    assert "reboot" in asked.inner_text() and page.evaluate("document.documentElement.dataset.theme") == theme

    assert asked.evaluate(_LOOK) == alone.evaluate(_LOOK) != plain.evaluate(_LOOK)
    colours = []
    for button in (asked, alone, plain):
        button.hover()
        colours.append(button.evaluate(_LOOK)[:2])
    assert colours[0] == colours[1] != colours[2]
    asked.evaluate("b => { b.disabled = true; }")                      # as while its form is busy
    page.mouse.move(0, 0)
    assert asked.evaluate(_LOOK) == alone.evaluate(_LOOK)
