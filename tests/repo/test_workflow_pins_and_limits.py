"""Repo-wide rules for every GitHub workflow (.github/workflows/*.yml, *.yaml): each job has a time limit, and each
action a job or step uses is pinned to a commit sha (ci.yml: "Third-party actions are pinned to immutable commit SHAs
(never floating tags)"), so a moved tag cannot change what CI runs."""
import re

import repo_paths
import yaml

WORKFLOWS = repo_paths.WORKFLOWS
PINNED = re.compile(r"[^@\s]+@[0-9a-f]{40}")


def _jobs():
    """(workflow file name, job id, job) for every job of every workflow."""
    for path in WORKFLOWS:
        for job_id, job in (yaml.safe_load(path.read_text()).get("jobs") or {}).items():
            yield path.name, job_id, job


def _uses():
    """(workflow file name, job id, uses) for every job-level and step-level `uses:`."""
    for name, job_id, job in _jobs():
        if "uses" in job:
            yield name, job_id, job["uses"]
        for group in job.get("steps") or []:
            for step in [group, *(group.get("parallel") or [])]:   # a `parallel:` group holds steps too
                if "uses" in step:
                    yield name, job_id, step["uses"]


def test_every_action_is_pinned_to_a_commit_sha():
    uses = list(_uses())
    # anchor: the scan read the workflows that hold most actions, and all their uses (41 at the time of writing)
    assert {"ci.yml", "pages.yml"} <= {name for name, _, _ in uses} and len(uses) > 30, uses
    floating = [(name, job_id, use) for name, job_id, use in uses
                if not use.startswith("./") and not PINNED.fullmatch(use)]
    assert floating == []


def test_every_job_has_a_time_limit():
    """A job without `timeout-minutes` runs up to GitHub's 360-minute default when it hangs. A job that calls a
    reusable workflow (job-level `uses:`) cannot take `timeout-minutes` (GitHub does not allow it there); none exists
    today, so this test has no case for it."""
    jobs = list(_jobs())
    assert {"ci.yml", "pages.yml"} <= {name for name, _, _ in jobs} and len(jobs) > 10, jobs   # anchor
    assert [(name, job_id) for name, job_id, job in jobs if "timeout-minutes" not in job] == []
