"""Heading order on the console's pages: a menu page puts its h2 above every partial, so a partial's section heading
is an h3; an h4, h5 or h6 would skip a level (Lighthouse heading-order). A whole-directory census of the templates
(tests/README.md rule 1, exception)."""
import re

import repo_paths

TEMPLATES = repo_paths.REPO / "lhpc" / "adapters" / "web" / "templates"
DEEP = re.compile(r"<h[4-6][\s>]")


def test_no_template_skips_a_heading_level():
    pages = {p.name: p.read_text(encoding="utf-8") for p in TEMPLATES.glob("*.html")}
    assert pages                                                              # the glob found the templates
    assert [(name, m[0]) for name, text in pages.items() for m in DEEP.finditer(text)] == []
    assert '<h3 class="daemonview-head">' in pages["_daemon_view.html"]       # the promoted headings are found
    assert "<h3>Stored networks</h3>" in pages["_network.html"] and "<h3>Join a network</h3>" in pages["_network.html"]
