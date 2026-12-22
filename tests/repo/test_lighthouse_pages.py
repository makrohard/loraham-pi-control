"""The Lighthouse release check's page list (testlab/lighthouse/pages.txt) covers the console: every GET page route
of the app has at least one line, and every line is a page the app serves."""
from __future__ import annotations

import json

from werkzeug.exceptions import HTTPException

import repo_paths

PAGES = repo_paths.REPO / "testlab" / "lighthouse" / "pages.txt"
SCORES = repo_paths.REPO / "testlab" / "lighthouse" / "scores.json"
CATS = {"performance", "accessibility", "best-practices", "seo"}

# GET routes that are not pages a browser renders, each with its reason.
EXEMPT = {
    "/auto-install/body": "a fragment the Install Stacks level fetches into /auto-install",
    "/doctor/result": "a fragment the Doctor level fetches into its page",
    "/stacks/<sid>/body": "a fragment a stack row fetches into /stacks when it opens",
    "/stacks/<stack_id>": "redirects to the stack's row on /stacks",
    "/stacks/loraham-pi-control": "redirects to the web server row on /stacks",
    "/firewall/configure": "GET redirects to the firewall row on /stacks; the form posts",
    "/self-update/apply": "GET redirects to the controller row on /stacks; the update posts",
    "/console/restart": "GET redirects to Home; the restart posts",
    "/webserver/applied/<token>": "the result of one Apply, shown once: without its token a redirect",
    "/webserver/ca.crt": "a certificate download, not a page",
    "/webserver/cert/<label>/download": "a key bundle download, not a page",
}


def _page_rules(app) -> set[str]:
    return {r.rule for r in app.url_map.iter_rules()
            if "GET" in (r.methods or ()) and r.endpoint != "static" and not r.rule.startswith("/api/")
            and r.rule != "/healthz"}


def test_every_page_route_has_a_line_and_every_line_is_a_page(web, monkeypatch):
    from lhpc.core.services import ControllerService
    # The record runs on a box with a network view (the Network level); the fake system has none.
    monkeypatch.setattr(ControllerService, "network_view",
                        lambda self: {"supported": True, "mode": "off", "active": {}, "ethernet": {}})
    client = web()
    app = client.application
    lines = [line.strip() for line in PAGES.read_text().splitlines() if line.strip()]
    assert lines, PAGES                                  # anchor: an empty list would cover nothing
    adapter = app.url_map.bind("localhost")
    covered, stale = set(), []
    for line in lines:
        try:
            rule, _ = adapter.match(line, method="GET", return_rule=True)
        except HTTPException:                            # 404, 405 or a redirect: not a page as written
            stale.append(line)
        else:
            covered.add(rule.rule)
    rules = _page_rules(app)
    assert stale == []
    # A route match accepts any level id; the page itself answers 404 for one the console does not have.
    assert [(line, code) for line in lines if (code := client.get(line).status_code) != 200] == []
    assert sorted(rules - covered - EXEMPT.keys()) == []
    assert sorted(covered - (rules - EXEMPT.keys())) == []   # no line is /healthz, an API route or an exempt route
    assert sorted(EXEMPT.keys() - rules) == []           # an exemption names a route that exists


def test_every_listed_page_has_a_recorded_row_per_form_and_a_row_below_1_its_reason():
    lines = [line.strip() for line in PAGES.read_text().splitlines() if line.strip()]
    scores = json.loads(SCORES.read_text())
    assert {kind: sorted(forms) for kind, forms in scores.items()} == {kind: ["desktop", "mobile"] for kind in lines}
    rows = [(kind, form, row) for kind, forms in scores.items() for form, row in forms.items()]
    assert [(k, f) for k, f, row in rows if set(row) - {"reason"} != CATS] == []
    assert [(k, f) for k, f, row in rows
            if any(row[c] < 1 for c in CATS)
            and not (isinstance(row.get("reason"), str) and row["reason"].strip())] == []
