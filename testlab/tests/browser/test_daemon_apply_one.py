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


def test_the_pressed_button_alone_says_applying(opened):
    page, _posts, _asked = opened
    got = page.evaluate("""async s => { const b = document.querySelector(s), f = b.form;
        addEventListener('submit', e => { e.preventDefault(); e.stopImmediatePropagation(); });
        b.click(); await new Promise(r => setTimeout(r, 50));
        return [b.textContent, b.disabled, [...f.querySelectorAll('.dpset button')].filter(x => x.textContent !== 'Apply').length]; }""",
                        _apply("SF"))
    assert got == ["Applying…", True, 1], got


def test_enter_in_a_field_sends_nothing(opened):
    page, posts, _asked = opened
    page.locator('input[name="dp_CADWAIT"]').press("Enter")
    page.wait_for_timeout(300)
    assert posts == []


def test_mode_fsk_asks_and_cancel_sends_nothing(opened):
    page, posts, asked = opened
    page.select_option('select[name="dp_MODE"]', "FSK")
    page.click(_apply("MODE"))
    assert len(asked) == 1 and "MODE=FSK" in asked[0] and posts == []
    with page.expect_navigation():
        page.click(_apply("SF"))                                         # another row's Apply sends no MODE: not asked
    assert len(asked) == 1 and [p for p, _b in posts] == [f"/radio/{RID}/set/SF"]


def test_nothing_scrolls_sideways_on_a_phone(opened):
    page, _posts, _asked = opened
    page.set_viewport_size({"width": 360, "height": 800})
    assert page.evaluate("() => document.documentElement.scrollWidth - innerWidth") <= 0


def test_a_save_leaves_the_apply_buttons_as_they_are(opened):
    page, _posts, _asked = opened
    got = page.evaluate("""async () => { const f = document.querySelector('form.dparams-form'); let sent = 0;
        const b = [...f.querySelectorAll('.actrow button')].find(x => x.textContent.startsWith('Save') && !x.disabled);
        addEventListener('submit', e => { sent += 1; e.preventDefault(); e.stopImmediatePropagation(); });
        b.click(); await new Promise(r => setTimeout(r, 50));
        return [sent, [...f.querySelectorAll('button')].filter(x => x.textContent === 'Applying…').length]; }""")
    assert got == [1, 0], got
