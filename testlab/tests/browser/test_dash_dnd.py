"""Home's cards move in a real browser: dragged by their header (mouse after a few pixels, touch after a hold, a quick
swipe still scrolls), by keyboard through each card's Move button, into any order and rows; the layout is kept per
browser and re-applied on load, a broken or outdated one is repaired, "Reset layout" restores the server's order.
The default runtime has radios r1 and r3: rows [radio-r1, radio-r3], [card-ws, card-sys]."""
import json

KEY = "lhpc:dash-layout"
DEFAULT = [["radio-r1", "radio-r3"], ["card-ws", "card-sys"]]
_ROWS = """() => [...document.querySelectorAll('#dashcards > .dash-sec')]
  .map(r => [...r.children].filter(c => c.dataset.card).map(c => c.dataset.card)).filter(r => r.length)"""
_ALL = """() => [...document.querySelectorAll('#dashcards > .dash-sec')]
  .map(r => [...r.children].map(c => c.dataset.card || c.id))"""      # every row with every element, #radio-none too
_TALL = {"viewport": {"width": 1600, "height": 4000}, "reduced_motion": "reduce"}


def _rows(page):
    return page.evaluate(_ROWS)


def _all(page):
    return page.evaluate(_ALL)


def _stored(page):
    raw = page.evaluate(f"() => localStorage.getItem('{KEY}')")
    return json.loads(raw) if raw else None


def _head(page, card):
    return page.locator(f"[data-card='{card}'] > details > summary").bounding_box()


def _box(page, sel):
    return page.locator(sel).bounding_box()


def _drag(page, start, target):
    """A mouse drag from `start` (a viewport point) to `target(page)` in small steps, as a hand moves. The cards make
    room while the pointer travels, so the target is aimed at again from the page as it is now until it holds still."""
    page.mouse.move(*start)
    page.mouse.down()
    page.mouse.move(start[0] + 10, start[1] + 10, steps=3)
    for _ in range(4):
        page.mouse.move(*target(page), steps=8)
    page.mouse.up()


def _mid(b):
    return b["x"] + b["width"] / 2, b["y"] + b["height"] / 2


def _after(card):
    """Aims at the right half of `card` (a card id, or an element's `#id`): a card dropped there goes after it."""
    def aim(page):
        b = _box(page, card if card.startswith("#") else f"[data-card='{card}']")
        return b["x"] + b["width"] - 10, b["y"] + min(b["height"] / 2, 40)
    return aim


def _before(card):
    """Aims at the left edge of `card`: a card dropped there goes before it."""
    def aim(page):
        b = _box(page, f"[data-card='{card}']")
        return b["x"] + 20, b["y"] + 20
    return aim


def _line_above_first_row(page):
    """Aims at the line above the first row: a card dropped there gets a new first row (unless a fixed card opens it)."""
    b = page.locator("#dashcards > .dash-sec").first.bounding_box()
    return 300, b["y"] - 6


def _line_below_last_row(page):
    """Aims at the line below the last row: a card dropped there gets a new row."""
    y = page.evaluate("() => [...document.querySelectorAll('#dashcards > .dash-sec')].pop().getBoundingClientRect().bottom")
    return 300, y - 9


def test_a_dragged_header_moves_its_card_and_the_layout_is_kept(flask_page):
    page, _posts = flask_page(path="/", context_options=_TALL)
    assert _rows(page) == DEFAULT and _stored(page) is None
    _drag(page, _mid(_head(page, "card-ws")), _after("radio-r3"))
    assert _rows(page) == [["radio-r1", "radio-r3", "card-ws"], ["card-sys"]]
    assert _stored(page) == _rows(page)
    page.reload(wait_until="load")
    assert _rows(page) == [["radio-r1", "radio-r3", "card-ws"], ["card-sys"]]
    page.context.close()


def test_a_line_between_rows_makes_a_new_row_and_an_emptied_row_goes(flask_page):
    page, _posts = flask_page(path="/", context_options=_TALL)
    _drag(page, _mid(_head(page, "card-sys")), _line_below_last_row)
    assert _rows(page) == [["radio-r1", "radio-r3"], ["card-ws"], ["card-sys"]]
    _drag(page, _mid(_head(page, "card-sys")), _after("card-ws"))
    assert _rows(page) == DEFAULT and page.locator("#dashcards > .dash-sec").count() == 2
    _drag(page, _mid(_head(page, "radio-r1")), _line_above_first_row)     # the first card of row 1 above it
    assert _rows(page) == [["radio-r1"], ["radio-r3"], ["card-ws", "card-sys"]]
    _drag(page, _mid(_head(page, "radio-r3")), _line_above_first_row)
    assert _rows(page) == [["radio-r3"], ["radio-r1"], ["card-ws", "card-sys"]]
    page.context.close()


