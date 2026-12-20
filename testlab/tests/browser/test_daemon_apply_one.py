"""The Apply beside a row of the daemon's "Daemon radio parameters" page, in a real browser: the pressed button says "Applying…",
Enter in a field sends nothing, no sideways scroll at 360 px, and only MODE=FSK asks."""
from __future__ import annotations

import pytest

RID = "r3"
PAGE = f"/stacks/daemon/menu/stack-daemon-params-daemon?radio={RID}"
_READY = {f"/fake/state/loraham/loraconf-{RID}.sock": f"STATUS RADIO=READY ID={RID} BOUND=- TXMODE=MANAGED\n".encode()}


def _apply(name):
    return f'button[formaction="/radio/{RID}/set/{name}"]'


@pytest.fixture
def opened(flask_page):
    page, posts = flask_page(path=PAGE, unix_replies=_READY)
    asked = []
    page.on("dialog", lambda d: (asked.append(d.message), d.dismiss()))
    yield page, posts, asked
    page.context.close()


def test_apply_posts_the_form_to_its_row_with_the_place_of_the_result(opened):
    page, posts, asked = opened
    page.select_option('select[name="dp_TXMODE"]', "DIRECT")
    with page.expect_navigation():
        page.click(_apply("TXMODE"))
    ((path, body),) = posts
    assert path == f"/radio/{RID}/set/TXMODE" and "dp_TXMODE=DIRECT" in body and "_slot=" in body and asked == []


def _hold_submits(page):
    """The page's forms are no longer sent: each submit is counted in `window.sent`."""
    page.evaluate("() => { window.sent = 0; addEventListener('submit', e => { window.sent += 1; e.preventDefault(); }); }")


def test_the_pressed_button_alone_says_applying(opened):
    page, _posts, _asked = opened
    _hold_submits(page)
    page.click(_apply("SF"))
    page.wait_for_function("s => document.querySelector(s).disabled", arg=_apply("SF"))
    rows = page.evaluate("() => [...document.querySelectorAll('.dpset button')].map(b => b.textContent)")
    assert page.locator(_apply("SF")).text_content() == "Applying…" and sorted(set(rows)) == ["Apply", "Applying…"]
    assert rows.count("Applying…") == 1


def test_enter_in_a_field_sends_nothing(opened):
    page, posts, _asked = opened
    _hold_submits(page)
    page.locator('input[name="dp_CADWAIT"]').press("Enter")
    assert page.evaluate("window.sent") == 0
    page.click(_apply("SF"))                                             # the count works
    assert page.evaluate("window.sent") == 1 and posts == []


def test_a_bad_value_in_another_row_does_not_stop_an_apply(opened):
    page, posts, _asked = opened
    page.fill('input[name="dp_CADPOLL"]', "999999")
    with page.expect_navigation():
        page.click(_apply("SF"))
    assert [p for p, _b in posts] == [f"/radio/{RID}/set/SF"]


def test_mode_fsk_asks_and_cancel_sends_nothing(opened):
    page, posts, asked = opened
    page.select_option('select[name="dp_MODE"]', "FSK")
    page.click(_apply("MODE"))
    assert len(asked) == 1 and "MODE=FSK" in asked[0] and "on this radio" in asked[0] and posts == []
    with page.expect_navigation():
        page.click(_apply("SF"))                                         # another row's Apply sends no MODE: not asked
    assert len(asked) == 1 and [p for p, _b in posts] == [f"/radio/{RID}/set/SF"]


def test_on_a_phone_the_apply_is_under_its_field_and_nothing_scrolls_sideways(opened):
    page, _posts, _asked = opened
    page.set_viewport_size({"width": 360, "height": 800})
    field, button = page.locator('input[name="dp_CADWAIT"]').bounding_box(), page.locator(_apply("CADWAIT")).bounding_box()
    assert field and button and button["y"] >= field["y"] + field["height"]
    assert page.evaluate("() => document.documentElement.scrollWidth - innerWidth") <= 0


def test_a_save_leaves_the_apply_buttons_as_they_are(opened):
    page, _posts, _asked = opened
    _hold_submits(page)
    got = page.evaluate("""() => { const f = document.querySelector('form.dparams-form');
        const labels = () => [...f.querySelectorAll('.dpapply')].map(x => x.textContent), before = labels();
        [...f.querySelectorAll('.actrow button')].find(x => x.textContent.startsWith('Save') && !x.disabled).click();
        return [window.sent, before, labels()]; }""")                    # the label changes inside the submit event
    assert got[0] == 1 and "Apply" in got[1] and got[2] == got[1], got
