"""Every GitHub API curl in lhpc/ is built by `stable_lane.api_argv` (its JSON header and curl's `~/.netrc`
credentials in one place): the API's Accept header literal occurs exactly once in the Python files under lhpc/, in
that helper. A new API call that copies the header instead fails here."""
import repo_paths

HEADER = "application/vnd.github+json"


def test_every_github_api_call_is_built_by_api_argv():
    lhpc = repo_paths.REPO / "lhpc"
    hits = {str(p.relative_to(repo_paths.REPO)): p.read_text(encoding="utf-8").count(HEADER)
            for p in sorted(lhpc.rglob("*.py"))}
    assert {p: n for p, n in hits.items() if n} == {"lhpc/core/stable_lane.py": 1}