def test_the_no_radio_card_stays_first_and_keeps_its_row(flask_page, set_radios):
    page, _posts = flask_page(path="/", context_options=_TALL)
    set_radios(page, ())
    first = "#dashcards > .dash-sec:first-child > :first-child"
    assert page.locator(first).get_attribute("id") == "radio-none" and _rows(page) == [["card-ws", "card-sys"]]
    assert page.locator("#radio-none .dnd-move").count() == 0
    _drag(page, _mid(_head(page, "card-ws")), _after("#radio-none"))
    assert _rows(page) == [["card-ws"], ["card-sys"]] and page.locator(first).get_attribute("id") == "radio-none"
    _drag(page, _mid(_head(page, "card-ws")), _before("card-sys"))
    assert _rows(page) == [["card-ws", "card-sys"]]
    assert page.locator(first).get_attribute("id") == "radio-none"          # its row stays while it holds the card
    assert _stored(page) == [[], ["card-ws", "card-sys"]]                  # and is kept, with no card in it
    page.reload(wait_until="load")
    assert _all(page) == [["radio-none"], ["card-ws", "card-sys"]]
    _drag(page, _mid(_head(page, "card-sys")), _line_above_first_row)      # no new row above it: into row 1
    assert _rows(page) == [["card-sys"], ["card-ws"]] and page.locator(first).get_attribute("id") == "radio-none"
    page.locator("[data-card='card-sys'] .dnd-move").focus()
    for key in (" ", "ArrowUp", "ArrowUp", " "):                           # nor by keyboard
        page.keyboard.press(key)
    assert _rows(page) == [["card-sys"], ["card-ws"]] and page.locator(first).get_attribute("id") == "radio-none"
    page.context.close()


def test_a_click_folds_a_card_a_drag_does_not_and_an_inner_header_is_no_handle(flask_page):
    page, _posts = flask_page(path="/", context_options=_TALL,          # r3's daemon answers: its card has the Monitor
                              unix_replies={"/fake/state/loraham/loraconf-r3.sock": b"STATUS RADIO=READY ID=r3 BOUND=- TXMODE=MANAGED\n"})
    is_open = "id => document.getElementById(id).open"
    page.locator("[data-card='radio-r1'] > details > summary").click()
    assert page.evaluate(is_open, "radiobox-r1") is False                  # a plain click still folds
    page.locator("[data-card='radio-r1'] > details > summary").click()
    assert page.evaluate(is_open, "radiobox-r1") is True
    _drag(page, _mid(_head(page, "radio-r1")), _after("radio-r3"))
    assert _rows(page)[0] == ["radio-r3", "radio-r1"] and page.evaluate(is_open, "radiobox-r1") is True
    home = _mid(_head(page, "radio-r1"))                                    # a drag dropped back on its own header
    _drag(page, home, lambda _page: home)
    assert _rows(page)[0] == ["radio-r3", "radio-r1"] and page.evaluate(is_open, "radiobox-r1") is True
    _drag(page, _mid(_box(page, "#monitor-r3 > summary")), _after("card-sys"))
    assert _rows(page) == [["radio-r3", "radio-r1"], ["card-ws", "card-sys"]]   # the Monitor's header moves nothing
    page.context.close()


def test_on_a_phone_a_hold_drags_and_a_swipe_scrolls(flask_page):
    # native touch input (CDP touch events, Chromium's own touch handling and scrolling); the page's clock is paused,
    # so the 450 ms hold fires only through run_for, never inside a swipe
    page, _posts = flask_page(path="/", clock=True, context_options={
        "has_touch": True, "is_mobile": True, "viewport": {"width": 390, "height": 700}, "reduced_motion": "reduce"})
    page.clock.pause_at(page.evaluate("Date.now()") + 100)
    cdp = page.context.new_cdp_session(page)
    at = {}

    def touch(kind, x=None, y=None):
        cdp.send("Input.dispatchTouchEvent", {"type": kind, "touchPoints": [] if x is None else [{"x": x, "y": y}]})
        if x is not None:
            at.update(x=x, y=y)

    def slide(target, steps=6):
        x0, y0 = at["x"], at["y"]
        tx, ty = target
        for s in range(1, steps + 1):
            touch("touchMove", x0 + (tx - x0) * s / steps, y0 + (ty - y0) * s / steps)
    page.evaluate("() => document.querySelectorAll('details.radiobox').forEach(d => d.open = false)")   # short cards
    page.locator("[data-card='card-sys'] > details > summary").scroll_into_view_if_needed()   # a touch lands on screen
    touch("touchStart", *_mid(_head(page, "card-sys")))
    page.clock.run_for(450)                                                 # held: the drag starts
    for _ in range(4):
        slide(_after("radio-r3")(page))
    touch("touchEnd")
    assert _rows(page) == [["radio-r1", "radio-r3", "card-sys"], ["card-ws"]] and _stored(page) == _rows(page)
    page.evaluate("() => { document.querySelectorAll('details.radiobox').forEach(d => d.open = true); scrollTo(0, 0); }")
    x, y = _mid(_head(page, "radio-r1"))                                   # now a tall page, its top on screen
    touch("touchStart", x, y)                                               # a quick swipe up from a header
    slide((x, 1), steps=11)
    touch("touchEnd")
    page.wait_for_function("() => document.scrollingElement.scrollTop > 0")
    assert _rows(page) == [["radio-r1", "radio-r3", "card-sys"], ["card-ws"]]   # it moved no card
    page.context.close()


