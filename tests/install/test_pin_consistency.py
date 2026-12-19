"""Authoritative pin validation — catches BOTH orphaned-pin failure classes:
  (a) a manifest pin that PREDATES a script its build_steps/run/test invoke;
  (b) a once-valid SHA ORPHANED by force-pushing/amending the source branch (no longer an ancestor of
      the branch tip) — the exact failure that hit twice (56dc877 -> 3ed3498 amend).

What runs HERE is repository-local and deterministic: the manifest's own pin shape and the
agreement between consumers of a shared source, plus the ancestry and script-presence rules proven
against purpose-built temporary git repositories. Nothing here looks at whatever sibling checkouts
the developer happens to have — that made the result depend on which repos were cloned and how
stale they were, and on a clean machine it validated nothing at all while still reporting green.

Validating the pins against the LIVE remote branches is the job of CI's dedicated `pin-validation`
lane, which is where an orphaned pin is actually caught.
"""

import pathlib
import re
import shutil
import subprocess
import tomllib

import pytest

import repo_paths

_REPO = repo_paths.REPO
_TOKEN_RE = re.compile(r"^(?:scripts|tools|bin)/[\w./-]+\.(?:sh|py)$")
_EMBED_RE = re.compile(r"(?:^|[\s'\"=])((?:scripts|tools|bin)/[\w./-]+\.(?:sh|py))")
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def _manifest() -> dict:
    return tomllib.loads((_REPO / "lhpc" / "data" / "manifest.example.toml").read_text())


def _referenced_scripts(comp: dict) -> set:
    scripts: set = set()
    for step in comp.get("build_steps", []):
        for tok in step.get("argv", []):
            if _TOKEN_RE.match(str(tok)):
                scripts.add(str(tok))
    for key in ("run", "test", "build"):
        val = comp.get(key)
        if isinstance(val, str):
            scripts.update(_EMBED_RE.findall(val))
    return scripts


def _git_has(repo: pathlib.Path, obj: str) -> bool:
    return subprocess.run(["git", "-C", str(repo), "cat-file", "-e", obj],
                          capture_output=True).returncode == 0


def _is_ancestor(repo: pathlib.Path, pin: str, tip: str) -> bool:
    return subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", pin, tip],
                          capture_output=True).returncode == 0


def _repo_dirname(src: dict) -> str:
    if src.get("local_dir"):
        return str(src["local_dir"])
    if src.get("path"):
        return pathlib.PurePosixPath(str(src["path"])).name
    if src.get("remote"):
        return pathlib.PurePosixPath(str(src["remote"])).name.removesuffix(".git")
    return ""


def _remote_for_url(repo: pathlib.Path, url: str):
    """The git remote NAME whose fetch URL matches `url` (ignoring a trailing `.git`/`/`), or None.
    A checkout's `origin` may be a personal FORK while the manifest declares the CANONICAL upstream;
    the pin must be validated against the declared remote, not whichever repo `origin` happens to be."""
    if not url:
        return None
    want = str(url).removesuffix(".git").rstrip("/")
    out = subprocess.run(["git", "-C", str(repo), "remote", "-v"],
                         capture_output=True, text=True, check=False)
    for line in out.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1].removesuffix(".git").rstrip("/") == want:
            return parts[0]
    return None


def _branch_tip_ref(repo: pathlib.Path, branch: str, remote_url: str | None = None):
    # Prefer the tip of the remote the manifest DECLARES (the canonical upstream). When `origin` is a
    # fork, its branch legitimately lacks the upstream release pin, so validating against it is wrong;
    # if the declared upstream is not fetched locally, return None so the caller skips (cannot prove it
    # against a fork). Fall back to origin only when the declared remote IS origin (or unknown).
    name = _remote_for_url(repo, remote_url)
    if name and name != "origin":
        for ref in (f"{name}/{branch}", f"refs/remotes/{name}/{branch}"):
            if _git_has(repo, ref):
                return ref
        return None
    for ref in (f"origin/{branch}", f"refs/remotes/origin/{branch}", branch, f"refs/heads/{branch}"):
        if _git_has(repo, ref):
            return ref
    return None


