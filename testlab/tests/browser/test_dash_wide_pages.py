"""In a real browser: main is wide on Home (well past 1024 px at 2560) and 1024 px on a confirmation page
(Remove radio); the header spans the window on every page, its title (with the box name) and Apps sit at the same x on
both; at 360 px no page scrolls sideways and a box name that does not fit is clipped, not painted."""
from lhpc.core.services import ControllerService

_GEO = """() => { const m = document.querySelector('main.wrap').getBoundingClientRect();
  const x = s => Math.round(document.querySelector(s).getBoundingClientRect().left);
  const seen = s => { const el = document.querySelector(s); if (!el) return false;
                      const r = el.getBoundingClientRect(), e = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
                      return !!e && !!e.closest(s); };
  return {main: Math.round(m.width), header: Math.round(document.querySelector('header .header-wrap').getBoundingClientRect().width),
          home: x('header .home'), apps: x('header .apps-link'), home_seen: seen('header .home'), apps_seen: seen('header .apps-link'),
          name_seen: seen('header .boxname'), scroll: document.documentElement.scrollWidth - document.documentElement.clientWidth}; }"""


def test_wide_main_fixed_header_and_a_narrow_confirmation(flask_page, monkeypatch):
    name = {"v": "lab-box-1"}
    monkeypatch.setattr(ControllerService, "box_name", lambda self: name["v"], raising=False)   # never the host's name
    page, _posts = flask_page(path="/")
    base = "/".join(page.url.split("/")[:3])
    geo = {}
    for width, box in ((2560, "lab-box-1"), (360, "a-box-name-of-forty-characters-for-tests")):
        name["v"] = box
        page.set_viewport_size({"width": width, "height": 1000})
        for path in ("/", "/hardware/remove/r3"):
            page.goto(base + path, wait_until="load")
            geo[width, path] = page.evaluate(_GEO)
    home, conf = geo[2560, "/"], geo[2560, "/hardware/remove/r3"]
    assert home["main"] > 2000 and conf["main"] == 1024, geo
    assert (home["home"], home["apps"]) == (conf["home"], conf["apps"]) and home["header"] == conf["header"] == 2560, geo
    assert home["name_seen"] and conf["name_seen"], geo                      # it fits: painted
    narrow = [g for (w, _p), g in geo.items() if w == 360]
    assert all(g["scroll"] <= 1 and g["home_seen"] and g["apps_seen"] for g in narrow), geo
    assert not any(g["name_seen"] for g in narrow), geo                     # it does not fit: clipped, not painted
    page.context.close()