def _tab_to(page, sel):
    for _ in range(300):
        page.keyboard.press("Tab")
        if page.evaluate("s => document.activeElement === document.querySelector(s)", sel):
            return
    raise AssertionError(f"Tab never reached {sel}")


def test_the_move_button_moves_a_card_by_keyboard(flask_page):
    page, _posts = flask_page(path="/", context_options=_TALL)
    move, is_open = "[data-card='radio-r3'] .dnd-move", "id => document.getElementById(id).open"
    assert page.locator(move).count() == 1 and _box(page, move)["width"] <= 1   # there, unseen until focused
    _tab_to(page, move)
    name = page.locator("[data-card='radio-r3'] > details > summary h2").inner_text().strip()
    assert _box(page, move)["width"] > 1 and page.locator(move).get_attribute("aria-label") == f"Move {name}"
    page.keyboard.press("Enter")
    page.keyboard.press("ArrowDown")
    page.keyboard.press("Enter")
    assert _rows(page) == [["radio-r1"], ["card-ws", "radio-r3", "card-sys"]] and _stored(page) == _rows(page)
    assert page.evaluate(is_open, "radiobox-r3") is True                    # its keys never fold the card
    page.keyboard.press(" ")
    page.keyboard.press("ArrowUp")
    page.keyboard.press("Escape")
    assert _rows(page) == [["radio-r1"], ["card-ws", "radio-r3", "card-sys"]]   # Escape: back where it was
    assert _stored(page) == _rows(page) and page.evaluate(is_open, "radiobox-r3") is True
    for key in (" ", "ArrowUp", "Tab"):                                     # Tab leaves the button: dropped there
        page.keyboard.press(key)
    assert _rows(page) == DEFAULT and _stored(page) == DEFAULT
    page.locator(move).focus()
    page.keyboard.press(" ")
    page.keyboard.press("ArrowDown")
    page.locator("h2.here").click()                                         # a press elsewhere: dropped there too
    assert _rows(page) == [["radio-r1"], ["card-ws", "radio-r3", "card-sys"]] and _stored(page) == _rows(page)
    sys_move = "[data-card='card-sys'] .dnd-move"
    assert page.evaluate(is_open, "sysbox") is False                        # System is folded by default
    _tab_to(page, sys_move)
    page.keyboard.press(" ")
    page.keyboard.press("ArrowUp")
    page.keyboard.press(" ")
    assert _rows(page)[0] == ["radio-r1", "card-sys"] and page.evaluate(is_open, "sysbox") is False
    page.context.close()


def test_a_broken_or_outdated_layout_is_repaired(flask_page):
    page, _posts = flask_page(path="/", context_options=_TALL)
    for saved, want in (("not json{", DEFAULT),
                        (json.dumps([["card-sys", "nope", "card-sys"], [], ["radio-r3"]]),
                         [["radio-r1", "card-sys"], ["radio-r3"], ["card-ws"]]),
                        (json.dumps([["card-ws", "card-sys"], ["radio-r1"]]),       # r3 is new to this layout
                         [["radio-r3", "card-ws", "card-sys"], ["radio-r1"]]),
                        (json.dumps([["card-sys"], ["card-ws"]]),                   # both radios are, in the server's order
                         [["radio-r1", "radio-r3", "card-sys"], ["card-ws"]]),
                        (json.dumps([]), DEFAULT),
                        (json.dumps([[], ["card-ws", "card-sys"]]), DEFAULT)):  # kept with the no-radio card, now gone
        page.evaluate("([k, v]) => localStorage.setItem(k, v)", [KEY, saved])
        page.reload(wait_until="load")
        assert _rows(page) == want, saved
    page.context.close()


def test_reset_layout_restores_the_servers_order(flask_page, set_radios):
    page, _posts = flask_page(path="/", context_options=_TALL)
    page.evaluate("([k, v]) => localStorage.setItem(k, v)", [KEY, json.dumps([["card-sys", "radio-r3"], ["card-ws", "radio-r1"]])])
    page.reload(wait_until="load")
    assert _rows(page) == [["card-sys", "radio-r3"], ["card-ws", "radio-r1"]]
    page.get_by_role("button", name="Reset layout").click()
    assert _rows(page) == DEFAULT and _stored(page) is None
    page.evaluate("([k, v]) => localStorage.setItem(k, v)", [KEY, json.dumps([["card-sys"], ["card-ws"]])])
    set_radios(page, ())                                                    # the no-radio page: its card keeps its row
    assert _all(page) == [["radio-none", "card-sys"], ["card-ws"]]
    page.get_by_role("button", name="Reset layout").click()
    assert _all(page) == [["radio-none"], ["card-ws", "card-sys"]] and _stored(page) is None
    page.context.close()