def test_pins_are_full_sha_and_shared_source_consumers_agree():
    # Manifest-only (always runs): every pinned component has a full 40-hex SHA, and consumers of a
    # SHARED source path agree on the identical pin_commit + pin_tag (no split pin).
    by_path: dict = {}
    for st in _manifest()["stack"]:
        for comp in st.get("component", []):
            src = comp.get("source") or {}
            if src.get("pin_commit"):
                assert _SHA_RE.match(src["pin_commit"]), \
                    f"{comp['id']}: pin_commit must be a full 40-hex SHA, got {src['pin_commit']!r}"
                by_path.setdefault(src.get("path", ""), []).append(
                    (comp["id"], src["pin_commit"], src.get("pin_tag", "")))
    shared = {p: v for p, v in by_path.items() if len(v) > 1}
    assert shared, "expected at least one shared-source pin group (meshcom-qemu-raspi)"
    for path, consumers in shared.items():
        assert len({c[1] for c in consumers}) == 1, f"{path}: split pin_commit {consumers}"
        assert len({c[2] for c in consumers}) == 1, f"{path}: split pin_tag {consumers}"


_DAEMON_REMOTE = "https://github.com/makrohard/LoRaHAM_Daemon.git"


def test_every_daemon_consumer_names_the_same_pin():
    # The daemon and the chat client build from the daemon repo at two source paths
    # (src/loraham-daemon, src/LoRaHAM_Daemon), so the shared-path check above never groups them:
    # a daemon pin move must move every consumer's pin_commit AND pin_tag.
    consumers = [(comp["id"], comp["source"]["pin_commit"], comp["source"].get("pin_tag", ""))
                 for st in _manifest()["stack"] for comp in st.get("component", [])
                 if (comp.get("source") or {}).get("remote") == _DAEMON_REMOTE]
    assert len(consumers) >= 2, f"expected the daemon and the chat client as daemon consumers, got {consumers}"
    assert len({c[1] for c in consumers}) == 1, f"split daemon pin_commit {consumers}"
    assert len({c[2] for c in consumers}) == 1, f"split daemon pin_tag {consumers}"


def test_platformio_version_agrees_across_the_manifest_and_the_stack_pages_repeat_none():
    # PlatformIO is a pip pin (no source pin_commit), written into each managed-tool install step and its
    # announce line: a version move must move every one of them. A number on a stack page, of
    # PlatformIO, pycryptodomex or the Meshtastic CLI, would stay behind.
    steps = [step for st in _manifest()["stack"] for comp in st.get("component", [])
             for step in comp.get("build_steps", [])
             if any(str(a).startswith("platformio==") for a in step.get("argv", []))]
    assert len(steps) >= 2, f"expected the meshtasticd and MeshCom PlatformIO install steps, got {len(steps)}"
    found = set()
    for step in steps:
        found |= {str(a).split("==", 1)[1] for a in step["argv"] if str(a).startswith("platformio==")}
        named = set(re.findall(r"PlatformIO (\d+\.\d+\.\d+)\b(?!\.\d)", step.get("announce", "")))
        assert named, "PlatformIO install step has no announced version"
        found |= named
    for page in ("docs/stacks/meshcom.md", "docs/stacks/meshtastic.md"):
        text = (_REPO / page).read_text()
        repeated = re.search(r"(?i)(platformio\W+|(pycryptodomex|meshtastic)==)\d", text)
        assert "PlatformIO" in text and not repeated, f"{page} repeats a version the manifest pins: {repeated}"
    assert len(found) == 1, f"split PlatformIO version across the manifest: {sorted(found)}"


