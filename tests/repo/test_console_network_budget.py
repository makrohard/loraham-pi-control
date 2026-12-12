"""Every network command under lhpc/core keeps to a console request's budget (lhpc/core/netbudget.py): a git
ls-remote/fetch/clone/pull or a curl/wget call goes through netbudget in that call itself, so a page on a box
without internet answers within the budget instead of waiting out the command's own timeout.

The census reads each call (not each line): its callee is `netbudget.run`, a run argument is `netbudget.bounded(...)`,
or it is selfupdate's `_git(..., net=True)`. The only exemption is the clone of an install or update
(`install.py` `_clone`), which runs in a detached job or under `netbudget.patient()`."""
from __future__ import annotations

import ast

import repo_paths

CORE = repo_paths.REPO / "lhpc" / "core"
NET_GIT = {"ls-remote", "fetch", "clone", "pull"}
EXEMPT = {("install.py", "_clone")}      # the install/update clone itself: full timeouts, never on a page's budget


def _strings(nodes) -> list:
    return [n.value for n in nodes if isinstance(n, ast.Constant) and isinstance(n.value, str)]


def _is_network(node) -> bool:
    """A git argv with a network subcommand, a curl/wget argv, or a `_git(...)` call that fetches."""
    if isinstance(node, ast.List):
        words = _strings(node.elts)
        return bool(words) and (words[0] in ("curl", "wget") or (words[0] == "git" and bool(NET_GIT & set(words)))
                                or words[0] in NET_GIT)                  # selfupdate `_git(system, root, ["fetch"...])`
    if isinstance(node, ast.Call):
        name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
        return name == "api_argv" or (name == "_git" and bool(NET_GIT & set(_strings(node.args))))
    return False


def _budgeted(call: ast.Call) -> bool:
    def name(f):
        return f"{f.value.id}.{f.attr}" if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) else ""
    return (name(call.func) == "netbudget.run"
            or any(isinstance(a, ast.Call) and name(a.func) == "netbudget.bounded" for a in call.args)
            or any(k.arg == "net" and isinstance(k.value, ast.Constant) and k.value.value is True
                   for k in call.keywords))


def _census():
    """{"budgeted": [...], "exempt": [...], "open": [...]}: `file:line` of each network call. The call is the `_git`
    call itself, else the call the argv is handed to; `api_argv` only builds the argv (its callers are counted)."""
    out = {"budgeted": [], "exempt": [], "open": []}
    for path, node, parent in _nodes():
        if not _is_network(node) or _enclosing(node, parent) == "api_argv":
            continue
        call = node if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "_git" else parent[node]
        where = f"{path.relative_to(CORE)}:{node.lineno}"
        if isinstance(call, ast.Call) and _budgeted(call):
            out["budgeted"].append(where)
        elif (path.name, _enclosing(node, parent)) in EXEMPT:
            out["exempt"].append(where)
        else:
            out["open"].append(where)
    return out


def _nodes():
    """(path, node, its parent map) for every AST node under lhpc/core."""
    for path in sorted(CORE.rglob("*.py")):
        tree = ast.parse(path.read_text(), str(path))
        parent = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
        for node in ast.walk(tree):
            yield path, node, parent


def _enclosing(node, parent) -> str:
    """The name of the function `node` sits in ("" at module level)."""
    while node is not None and not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        node = parent.get(node)
    return node.name if node is not None else ""


def test_every_network_command_under_core_keeps_to_the_request_budget():
    census = _census()
    assert census["open"] == [], f"network calls outside netbudget (wrap them or list them in EXEMPT): {census['open']}"
    assert (len(census["budgeted"]), len(census["exempt"])) == (7, 4), census


def test_the_only_urllib_opener_under_core_is_the_binary_channels_door():
    """Every request that door's opener opens passes its one deadline point (binary_install `_HttpsOnlyRedirect`
    `https_request`, the first request and every redirect hop); an opener anywhere else would escape it."""
    openers = [(str(path.relative_to(CORE)), _enclosing(node, parent)) for path, node, parent in _nodes()
               if isinstance(node, ast.Call)
               and (getattr(node.func, "attr", None) or getattr(node.func, "id", "")) in {"urlopen", "build_opener"}]
    assert openers == [("binary_install.py", "_open_stream")]
