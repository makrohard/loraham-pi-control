"""The Hardware pages in a real browser: what they look like and do (computed styles, boxes, the request a click
sends), where a template read cannot tell. The radio detail page runs on the `flask_page` fixture (a USB radio with
two ports to choose, which the lab cannot set up)."""
from __future__ import annotations

import itertools


def _style(page, selector, *props):
    return page.eval_on_selector(selector, "(el, ps) => { const s = getComputedStyle(el); return ps.map(p => s[p]); }",
                                 list(props))


def test_add_hardware_is_a_button_link_that_opens_add_hardware(page):
    # A10: the link has a button's frame (border, padding, hover background) and still opens Add Hardware.
    page.goto(page.lab_base + "/hardware", wait_until="load")
    border, pad, margin, bg = _style(page, "#hw-add", "borderTopWidth", "paddingLeft", "marginLeft", "backgroundColor")
    assert border == "1px" and float(pad.rstrip("px")) > 0 and margin == "0px"
    page.hover("#hw-add")
    assert _style(page, "#hw-add", "backgroundColor")[0] != bg
    page.click("#hw-add")
    page.wait_for_url("**/hardware/add")



def test_a_long_usb_serial_wraps_inside_its_radio_block_on_a_phone(flask_page, set_radios):
    # An unbroken 40-character serial stays inside its cell at 390 px (wrapped, not cut off or sticking out), and the
    # page does not scroll sideways.
    from lhpc.core import radios
    serial = "0123456789ABCDEFGHIJ0123456789ABCDEFGHIJ"
    page, _posts = flask_page(path="/hardware")
    page.set_viewport_size({"width": 390, "height": 844})
    set_radios(page, (radios.Radio("r1", "low", "loraham", "433"),
                      radios.Radio("r3", "mstick", "meshstick-1262", "868", usb_serial=serial)))
    assert serial in page.text_content("#hw-list tr[data-rid='r3']")
    assert page.evaluate("() => { const c = document.querySelector(\"#hw-list tr[data-rid='r3'] td:nth-child(4)\");"
                         " return c.scrollWidth - c.clientWidth; }") <= 1
    assert page.evaluate("() => document.documentElement.scrollWidth - document.documentElement.clientWidth") <= 1


def test_re_bind_on_the_action_row_still_sends_its_form(flask_page, monkeypatch):
    # A19, G1 BLOCKING 1: the moved Re-bind submits ITS form: the chosen port, the radio and the token reach /hardware/bind.
    from urllib.parse import parse_qs
    page, posts = flask_page()
    page.check("#hw-rebind input[name=port][value='1-2']")
    with page.expect_navigation(wait_until="load"):           # the posted form's page, not the one already loaded
        page.click(".acts button:has-text('Re-bind')")
    assert [p for p, _ in posts] == ["/hardware/bind"]
    form = parse_qs(posts[0][1])
    assert form["rid"] == ["r3"] and form["port"] == ["1-2"] and form["_csrf"][0]
    page.context.close()


def test_without_ports_to_choose_there_is_no_re_bind(flask_page, monkeypatch):
    page, _posts = flask_page(choices=False)
    assert page.locator("text=Re-bind").count() == 0 and page.locator(".acts button:has-text('Detect')").count() == 1
    page.context.close()


def test_the_actions_share_one_row_that_wraps_on_a_phone(flask_page, monkeypatch):
    page, _posts = flask_page()
    boxes = page.eval_on_selector_all(".acts > *", "els => els.map(e => { const b = e.getBoundingClientRect(); "
                                      "return [b.top, b.height, getComputedStyle(e).marginLeft, b.left, b.right]; })")
    assert len(boxes) == 3 and all(b[2] == "0px" for b in boxes)                    # Re-bind, Detect form, Remove
    assert all(nxt[3] - prev[4] >= 4 for prev, nxt in itertools.pairwise(boxes)), boxes  # spaced, never touching
    assert max(b[0] for b in boxes) - min(b[0] for b in boxes) <= 1, boxes          # their tops level
    centres = {round(b[0] + b[1] / 2) for b in boxes}
    assert max(centres) - min(centres) <= 2                                         # one row at 1280 px
    page.set_viewport_size({"width": 360, "height": 800})
    width = page.evaluate("document.documentElement.scrollWidth")
    assert width <= 360                                                             # wraps, no sideways scroll
    page.context.close()


def _ratio(rgb_a, rgb_b):
    def lum(rgb):
        out = []
        for v in [int(x) / 255 for x in rgb.replace("rgba(", "").replace("rgb(", "").rstrip(")").split(",")[:3]]:
            out.append(v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4)
        return 0.2126 * out[0] + 0.7152 * out[1] + 0.0722 * out[2]
    a, b = sorted((lum(rgb_a), lum(rgb_b)), reverse=True)
    return (a + 0.05) / (b + 0.05)