def validate_pinned_components(manifest: dict, src_root: pathlib.Path) -> dict:
    """Validate EVERY pinned component whose sibling checkout is present: the pin is a full SHA,
    resolves, and is an ancestor of its configured branch tip. Referenced scripts are an ADDITIONAL
    layer — a pinned repo that invokes no scripts is still fully pin-validated (keying the loop on
    scripts silently exempted 10 of the 11 pinned repos). Raises AssertionError on any violation;
    returns the counts so a caller can prove it did not silently validate nothing."""
    have_git = shutil.which("git") is not None
    counts = {"consumers": 0, "scripts": 0, "checkouts": 0}
    for st in manifest["stack"]:
        for comp in st.get("component", []):
            src = comp.get("source") or {}
            pin, repo_name = src.get("pin_commit"), _repo_dirname(src)
            if not (have_git and pin and repo_name):
                continue
            repo = src_root / repo_name
            if not (repo / ".git").exists():
                continue                                    # ABSENT checkout -> offline skip allowed
            counts["checkouts"] += 1
            assert _SHA_RE.match(pin), f"{comp['id']}: pin must be a full 40-hex SHA"
            # A PRESENT checkout with a missing pinned object is the orphaned-pin signature -> HARD FAIL
            # (never treated like an absent checkout).
            assert _git_has(repo, f"{pin}^{{commit}}"), (
                f"{comp['id']}: pinned commit {pin} is NOT present in local {repo_name}. Either the "
                f"pin was ORPHANED (force-push/amend of '{src.get('branch') or 'main'}', or a bad "
                f"pin), or this sibling checkout is simply STALE — run "
                f"`git -C {repo} fetch origin {src.get('branch') or 'main'}` and re-run. The CI "
                "pin-validation job resolves this against the live remote.")
            branch = src.get("branch") or "main"
            tip = _branch_tip_ref(repo, branch, src.get("remote"))
            declared = _remote_for_url(repo, src.get("remote"))
            if tip is None and declared and declared != "origin":
                # The manifest declares a CANONICAL upstream remote (e.g. icssw-org) different from
                # this checkout's `origin` (a fork), and it is not fetched locally — cannot validate
                # ancestry against the right repo. The pin-presence assert above still guards a truly
                # orphaned/absent pin, so skip this ancestry check rather than fail against a fork.
                counts["consumers"] += 1
                continue
            assert tip is not None, f"{comp['id']}: pinned branch '{branch}' tip not found in {repo_name}"
            assert _is_ancestor(repo, pin, tip), (
                f"{comp['id']}: pinned commit {pin} is NOT an ancestor of {tip} in {repo_name} — "
                "orphaned by a force-push/amend.")
            for s in sorted(_referenced_scripts(comp)):
                assert _git_has(repo, f"{pin}:{s}"), (
                    f"{comp['id']}: build/run step references {s}, MISSING at pinned "
                    f"{src.get('pin_tag') or pin[:12]} — bump the pin.")
                counts["scripts"] += 1
            counts["consumers"] += 1
    return counts


def test_script_less_pinned_component_is_still_ancestry_checked(tmp_path):
    # REGRESSION: the loop used to be keyed on "references a script", so a pinned repo that
    # invokes none (e.g. the CMake-built bridge) was never checked for an orphaned pin at all.
    import os
    repo = tmp_path / "solo"; repo.mkdir()
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}

    def g(*a):
        return subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True, env=env)

    g("init", "-q", "-b", "main")
    (repo / "README").write_text("base\n")
    g("add", "-A"); g("commit", "-q", "-m", "base")
    good = g("rev-parse", "HEAD").stdout.strip()
    g("checkout", "-q", "--detach")
    (repo / "README").write_text("orphan\n")
    g("add", "-A"); g("commit", "-q", "-m", "orphan")
    orphan = g("rev-parse", "HEAD").stdout.strip()
    g("checkout", "-q", "main")                              # main tip stays at `good`

    def manifest(pin):
        # NO build_steps/run/test -> references no scripts at all (the exempted shape).
        return {"stack": [{"id": "s", "main": "c", "component": [
            {"id": "c", "name": "c", "kind": "service",
             "source": {"path": "src/solo", "local_dir": "solo", "branch": "main",
                        "pin_commit": pin}}]}]}

    ok = validate_pinned_components(manifest(good), tmp_path)
    assert ok == {"consumers": 1, "scripts": 0, "checkouts": 1}   # validated despite zero scripts
    with pytest.raises(AssertionError, match="NOT an ancestor"):
        validate_pinned_components(manifest(orphan), tmp_path)


def test_orphaned_pin_is_detected_by_ancestry(tmp_path):
    # Deterministic proof of the force-push/amend ORPHAN signature: a commit that is NOT an ancestor of
    # the branch tip fails the ancestry check (and, after a branch-only fetch, would fail cat-file too).
    import os
    r = tmp_path / "r"; r.mkdir()
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}

    def g(*a):
        return subprocess.run(["git", "-C", str(r), *a], capture_output=True, text=True, env=env)

    g("init", "-q", "-b", "main")
    (r / "scripts").mkdir()
    (r / "scripts" / "x.sh").write_text("echo\n")
    g("add", "-A"); g("commit", "-q", "-m", "base")
    base = g("rev-parse", "HEAD").stdout.strip()
    g("checkout", "-q", "--detach")                       # an orphan commit NOT reachable from main
    (r / "scripts" / "x.sh").write_text("echo changed\n")
    g("add", "-A"); g("commit", "-q", "-m", "orphan")
    orphan = g("rev-parse", "HEAD").stdout.strip()
    g("checkout", "-q", "main")                           # main tip stays at `base`
    assert _git_has(r, f"{base}^{{commit}}") and _is_ancestor(r, base, "main")     # good pin
    assert not _is_ancestor(r, orphan, "main")            # orphaned pin -> HARD-FAIL signal
