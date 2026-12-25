"""In a real browser: the Webserver entries' boxes have the component box look, .45rem apart, the
lines inside have no separator border; phone inset below 480 px; no sideways scroll at 360. The line about a port opens
the Firewall's Configure panel. The box's word shows and hides those lines and leaves the box as it is; what the viewer
opens or closes of the groups Running and Stopped is remembered."""
import pytest

from lhpc.core.probes.backends import Listener
from lhpc.core.services import ControllerService

_STYLE = """() => { const cs = e => getComputedStyle(e), root = parseFloat(cs(document.documentElement).fontSize);
  const g = [...document.querySelectorAll('#wsbox .wsgroup')];
  return {root, gap: cs(document.querySelector('#wsbox > .body')).rowGap,
          boxes: g.map(e => [cs(e).borderTopWidth, cs(e).borderTopLeftRadius, cs(e).paddingTop, cs(e).paddingLeft]),
          lines: [...document.querySelectorAll('#wsbox .wsgroup .wsline')].map(l => cs(l).borderBottomWidth),
          scroll: document.documentElement.scrollWidth - innerWidth}; }"""


def _px(rem, root):
    return f"{round(rem * root, 2):g}px"


def test_the_webserver_boxes(flask_page):
    page, _posts = flask_page(path="/")
    page.locator("#wsbox > summary").click()
    page.set_viewport_size({"width": 1600, "height": 1000})
    s = page.evaluate(_STYLE)
    assert len(s["boxes"]) >= 2 and s["gap"] == _px(.45, s["root"]) and set(s["lines"]) == {"0px"}, s
    assert all(b == ["1px", "6px", _px(.45, s["root"]), _px(.6, s["root"])] for b in s["boxes"]), s
    page.set_viewport_size({"width": 360, "height": 900})
    s = page.evaluate(_STYLE)
    assert all(b[2:] == [_px(.3, s["root"]), _px(.35, s["root"])] for b in s["boxes"]) and s["scroll"] <= 0, s
    page.context.close()


def test_the_line_about_an_open_port_opens_the_firewalls_configure(flask_page, monkeypatch):
    endpoint = {"id": "meshtastic.tcp-4403", "proto": "tcp", "family": "dual", "addr": "*", "port": 4403, "selected": True,
                "allow_cidrs": []}
    status = {"installed": True, "config_ok": True, "live_ok": True, "transitional": False, "level": "ok",
              "line": "Firewall: on", "foreign": False,
              "candidate": {"mode": "secure-default", "endpoints": [endpoint], "proxy_ingress": [], "extra_allow": []}}
    with monkeypatch.context() as verified:                # Home's line needs a verified firewall, the panel a whole status
        verified.setattr(ControllerService, "firewall_status", lambda self: status)
        page, _posts = flask_page(path="/", cmdlines={70: ["/opt/meshtasticd", "-c", "meshtasticd.yaml"]},
                                  listeners=[Listener("ipv4", "0.0.0.0", 4403, 1)])
    page.locator("#wsbox button.hintpill").click()
    page.locator("[data-hint=port-open] a:visible").click()
    page.locator("#firewall-row--configure[open] form").first.wait_for(state="visible")
    page.context.close()


def test_the_word_shows_and_hides_its_reasons_and_the_groups_are_remembered(flask_page):
    page, _posts = flask_page(path="/", listeners=[Listener("ipv4", "0.0.0.0", 8001, 1)])      # KISS, not started
    pill, lines, fold = page.locator("#wsbox button.hintpill"), page.locator(".wsbox .wshint-link:visible"), "wsbox.open"
    for box_open in (False, True):
        assert page.evaluate(fold) is box_open and lines.count() == 0
        pill.hover()
        assert page.locator(".hintpop").is_visible()
        assert page.locator(".hintpop").evaluate("""e => { const r = e.getBoundingClientRect();
            return e.contains(document.elementFromPoint(r.x + 9, r.bottom - 4)); }""")          # down to its last line
        for shown in (True, False):                                      # by mouse, then by keyboard
            pill.click() if shown else pill.press("Enter")
            assert (lines.count() > 0, pill.get_attribute("aria-expanded")) == (shown, str(shown).lower())
            assert page.evaluate(fold) is box_open
        if not box_open:
            page.locator("#wsbox h2").click()
    state = "() => [...document.querySelectorAll('details.wsgrp')].map(g => [g.id, g.open])"
    assert page.evaluate(state) == [["wsgrp-running", True], ["wsgrp-stopped", False]]
    assert page.locator("#wsgrp-stopped .folded").is_visible()
    for group in ("running", "stopped"):
        page.locator(f"#wsgrp-{group} > summary").click(position={"x": 5, "y": 5})
    page.wait_for_function("() => localStorage.getItem('lhpc:wsgrp-running') === '0'"
                           " && localStorage.getItem('lhpc:wsgrp-stopped') === '1'")
    page.reload(wait_until="load")
    assert page.evaluate(state) == [["wsgrp-running", False], ["wsgrp-stopped", True]]
    assert page.locator("#wsgrp-stopped > summary .pill-bad").is_visible()          # an open Stopped keeps its red
    page.locator("#wsgrp-running > summary").click(position={"x": 5, "y": 5})
    assert not page.locator("#wsgrp-running .folded:visible").count()
    page.context.close()


@pytest.mark.parametrize("level", ["bad", "warn"])
def test_the_word_keeps_its_colour_under_the_mouse(flask_page, level):
    page, _posts = flask_page(path="/", listeners=[Listener("ipv4", "0.0.0.0", 8001, 1)])
    pill, colours = page.locator("#wsbox button.hintpill"), "e => [getComputedStyle(e).backgroundColor, getComputedStyle(e).color]"
    pill.evaluate("(e, level) => { e.className = 'pill hintpill pill-' + level; e.style.transition = 'none'; }", level)
    page.mouse.move(0, 0)
    rest = pill.evaluate(colours)
    pill.hover()
    assert pill.evaluate(colours) == rest
    page.context.close()
