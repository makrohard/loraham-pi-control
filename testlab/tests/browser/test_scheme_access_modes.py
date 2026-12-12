"""A Web proxy's Scheme and Access mode in a real browser: with Scheme = http only `no-auth` stays offered (a client
certificate needs TLS; schemeauth.js greys the other modes out, the server refuses the pair at Save anyway). It holds
for a stack row rendered with its page and for one whose body arrives on a click (lhpc:bodyloaded).

A real Chromium over the console app (`flask_page`), MeshCore installed."""
from __future__ import annotations

SID = "meshcore"
ROW = f"#stackrow-{SID}"

# Open every fold of the row, set the Scheme, report the Access-mode options that are disabled after it.
_SET_SCHEME = """([sid, scheme]) => {
  const row = document.getElementById('stackrow-' + sid);
  row.querySelectorAll('details').forEach(d => { d.open = true; });
  const sel = row.querySelector('select.schemesel');
  sel.value = scheme;
  sel.dispatchEvent(new Event('change', {bubbles: true}));
  const auth = document.getElementById(sel.dataset.authsel);
  return {modes: [...auth.options].map(o => o.value),
          disabled: [...auth.options].filter(o => o.disabled).map(o => o.value)};
}"""


def _check_coupling(page):
    https = page.evaluate(_SET_SCHEME, [SID, "https"])
    assert https["disabled"] == [], https                                  # https: every access mode is offered
    http = page.evaluate(_SET_SCHEME, [SID, "http"])
    assert "no-auth" in http["modes"] and len(http["modes"]) > 1, http
    assert http["disabled"] == [m for m in http["modes"] if m != "no-auth"], http   # http: only no-auth


def test_an_inline_row_couples_scheme_and_access_mode(flask_page):
    page, _posts = flask_page(path=f"/stacks?open={SID}", installed=(SID,))
    page.wait_for_selector(f"{ROW} select.schemesel", state="attached")
    _check_coupling(page)


def test_a_row_opened_by_a_click_couples_scheme_and_access_mode(flask_page):
    page, _posts = flask_page(path="/stacks", installed=(SID,))
    with page.expect_response(lambda r: f"/stacks/{SID}/body" in r.url):
        page.click(f"{ROW} > summary")                                      # a user's click: the body is fetched
    page.wait_for_selector(f"{ROW} select.schemesel", state="attached")
    _check_coupling(page)
