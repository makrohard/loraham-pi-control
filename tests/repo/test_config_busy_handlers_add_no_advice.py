"""A busy config lock carries its own reason (ConfigLockBusy: an install running for its whole run, or the generic
busy text). A handler that turns it into a user message passes that reason on and adds no advice of its own: no
string in the body of an `except` clause that catches ConfigLockBusy (by name or as a module attribute, alone or in a
tuple) says "try again" or "retry"."""
import ast

import repo_paths

LHPC = repo_paths.REPO / "lhpc"
ADVICE = ("try again", "retry")


def _catches_busy(node) -> bool:
    types = node.elts if isinstance(node, ast.Tuple) else [node] if node is not None else []
    return any((isinstance(t, ast.Name) and t.id == "ConfigLockBusy")
               or (isinstance(t, ast.Attribute) and t.attr == "ConfigLockBusy") for t in types)


def _busy_handlers():
    """(file, enclosing function, [string constants in the handler body]) for every ConfigLockBusy handler."""
    found = []
    for path in sorted(LHPC.rglob("*.py")):
        tree = ast.parse(path.read_text(), filename=str(path))
        owner = {}                      # handler -> its innermost function (ast.walk visits outer functions first)
        for fn in ast.walk(tree):
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                owner.update({node: fn.name for node in ast.walk(fn)
                              if isinstance(node, ast.ExceptHandler) and _catches_busy(node.type)})
        for node, name in owner.items():
            texts = [c.value for stmt in node.body for c in ast.walk(stmt)
                     if isinstance(c, ast.Constant) and isinstance(c.value, str)]
            found.append((str(path.relative_to(repo_paths.REPO)), name, texts))
    return found


def test_no_config_busy_handler_adds_its_own_advice():
    handlers = _busy_handlers()
    assert len(handlers) >= 5                                   # the scan sees the handlers at all
    assert ("lhpc/core/radio_start.py", "_with_list_lock") in {(f, fn) for f, fn, _t in handlers}
    advice = [(f, fn, t) for f, fn, texts in handlers for t in texts if any(a in t.lower() for a in ADVICE)]
    assert advice == []
