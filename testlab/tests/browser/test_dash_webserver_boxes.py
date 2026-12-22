"""In a real browser: the Webserver entries' boxes have the component box look, .45rem apart, the
lines inside have no separator border; phone inset below 480 px; no sideways scroll at 360. The line about a port opens
the Firewall's Configure panel."""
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
    endpoint = {"proto": "tcp", "family": "dual", "addr": "*", "port": 4403, "selected": True, "allow_cidrs": []}
    status = {"installed": True, "config_ok": True, "live_ok": True, "transitional": False, "level": "ok",
              "line": "Firewall: on", "foreign": False,
              "candidate": {"mode": "secure-default", "endpoints": [endpoint], "proxy_ingress": [], "extra_allow": []}}
    with monkeypatch.context() as verified:                # Home's line needs a verified firewall, the panel a whole status
        verified.setattr(ControllerService, "firewall_status", lambda self: status)
        page, _posts = flask_page(path="/", cmdlines={70: ["/opt/meshtasticd", "-c", "meshtasticd.yaml"]},
                                  listeners=[Listener("ipv4", "0.0.0.0", 4403, 1)])
    page.locator("[data-hint=port-open] a:visible").click()
    page.locator("#firewall-row--configure[open] form").first.wait_for(state="visible")
    page.context.close()
