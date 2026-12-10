"""No `make_response(...)` in the web console gets a bare text (Flask would type it text/html, and a text that holds
what the request sent would be reflected markup): it gets a `jsonify(...)` or a `render_template(...)`; a refusal by
name goes through the console's plain-text refusal.

A whole-module negative invariant no driven path can prove for every call site, so it reads the web modules' source
(tests/README.md rule 1, exception). Its behavioural twin is tests/web/test_refusals_are_plain_text.py, which drives
each refusal through the console's routes."""
import ast

import repo_paths

WEB = repo_paths.REPO / "lhpc" / "adapters" / "web"
TYPED = {"jsonify", "render_template"}


def _name(node):
    return node.func.id if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) else ""


def test_no_web_response_is_made_from_a_bare_text():
    hits, typed, walked = [], 0, set()
    for path in sorted(WEB.rglob("*.py")):
        walked.add(path.name)
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
            if _name(node) == "make_response" and node.args:
                if _name(node.args[0]) in TYPED:
                    typed += _name(node.args[0]) == "jsonify"
                else:
                    hits.append(f"{path.relative_to(repo_paths.REPO)}:{node.lineno}")
    assert hits == []
    assert "app.py" in walked and typed > 0, (sorted(walked), typed)   # anchor: the scan saw the JSON refusals