def test_remove_is_red_and_legible_in_both_themes(flask_page, monkeypatch):
    # A19 (his "remove botton danger color"), G1 NOTE 4: red text and border; the hover is tinted; >= 4.5:1 each.
    page, _posts = flask_page()
    for theme in ("light", "dark"):
        page.evaluate("t => document.documentElement.setAttribute('data-theme', t)", theme)
        page.mouse.move(0, 0)
        bad = page.evaluate("getComputedStyle(document.documentElement).getPropertyValue('--bad').trim()")
        colour, border, bg = _style(page, "a.button.danger", "color", "borderTopColor", "backgroundColor")
        surface = page.evaluate("getComputedStyle(document.querySelector('.card')).backgroundColor")
        assert colour == border and bad, (theme, colour, border)
        assert _ratio(colour, surface) >= 4.5, (theme, colour, surface)
        page.hover("a.button.danger")
        colour_h, bg_h = _style(page, "a.button.danger", "color", "backgroundColor")
        assert bg_h != bg and _ratio(colour_h, bg_h) >= 4.5, (theme, colour_h, bg_h)
    page.context.close()


def test_a_blocked_remove_looks_disabled(flask_page, monkeypatch):
    # G1-RE NOTE B: the disabled Remove is told from an enabled control: no pointer, faded, no hover change.
    page, _posts = flask_page(activity=True)
    sel = "button.danger[disabled]"
    cursor, opacity, bg = _style(page, sel, "cursor", "opacity", "backgroundColor")
    assert cursor == "not-allowed" and float(opacity) < 1
    page.hover(sel, force=True)
    assert _style(page, sel, "backgroundColor")[0] == bg
    page.context.close()


def test_the_radios_line_sits_between_the_breadcrumb_and_the_card(flask_page):
    # F5: "‹ The radios" is the line under the crumbline, above the card, on the radio page and on Add Hardware.
    page, _posts = flask_page()
    for card in ("#hardware-radio", "#hardware-add"):
        if card == "#hardware-add":
            page.goto("http://127.0.0.1:9/hardware/add", wait_until="load")
        crumb, bar, box = (page.locator(s).first.bounding_box() for s in (".crumbline", "p.pagebar", card))
        assert page.text_content("p.pagebar").strip() == "‹ The radios"
        assert crumb["y"] + crumb["height"] <= bar["y"] and bar["y"] + bar["height"] <= box["y"], (card, crumb, bar, box)
    page.context.close()


SWITCH = "#hw-list tr[data-rid='r1'] td.act button"
# Counts the submits and keeps each on the page, as a POST whose answer does not come (window comes after confirm.js).
HOLD = "() => { window.sent = 0; window.addEventListener('submit', e => { window.sent += 1; e.preventDefault(); }); }"


def _click_disable(page):
    assert page.inner_text(SWITCH) == "Disable"
    page.click(SWITCH)
    page.wait_for_function("s => document.querySelector(s).disabled", arg=SWITCH)


def test_a_switched_radio_shows_that_it_works_and_takes_no_second_click(flask_page):
    page, posts = flask_page(path="/hardware")
    page.evaluate(HOLD)
    _click_disable(page)
    assert page.inner_text(SWITCH) == "Disabling…"
    page.evaluate("s => document.querySelector(s).click()", SWITCH)
    assert page.evaluate("() => window.sent") == 1
    page.reload()                                                             # without the hold: the POST itself
    page.click(SWITCH)
    page.wait_for_function("() => document.body.textContent === 'posted'")
    assert [path for path, _data in posts] == ["/hardware/enabled"]
    assert "enabled=off" in posts[0][1] and "_slot=slot-hw-r1" in posts[0][1]


def test_back_to_a_busy_page_loads_it_again(flask_page):
    # Playwright cannot follow a page restored by Back, so its event is sent by hand; a page with no busy form
    # stays, and a busy one stays on the pageshow of an ordinary load.
    page, _posts = flask_page(path="/hardware")
    pageshow = "p => { window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted: p})); }"
    page.evaluate(HOLD)
    page.evaluate(pageshow, True)
    _click_disable(page)                                                      # the same page: the hold still works
    assert page.evaluate("() => window.sent") == 1
    loads = []
    page.on("request", lambda r: loads.append(r.url) if r.is_navigation_request() else None)
    page.evaluate(pageshow, False)
    page.evaluate("() => fetch('/api/tasks').then(r => r.status)")            # a reload would have been requested before it
    assert loads == [] and page.inner_text(SWITCH) == "Disabling…"
    page.evaluate(pageshow, True)
    page.wait_for_function("s => window.sent === undefined && document.querySelector(s)?.textContent === 'Disable'",
                           arg=SWITCH)
    assert page.is_enabled(SWITCH)
