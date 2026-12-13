"""A wait shows something (the console's rule: a wait over 1 s shows the loading text or a banner): a stack row whose
body is slow to come shows "Loading …" from the open on, until the body lands.

A real Chromium over the console app (`flask_page`): the row body's request is held by a route that does not answer
yet, so the wait lasts as long as the test wants; no clock and no sleep. The held request is then handed on to the
app and the body lands."""
from __future__ import annotations

from playwright.sync_api import expect


def test_a_slow_stack_row_body_shows_loading_until_it_lands(flask_page):
    page, _posts = flask_page(path="/stacks", installed=("kiss",))
    held = []

    def hold(route):                                                        # not answered yet
        held.append(route)
    page.route("**/stacks/kiss/body*", hold)
    page.route("**/__settled__", lambda route: route.fulfill(status=204, body=""))
    row = page.locator("#stackrow-kiss")
    page.click("#stackrow-kiss > summary")
    loading = row.locator(".loading")
    expect(loading).to_be_visible()
    expect(loading).to_have_text("Loading …")
    assert page.evaluate("() => fetch('/__settled__').then(r => r.status)") == 204   # the body's request arrived
    assert len(held) == 1
    held[0].fallback()                                                      # the app answers it now
    expect(loading).to_be_hidden()
    expect(row.locator(".lazy-body")).to_have_count(0)                     # replaced by the body, not by the fallback link
    expect(row).to_contain_text("DIRECT")                                   # the kiss body's own text
