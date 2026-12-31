"""The stack lanes (PLAN-UPDATE-v6).
U1 (D8): ONE stable target for install, update and freshness: the newest of the version-shaped tags and the
upstream's latest GitHub release, by its leading version; an update of an installed stable source only to a
VERIFIED target that is not older than the installed commit.
U2: a bare update stays on the installed lane (`stack_lane`); a mixed stack updates each source on its own
recorded selector.

Through the public path, cli.main(["install" | "update" | "source-check", ...]) and the web's Update form. The
upstream is a local bare repository behind git's own `insteadOf` rewrite (the remote policy admits https:// only,
so the URL stays a GitHub one); the GitHub releases API is the one faked command (`curl`), nothing reaches the
network. Red before U1: the install took the plain tag, the check compared with the branch tip, and a failed
release check updated anyway. Red before U2: a bare update moved every source to the pin."""
import dataclasses
import json
import os
import shutil

import htmlq
import pytest
from interrupts import durable_writes, run_interrupted

from lhpc.adapters.cli import main as cli
from lhpc.core import manual_pin, source_registry, version_pin
from lhpc.core import stackupdates as su
from lhpc.core.install import Installer, PlanAction
from lhpc.core.paths import Paths
from lhpc.core.probes import backends
from lhpc.core.probes.backends import CommandResult, RealSystem
from lhpc.core.services import ActionResult, ControllerService

GH = "https://github.com/up/app"
OTHER = "https://example.invalid/up/app"          # not GitHub: tags only, no releases API
REL = "src/app"
LIB = "src/lib"                                   # a second source of the same stack (the mixed-stack case)


@pytest.fixture
def box(tmp_path, git, make_repo, monkeypatch):
    """An upstream with three commits: c1 tagged v2.7.0, c2 tagged v2.8.0.7239fe8 (a build-suffixed tag, a
    release only when GitHub says so), c3 the untagged tip. `b.release` is what the releases API answers:
    a tag name (200), 404 (no release), 429 (rate-limited) or "curl-fail" (no answer: curl itself failed).
    `b.cli(*argv)` runs lhpc on the box."""
    work = tmp_path / "up"
    c1 = make_repo(work, {"f": "1\n"})
    git(work, "branch", "-M", "main")
    git(work, "tag", "v2.7.0")
    commits = [c1]
    for n in (2, 3):
        (work / "f").write_text(f"{n}\n")
        git(work, "commit", "-qam", str(n))
        commits.append(git(work, "rev-parse", "HEAD"))
    git(work, "tag", "-a", "-m", "r", "v2.8.0.7239fe8", commits[1])      # annotated: the peeled commit counts
    bare = tmp_path / "up.git"
    git(tmp_path, "clone", "-q", "--bare", str(work), str(bare))
    git(work, "remote", "add", "origin", str(bare))
    cfg = tmp_path / "gitconfig"
    cfg.write_text(f'[url "file://{bare}"]\n\tinsteadOf = {GH}\n\tinsteadOf = {OTHER}\n'
                   '[protocol "file"]\n\tallow = always\n')
    monkeypatch.setitem(backends._FIXED_ENV, "GIT_CONFIG_GLOBAL", str(cfg))
    monkeypatch.setitem(backends._FIXED_ENV, "GIT_CONFIG_SYSTEM", "/dev/null")

    class Box:
        release = "404"
        fail_local_tags = False                       # the checkout's `tag --points-at` exits 128
        fail_mirror_tags = False                      # the history mirror's `tag --points-at` exits 128
        fail_head = False
        fail_fetch = False
        fail_tag_refresh = False                      # only the history copy's tags-only re-read fails
        fail_ancestry = False                         # the history mirror's `merge-base` exits 128
        fail_ancestry_to = ""                         # ... only `merge-base --is-ancestor <x> <this commit>`
        api_calls: list = []
        git_calls: list = []
        repo = "200"                                  # the repository's own API page (B3: a 404 there = hidden)
        repo_calls: list = []
    b = Box()
    real_run = backends.RealCommandRunner.run

    def run(self, argv, timeout, cwd=None, env=None):
        if argv[0] == "git":
            b.git_calls.append(argv)
        if argv[:2] == ["git", "-C"] and argv[3:5] == ["tag", "--points-at"] and (
                b.fail_mirror_tags if "stable-history" in argv[2] else b.fail_local_tags):
            return CommandResult(128, "", "fatal: unable to read tags")
        if b.fail_head and argv[:2] == ["git", "-C"] and argv[3:5] == ["rev-parse", "HEAD"]:
            return CommandResult(128, "", "fatal: not a git repository")
        if b.fail_ancestry and argv[:2] == ["git", "-C"] and "stable-history" in argv[2] and argv[3] == "merge-base":
            return CommandResult(128, "", "fatal: could not read the history")
        if b.fail_ancestry_to and argv[3:5] == ["merge-base", "--is-ancestor"] and argv[-1] in (
                b.fail_ancestry_to if isinstance(b.fail_ancestry_to, tuple) else (b.fail_ancestry_to,)):
            return CommandResult(128, "", "fatal: could not read the history")
        if b.fail_tag_refresh and argv[:2] == ["git", "-C"] and argv[3] == "fetch" and argv[-1] == \
                "+refs/tags/*:refs/tags/*" and not argv[-2].startswith("+"):
            return CommandResult(128, "", "fatal: unable to access the remote")
        if b.fail_fetch and argv[:2] == ["git", "-C"] and argv[3] == "fetch":
            return CommandResult(128, "", "fatal: unable to access the remote")
        if argv[0] != "curl":
            return real_run(self, argv, timeout, cwd=cwd, env=env)
        if not argv[-1].endswith("/releases/latest"):
            b.repo_calls.append(argv)
            return CommandResult(0, f'{{"name": "app"}}\n{b.repo}', "")
        b.api_calls.append(argv)
        if b.release == "curl-fail":
            return CommandResult(7, "", "curl: (7) Failed to connect to api.github.com port 443")
        if b.release in ("404", "429", "503"):
            return CommandResult(0, f'{{"message": "x"}}\n{b.release}', "")
        if b.release.startswith("{"):                 # a raw 200 body (no or an unusable tag_name)
            return CommandResult(0, b.release + "\n200", "")
        return CommandResult(0, json.dumps({"tag_name": b.release}) + "\n200", "")
    monkeypatch.setattr(backends.RealCommandRunner, "run", run)

    rt = tmp_path / "rt"
    (rt / "config").mkdir(parents=True)
    manifest = tmp_path / "m.toml"

    def use(remote, lib=False, lib_path=LIB, lib_artifact=False, lib_first=False, dev_branch=""):
        app = ('[[stack.component]]\nid = "app"\nname = "app"\nkind = "service"\n'
               'run_argv = ["true"]\nreadiness = "process"\n'
               f'[stack.component.source]\npath = "{REL}"\nremote = "{remote}"\nbranch = "main"\n'
               f'pin_commit = "{c1}"\n' + (f'dev_branch = "{dev_branch}"\n' if dev_branch else ""))
        other = ('[[stack.component]]\nid = "lib"\nname = "lib"\nkind = "library"\ntx_capable = false\n'
                 f'[stack.component.source]\npath = "{lib_path}"\nremote = "{remote}"\nbranch = "main"\n'
                 f'pin_commit = "{c1}"\n' + ("artifact = true\n" if lib_artifact else "") if lib else "")
        manifest.write_text('[[stack]]\nid = "s"\nname = "s"\nmain = "app"\n' + (other + app if lib_first else app + other))
    use(GH)
    svc = lambda: ControllerService(manifest_path=manifest, system=RealSystem(), paths=Paths(runtime_root=rt))  # noqa: E731
    monkeypatch.setattr(cli, "ControllerService", lambda *a, **k: svc())
    b.c, b.work, b.rt, b.dest, b.use, b.svc, b.manifest = commits, work, rt, rt / REL, use, svc, manifest
    b.cli = lambda *argv: cli.main(list(argv))
    b.head = lambda rel=REL: git(rt / rel, "rev-parse", "HEAD")
    b.status = lambda cid="app": su.view(Paths(runtime_root=rt))["components"][cid]["status"]
    b.selector = lambda rel=REL: source_registry.read_record(Paths(runtime_root=rt), rel).selector

    def advance():
        """A new commit on the upstream's main; its sha."""
        (work / "f").write_text(f"{len(b.c) + 1}\n")
        git(work, "commit", "-qam", "next")
        git(work, "push", "-q", "origin", "main")
        b.c.append(git(work, "rev-parse", "HEAD"))
        return b.c[-1]
    b.advance = advance

    def push_tag(name, at):
        git(work, "tag", name, at)
        git(work, "push", "-q", "origin", name)
    b.push_tag = push_tag

    def side(at, name="side"):
        """A commit on a new branch `name` from `at`, pushed (beside main, in nobody's line); its sha."""
        git(work, "checkout", "-q", "-b", name, at)
        (work / "g").write_text(name + "\n")
        git(work, "add", "g")
        git(work, "commit", "-qm", name)
        sha = git(work, "rev-parse", "HEAD")
        git(work, "push", "-q", "origin", name)
        git(work, "checkout", "-q", "main")
        return sha
    b.side = side

    def drop_tags(*names):
        """Delete the tags upstream AND in the working repository it is pushed from."""
        git(work, "push", "-q", "origin", "--delete", *names)
        git(work, "tag", "-d", *names)
    b.drop_tags = drop_tags
    b.mirror = lambda: next((rt / "state" / "stable-history-v2").glob("*.git"))
    return b


@pytest.fixture
def broken(box, monkeypatch):
    """`broken(match, answers)`: the first real-runner calls whose argv `match` accepts get `answers`, one each, the
    later ones really run; returns the list of `(argv, env, answer or None)` of every such call."""
    def _plant(match, answers):
        seen, left = [], list(answers)
        for name in ("run", "run_streaming"):
            real = getattr(backends.RealCommandRunner, name)

            def call(self, argv, *a, _real=real, **kw):
                if not match(argv):
                    return _real(self, argv, *a, **kw)
                seen.append((argv, kw.get("env"), left.pop(0) if left else None))
                return seen[-1][2] or _real(self, argv, *a, **kw)
            monkeypatch.setattr(backends.RealCommandRunner, name, call)
        return seen
    return _plant


BROKE = CommandResult(128, "", "fatal: early EOF")


# git itself ends a clone that brought no byte for two minutes, well inside its whole time: a hanging one is tried again too
STALL = {"GIT_HTTP_LOW_SPEED_LIMIT": "1", "GIT_HTTP_LOW_SPEED_TIME": "120"}


def _is_clone(argv):
    return argv[:2] == ["git", "clone"]


@pytest.mark.parametrize("lane", ["stable", "dev", "pinned"])
def test_an_install_whose_clone_breaks_off_clones_once_more(box, broken, lane):
    clones = broken(_is_clone, [BROKE])
    assert box.cli("install", "s", "--source", lane, "--yes") == 0
    assert len(clones) == 2 and clones[1][2] is None and (box.dest / "f").exists()
    assert [env for _argv, env, _r in clones] == [STALL] * 2
    log = (box.rt / "logs" / "adopt-app.log").read_text()
    assert "exit 128" in log and "once more" in log, log


@pytest.mark.parametrize("answers, tries", [
    ([BROKE] * 3, 2), ([CommandResult(124, "", "", timed_out=True)] * 3, 1)], ids=["breaks off again", "out of time"])
def test_a_clone_is_tried_at_most_twice_and_not_after_its_whole_time(box, broken, answers, tries):
    clones = broken(_is_clone, answers)
    assert box.cli("install", "s", "--source", "pinned", "--yes") != 0
    assert len(clones) == tries and not box.dest.exists(), clones


def test_the_clone_without_a_log_gets_the_same_stall_limit_and_second_try(box, broken, tmp_path):
    clones = broken(_is_clone, [BROKE])
    svc = box.svc()
    comp = svc.stack("s").components[0]
    assert svc._installer()._clone(comp.source, tmp_path / "c", "dev")
    assert [env for _argv, env, _r in clones] == [STALL] * 2


def _is_fetch(argv):
    return argv[0] == "git" and "fetch" in argv


def _is_api(argv):
    return argv[0] == "curl"


def _is_ls_remote(argv):
    return argv[:2] == ["git", "ls-remote"]


NO_ANSWER = CommandResult(7, "", "curl: (7) Failed to connect")
TOO_BUSY = CommandResult(0, '{"message": "x"}\n503', "")
LOST = {"fetch": ("stable", _is_fetch, BROKE), "api": ("stable", _is_api, NO_ANSWER), "api 503": ("stable", _is_api, TOO_BUSY),
        "ls-remote": ("dev", _is_ls_remote, BROKE)}


@pytest.mark.parametrize("what", LOST)
def test_an_install_and_an_update_ask_once_more_what_got_no_answer(box, broken, what):
    # One lost answer per command: the target is still read, nothing falls back or is refused.
    lane, match, lost = LOST[what]
    box.release = "v2.8.0.7239fe8"
    at = {"stable": box.c[1], "dev": box.c[2]}[lane]
    seen = broken(match, [lost] if lane == "stable" else [])           # a dev install only clones
    assert box.cli("install", "s", "--source", lane, "--yes") == 0 and box.head() == at and box.selector() == lane
    if lane == "stable":
        assert len(seen) >= 2 and seen[0][0] == seen[1][0], seen
    tip = box.advance()
    box.push_tag("v3.0", tip)
    box.release = "v3.0"
    seen = broken(match, [lost])
    assert box.cli("update", "s", "--source", lane, "--yes") == 0 and box.head() == tip
    assert len(seen) >= 2 and seen[0][0] == seen[1][0] and seen[1][2] is None, seen


@pytest.mark.parametrize("what, tries", [("fetch", 2), ("api", 2), ("api 503", 2), ("fetch, out of time", 1),
                                         ("api 404 page", 1), ("api 429", 1)])
def test_a_stable_target_is_asked_for_at_most_twice_and_an_answer_never_again(box, broken, what, tries):
    from lhpc.core import stable_lane
    match, answer = {**{k: v[1:] for k, v in LOST.items()},
                     "fetch, out of time": (_is_fetch, CommandResult(124, "", "", timed_out=True)),
                     "api 404 page": (lambda argv: _is_api(argv) and argv[-1].endswith("/repos/up/app"),
                                      CommandResult(0, "{}\n404", "")),
                     "api 429": (_is_api, CommandResult(0, "{}\n429", ""))}[what]
    seen = broken(match, [answer] * 5)
    svc = box.svc()
    ref = stable_lane.resolve(svc._system.runner.run, GH, "main", svc._paths, again=True)
    assert not ref.sha and ref.why and len(seen) == tries, (ref, seen)


@pytest.mark.parametrize("what", ["fetch", "api"])
def test_a_check_and_a_page_ask_once(box, broken, what):
    # A self-update waits 60 s for the whole check of every stack; a page has 45 s for all its calls.
    from lhpc.core import netbudget, stable_lane
    _lane, match, lost = LOST[what]
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    seen = broken(match, [lost] * 5)
    box.cli("source-check", "s")
    assert len(seen) == 1, seen
    svc = box.svc()
    with netbudget.request():
        stable_lane.resolve(svc._system.runner.run, GH, "main", svc._paths, again=True)
    assert len(seen) == 2, seen


def test_the_commit_of_a_dev_source_is_asked_for_once_more(box, broken):
    # The lookup an auto-install and an update's plan share, after the gate's own.
    seen = broken(_is_ls_remote, [BROKE])
    svc = box.svc()
    (sha, _label), why = svc._frozen_ref(svc.stack("s").components[0], "dev")
    assert (sha, why, len(seen)) == (box.c[2], "", 2), seen


def test_the_latest_release_beats_an_older_plain_tag_for_install_and_check(box):
    box.release = "v2.8.0.7239fe8"
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    assert box.head() == box.c[1]                    # RED before: v2.7.0 (c1), the release was not read
    box.cli("source-check", "s")
    assert box.status() == su.UP_TO_DATE             # RED before: the tip c3 decided -> behind


def test_a_plain_tag_behind_the_tip_is_current(box):
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0   # 404: no release, tags verified
    assert box.head() == box.c[0]
    box.cli("source-check", "s")
    assert box.status() == su.UP_TO_DATE             # RED before: behind the tip


def _refused_with(text, answer):
    """Every line of `text` that says "try again later" says it once and ends with the API's `answer`."""
    lines = [ln for ln in text.splitlines() if "try again later" in ln]
    shown = f"releases could not be checked — try again later (GitHub API: {answer})"
    assert lines and all(ln.count("try again later") == 1 and ln.rstrip().endswith(shown) for ln in lines), text


@pytest.mark.parametrize(("failure", "answer"), [("429", "HTTP 429"), ("curl-fail", "no answer")])
def test_a_failed_release_check_refuses_the_update_and_changes_nothing(box, capsys, web, csrf, failure, answer):
    box.release = failure
    rc, out = _run(box, capsys, "install", "s", "--source", "stable", "--yes")
    assert rc != 0 and not box.dest.exists(), out    # a fresh source: nothing installs
    _refused_with(out, answer)
    box.release = "404"
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    box.push_tag("v2.9.0", box.c[2])
    box.release = failure
    rc, out = _run(box, capsys, "update", "s", "--source", "stable", "--yes")
    assert rc != 0, out
    _refused_with(out, answer)
    assert box.head() == box.c[0]
    box.cli("source-check", "s")
    assert box.status() == su.ERROR                  # "could not check", not "update available"
    client = web(system=RealSystem(), manifest=box.manifest, paths=Paths(runtime_root=box.rt))
    page = client.post("/action", data={"_csrf": csrf(client), "op": "update", "target": "s",
                                        "source": "stable"}).get_data(as_text=True)
    assert f"releases could not be checked — try again later (GitHub API: {answer})" in page
    assert page.count("try again later") == 1, page
    assert box.head() == box.c[0]


def test_control_a_verified_newer_tag_is_offered_and_installed(box):
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    box.push_tag("v2.9.0", box.c[2])
    box.cli("source-check", "s")
    assert box.status() == su.BEHIND
    assert box.cli("update", "s", "--source", "stable", "--yes") == 0
    assert box.head() == box.c[2]


def test_a_non_github_remote_reads_tags_only_and_updates(box):
    box.use(OTHER)
    box.release = "429"                              # would refuse, were the API asked
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    box.push_tag("v2.8.1", box.c[2])
    box.cli("source-check", "s")
    assert box.status() == su.BEHIND
    assert box.cli("update", "s", "--source", "stable", "--yes") == 0
    assert box.head() == box.c[2] and box.api_calls == []


def test_a_verified_but_older_target_is_refused_and_reads_current(box, capsys):
    box.release = "v2.8.0.7239fe8"
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    box.release = "v2.7.0"                           # the upstream's latest release moved back
    capsys.readouterr()                              # STABLE-LANE X4: a bare update keeps it; a named one moves back
    assert box.cli("update", "s", "--yes") == 0      # with the warning (was: refused either way)
    assert "is not newer than the installed version: kept" in capsys.readouterr().out
    assert box.head() == box.c[1]
    box.cli("source-check", "s")
    assert box.status() == su.UP_TO_DATE
    assert box.cli("update", "s", "--source", "stable", "--yes") == 0
    assert "is older than the installed version" in capsys.readouterr().out and box.head() == box.c[0]


def test_an_install_from_the_default_branch_head_is_offered_a_new_tag(box, git):
    git(box.work, "push", "-q", "origin", "--delete", "v2.7.0", "v2.8.0.7239fe8")
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    assert box.head() == box.c[2]                    # neither tag nor release: the default-branch HEAD
    (box.work / "f").write_text("4\n")
    git(box.work, "commit", "-qam", "4")
    c4 = git(box.work, "rev-parse", "HEAD")
    git(box.work, "push", "-q", "origin", "main")
    box.push_tag("v3.0", c4)
    box.cli("source-check", "s")
    assert box.status() == su.BEHIND
    assert box.cli("update", "s", "--source", "stable", "--yes") == 0
    assert box.head() == c4


@pytest.mark.parametrize("name, key", [("v2.8.0.7239fe8", (2, 8)), ("v2.8.0.9", None), ("v2.8.0.1234567", (2, 8)),
                                       ("v2.8.7239fe8", None), ("v1.2.3.4.5", None), ("1.8.2-pre", None),
                                       ("v112", (112,)), ("release-2.8.0", None), ("v1.2.0", (1, 2)),
                                       ("v99.0-dev", None), (["v3.0"], None), (None, None)])
def test_one_strict_version_parser(name, key):
    from lhpc.core import stable_lane
    assert stable_lane.version_of(name) == key


def test_a_snapshot_tag_on_the_installed_commit_does_not_hide_a_newer_release(box):
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    box.push_tag("v99.0-dev", box.c[0])               # a snapshot name on the installed v2.7.0 commit
    box.push_tag("v2.8.0", box.c[2])
    box.cli("source-check", "s")
    assert box.status() == su.BEHIND                  # RED before: the snapshot made the install look newer
    assert box.cli("update", "s", "--source", "stable", "--yes") == 0
    assert box.head() == box.c[2]


def test_a_snapshot_tag_beside_a_release_only_name_does_not_hide_a_newer_tag(box):
    box.release = "v2.8.0.7239fe8"
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    assert box.head() == box.c[1]
    box.push_tag("v99.0-dev", box.c[1])               # the installed commit: ["v2.8.0.7239fe8", "v99.0-dev"]
    box.push_tag("v2.9.0", box.c[2])
    box.cli("source-check", "s")
    assert box.status() == su.BEHIND                  # RED before: the snapshot made the install look newer
    assert box.cli("update", "s", "--source", "stable", "--yes") == 0
    assert box.head() == box.c[2]


@pytest.mark.parametrize("body", ["{}", '{"tag_name": ["v3.0"]}', '{"tag_name": ""}'])   # no usable tag name
def test_a_release_answer_without_a_usable_tag_name_is_not_verified(box, capsys, body):
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    box.push_tag("v2.9.0", box.c[2])
    box.release = body
    box.cli("source-check", "s")
    assert box.status() == su.ERROR                   # RED before: verified, "behind"
    capsys.readouterr()
    assert box.cli("update", "s", "--source", "stable", "--yes") != 0
    assert "releases could not be checked — try again later" in capsys.readouterr().out
    assert box.head() == box.c[0]


def test_a_deleted_upstream_tag_still_blocks_a_downgrade(box, git, capsys):
    box.push_tag("v3.0", box.c[2])
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    assert box.head() == box.c[2]
    git(box.work, "push", "-q", "origin", "--delete", "v3.0")      # upstream withdraws v3.0 ...
    box.push_tag("v2.9", box.c[1])
    box.release = "v2.9"                                           # ... and its latest release is older
    capsys.readouterr()
    assert box.cli("update", "s", "--yes") == 0      # RED before: downgraded to v2.9 (STABLE-LANE: a bare update
    assert "is not newer than the installed version: kept" in capsys.readouterr().out   # keeps it, was refused)
    assert box.head() == box.c[2]
    box.cli("source-check", "s")
    assert box.status() == su.UP_TO_DATE


def test_a_lower_numbered_release_after_the_installed_commit_is_a_forward_move(box, capsys):
    box.push_tag("v2.6.0", box.c[1])                   # the installed commit: ["v2.6.0", "v2.8.0.7239fe8"]
    box.release = "v2.8.0.7239fe8"
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    assert box.head() == box.c[1]
    box.push_tag("v2.7.1", box.c[2])
    box.release = "v2.7.1"                             # a lower number, on a commit AFTER the installed one
    box.cli("source-check", "s")
    assert box.status() == su.BEHIND                   # slice A: the history decides (U1 refused it by numbers)
    assert box.cli("update", "s", "--source", "stable", "--yes") == 0
    assert box.head() == box.c[2]
    box.cli("source-check", "s")
    assert box.status() == su.UP_TO_DATE


def test_an_unreadable_installed_tag_list_does_not_matter_the_history_refuses_the_downgrade(box, git, capsys):
    box.push_tag("v3.0", box.c[2])
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    git(box.work, "push", "-q", "origin", "--delete", "v3.0")      # only the checkout still knows v3.0
    box.push_tag("v2.9", box.c[1])
    box.release = "v2.9"
    box.fail_local_tags = True                                     # ... and it cannot be read now (not needed)
    box.cli("source-check", "s")
    assert box.status() == su.UP_TO_DATE                           # slice A: c2 is in c3's past (was ERROR)
    capsys.readouterr()
    assert box.cli("update", "s", "--yes") == 0      # RED before U1: downgraded to v2.9 (STABLE-LANE: kept, was
    assert "is not newer than the installed version: kept" in capsys.readouterr().out   # refused)
    assert box.head() == box.c[2]


def test_a_commit_with_only_unparseable_tags_refuses_a_stable_downgrade(box, git, capsys):
    box.push_tag("v3.0", box.c[2])
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0   # within the stable lane (a switch is exempt)
    assert box.head() == box.c[2]
    git(box.work, "push", "-q", "origin", "--delete", "v3.0")
    git(box.dest, "tag", "-d", "v3.0")
    box.push_tag("v3.0-rc1", box.c[2])                # the installed commit's only tag does not parse
    box.push_tag("v2.9", box.c[1])
    box.release = "v2.9"
    box.cli("source-check", "s")
    assert box.status() == su.UP_TO_DATE                              # slice A: the history orders it (was ERROR)
    capsys.readouterr()
    assert box.cli("update", "s", "--yes") == 0      # RED before U1: downgraded to v2.9 (STABLE-LANE: a bare update
    assert "is not newer than the installed version: kept" in capsys.readouterr().out   # keeps it, was refused)
    assert box.head() == box.c[2]


def test_an_all_digit_commit_suffix_is_no_version_number(box):
    box.push_tag("v2.8.0.1234567", box.c[2])          # a build-suffixed snapshot, not published as the release
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    assert box.head() == box.c[0]                     # RED before: read as the plain version 2.8.0.1234567 (c3)
    box.cli("source-check", "s")
    assert box.status() == su.UP_TO_DATE
# ---- U2: the lane sticks ---------------------------------------------------------------------------------------

def test_a_bare_update_keeps_a_dev_stack_on_dev(box, web, csrf):
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0
    tip = box.advance()
    client = web(system=RealSystem(), manifest=box.manifest, paths=Paths(runtime_root=box.rt))
    page = client.post("/action", data={"_csrf": csrf(client), "op": "update", "target": "s"}).get_data(as_text=True)
    assert "fetches the dev version" in page          # RED before: the web's bare update planned pinned
    assert box.cli("update", "s", "--yes") == 0
    assert box.head() == tip and box.selector() == "dev"   # RED before: moved to the pin (c1), recorded pinned


def test_a_mixed_stack_updates_each_source_on_its_own_lane(box):
    box.use(GH, lib=True)
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0
    assert box.cli("update", "lib", "--source", "stable", "--yes") == 0
    assert box.head(LIB) == box.c[0] and box.selector(LIB) == "stable"
    tip = box.advance()
    box.push_tag("v2.9.0", tip)
    assert box.cli("update", "s", "--yes") == 0
    assert (box.head(), box.selector()) == (tip, "dev")             # RED before: both to the pin
    assert (box.head(LIB), box.selector(LIB)) == (tip, "stable")


def _button(client, op="update", target="s"):
    """The form of the button Install or Update of `target` on the install page of s, and the entry its list starts on."""
    doc = htmlq.parse(client.get("/stacks/s/menu/stackrow-s").get_data(as_text=True))
    forms = [doc.within(f) for f in doc.find("form") if doc.within(f).find("select", name="source")]
    [form] = [f for f in forms if f.find("input", name="op", value=op) and f.find("input", name="target", value=target)]
    [chosen] = [o for o in form.find("option") if o.has_attr("selected")]
    return form, chosen


def _press(client, op="update", target="s", lane=None):
    """The page after that button, with the list as it stands or on `lane`."""
    form, chosen = _button(client, op, target)
    data = {i["name"]: i["value"] for i in form.find("input", type="hidden")} | {"source": chosen["value"] if lane is None else lane}
    return htmlq.parse(client.post("/action", data=data, follow_redirects=True).get_data(as_text=True))


def _sent(doc):
    """What a browser sends for the confirm page."""
    [form] = [doc.within(f) for f in doc.find("form") if doc.within(f).find("input", name="confirmed")]
    assert not form.find("select")                                # the lane was chosen at the button
    return {i["name"]: i["value"] for i in form.find("input", type="hidden")}


@pytest.mark.parametrize("lib, label, start", [("", "Development", "dev"), ("stable", "As installed (Development, Latest stable)", "")],
                         ids=["one lane", "two lanes"])
def test_the_consoles_update_as_it_opens_keeps_the_installed_lanes(box, web, monkeypatch, lib, label, start):
    """Update, then Confirm with nothing chosen, on a box with a published binary: what a browser sends."""
    if lib:
        box.use(GH, lib=True)
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0
    assert not lib or box.cli("update", "lib", "--source", lib, "--yes") == 0
    tip = box.advance()
    monkeypatch.setattr(ControllerService, "allowed_channels", lambda self, sid: ("binary", *self.SOURCE_CHOICES))
    client = web(system=RealSystem(), manifest=box.manifest, paths=Paths(runtime_root=box.rt))
    form, chosen = _button(client)
    assert (" ".join(chosen.text.split()), chosen["value"]) == (label, start)
    assert [o["value"] for o in form.find("option")] == [""] * (not start) + ["binary", "pinned", "dev", "stable", "manual"]
    shown = _press(client)
    assert f"Lane: {label}" in " ".join(shown.text.split())
    client.post("/action", data=_sent(shown))
    assert (box.head(), box.selector()) == (tip, "dev")
    assert not lib or box.selector(LIB) == lib


def test_another_lane_chosen_at_the_button_shows_its_warning_then_moves(box, web):
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0
    head = box.head()
    client = web(system=RealSystem(), manifest=box.manifest, paths=Paths(runtime_root=box.rt))
    shown = _press(client, lane="pinned")
    assert box.head() == head and "is older than the installed version" in shown.text
    client.post("/action", data=_sent(shown))
    assert (box.head(), box.selector()) == (box.c[0], "pinned")


def test_control_a_mixed_stack_with_one_stable_update_offers_the_update(box, web, csrf):
    """Each source is checked on its own lane (U1's probe): a current dev source does not hide the stable one's."""
    box.use(GH, lib=True)
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0
    assert box.cli("update", "lib", "--source", "stable", "--yes") == 0
    box.push_tag("v2.9.0", box.c[2])                  # the dev tip, now also the newest tag
    client = web(system=RealSystem(), manifest=box.manifest, paths=Paths(runtime_root=box.rt))
    assert client.post("/source-check/s", data={"_csrf": csrf(client)}).status_code == 302
    assert (box.status("app"), box.status("lib")) == (su.UP_TO_DATE, su.BEHIND)
    doc = htmlq.parse(client.get("/stacks").get_data(as_text=True))
    assert [a for a in doc.find("a", class_="update-link") if "open=s" in (a["href"] or "")]


def test_a_bare_update_of_a_stable_source_keeps_the_release_gate(box, capsys, web, csrf):
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    box.push_tag("v2.9.0", box.c[2])
    box.release = "429"
    client = web(system=RealSystem(), manifest=box.manifest, paths=Paths(runtime_root=box.rt))
    page = client.post("/action", data={"_csrf": csrf(client), "op": "update", "target": "s"}).get_data(as_text=True)
    assert "releases could not be checked — try again later" in page
    capsys.readouterr()
    assert box.cli("update", "s", "--yes") != 0      # RED before: a bare update moved it to the pin
    assert "releases could not be checked — try again later" in capsys.readouterr().out
    assert (box.head(), box.selector()) == (box.c[0], "stable")


def test_a_bare_update_of_a_mixed_stack_keeps_the_stable_sources_release_gate(box, capsys, web, csrf):
    box.use(GH, lib=True)
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0
    assert box.cli("update", "lib", "--source", "stable", "--yes") == 0
    box.push_tag("v2.9.0", box.advance())
    box.release = "429"
    client = web(system=RealSystem(), manifest=box.manifest, paths=Paths(runtime_root=box.rt))
    page = client.post("/action", data={"_csrf": csrf(client), "op": "update", "target": "s"}).get_data(as_text=True)
    assert "lib: releases could not be checked — try again later" in page
    capsys.readouterr()
    assert box.cli("update", "s", "--yes") != 0
    assert "lib: releases could not be checked — try again later" in capsys.readouterr().out
    assert (box.head(), box.head(LIB)) == (box.c[2], box.c[0])


def test_a_source_without_a_valid_record_follows_the_pin_beside_a_dev_source(box, capsys):
    box.use(GH, lib=True)
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0
    source_registry.record_path(Paths(runtime_root=box.rt), LIB).unlink()   # lib: its record is gone
    capsys.readouterr()
    assert box.cli("update", "s") == 0                                     # the plan, per source
    out = capsys.readouterr().out
    lanes = {ln.split(":")[0].strip(): ln for ln in out.splitlines() if "this update fetches" in ln}
    assert "fetches the dev version" in lanes["app"]
    # RED before: lib followed app onto dev. STABLE-LANE (P-2/N1): lib's checkout (the dev tip) is ahead of its pin,
    # so a routine update keeps it (was: planned back onto the pin).
    assert f"  lib: the pinned target (pinned @ {box.c[0][:9]}) is not newer than the installed version: kept" in out


@pytest.mark.parametrize("release_then", ["404", "429"])
def test_an_update_finishing_before_the_locks_is_seen_under_them(box, monkeypatch, capsys, release_then):
    import contextlib
    import dataclasses
    box.use(GH, lib=True)
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0
    assert box.cli("update", "lib", "--source", "stable", "--yes") == 0
    tip = box.advance()
    box.push_tag("v2.9.0", tip)
    real_guard, real_update, applying = ControllerService._source_operation_guard, ControllerService.update, []
    paths = Paths(runtime_root=box.rt)

    def update(self, *a, **k):
        applying[:] = [k.get("apply", False)]
        return real_update(self, *a, **k)

    @contextlib.contextmanager
    def guard(self, *a, **k):
        """Update B finishes just before this apply takes its locks: app recorded stable."""
        if applying == [True] and source_registry.read_record(paths, REL).selector == "dev":
            source_registry.write_record(paths, dataclasses.replace(source_registry.read_record(paths, REL),
                                                                    selector="stable"))
            box.release = release_then
        with real_guard(self, *a, **k):
            yield
    monkeypatch.setattr(ControllerService, "update", update)
    monkeypatch.setattr(ControllerService, "_source_operation_guard", guard)
    capsys.readouterr()
    rc = box.cli("update", "s", "--yes")
    if release_then == "404":                          # B's stable selection is kept and verified under the locks
        assert rc == 0 and (box.head(), box.selector()) == (tip, "stable")
    else:                                              # ... or its release check fails: refused, nothing changed
        assert rc != 0 and "releases could not be checked" in capsys.readouterr().out
        assert (box.head(), box.selector()) == (box.c[2], "stable")
    assert box.head(LIB) == (tip if release_then == "404" else box.c[0])

def test_a_bare_update_keeps_a_stable_install_on_its_release(box):
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    assert box.head() == box.c[0]                     # v2.7.0
    box.push_tag("v2.9.0", box.c[2])
    assert box.cli("update", "s", "--source", "stable", "--yes") == 0
    assert box.head() == box.c[2]
    assert box.cli("update", "s", "--yes") == 0       # RED with U1 alone: the bare update went back to the pin
    assert (box.head(), box.selector()) == (box.c[2], "stable")


def test_a_target_without_a_version_is_offered_beside_a_tagged_install(box, git):
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    assert box.head() == box.c[0]                     # v2.7.0, kept in the checkout
    git(box.work, "push", "-q", "origin", "--delete", "v2.7.0", "v2.8.0.7239fe8")   # the upstream drops its tags
    tip = box.advance()                               # stable target: the default-branch HEAD (no version)
    box.cli("source-check", "s")
    assert box.status() == su.BEHIND                  # RED before: read as current (a HEAD target "older")
    assert box.cli("update", "s", "--source", "stable", "--yes") == 0   # RED before: refused as older
    assert box.head() == tip


# ---- gate 2 (G2-UPD-CODE): commits decide where a version is missing; the apply's one gate; commands ---------------

def test_an_older_head_target_refuses_the_downgrade(box, git, capsys):
    box.release = "v2.8.0.7239fe8"
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    assert box.head() == box.c[1]                     # its tag v2.8.0.7239fe8 stays in the checkout
    git(box.work, "push", "-q", "origin", "--delete", "v2.7.0", "v2.8.0.7239fe8")
    git(box.work, "push", "-q", "-f", "origin", f"{box.c[0]}:main")      # the default branch moved back
    box.release = "404"                               # no release: the target is the default-branch HEAD (c1)
    capsys.readouterr()                               # STABLE-LANE X4/R7 (was: refused by name): the own-changes
    assert box.cli("update", "s", "--source", "stable") == 0   # warning, then the move on --yes
    out = capsys.readouterr().out                     # slice A: c2 is on no branch or tag any more
    assert f"the installed commit {box.c[1][:9]} is not on the configured branch or a tag upstream" in out and "try again later" not in out, out
    assert box.head() == box.c[1]
    assert box.cli("update", "s", "--source", "stable", "--yes") == 0 and box.head() == box.c[0]


def test_an_unreadable_ancestry_reads_could_not_be_checked(box, git, capsys):
    box.release = "v2.8.0.7239fe8"
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    git(box.work, "push", "-q", "origin", "--delete", "v2.7.0", "v2.8.0.7239fe8")
    box.advance()                                     # the target: a commit the checkout does not have yet ...
    box.release = "404"
    box.fail_fetch = True                             # ... and cannot fetch now
    capsys.readouterr()
    assert box.cli("update", "s", "--source", "stable", "--yes") != 0
    out = capsys.readouterr().out
    assert "releases could not be checked — try again later" in out and "is not newer" not in out
    assert box.head() == box.c[1]


def test_a_failed_head_read_refuses_the_update(box, git, capsys):
    box.push_tag("v3.0.0.abcdef3", box.c[2])
    box.release = "v3.0.0.abcdef3"
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    assert box.head() == box.c[2]
    git(box.dest, "tag", "-d", "v3.0.0.abcdef3")      # only the upstream still names the installed version
    box.push_tag("v2.9", box.c[1])
    box.release = "v2.9"
    box.fail_head = True
    box.git_calls.clear()
    capsys.readouterr()
    assert box.cli("update", "s", "--source", "stable", "--yes") != 0   # RED before: downgraded to v2.9
    assert "could not check" in capsys.readouterr().out                # STABLE-LANE N1: the installed commit's
    assert not [a for a in box.git_calls                       # history (was: "releases could not be checked") (the history
                if ("merge-base" in a or "fetch" in a) and "stable-history" not in a[2]]   # mirror is the target's read)
    assert not [a for a in box.git_calls if "stable-history" in a[2] and a[3] in ("cat-file", "for-each-ref")
                and "--count=1" in a]
    box.fail_head = False
    assert box.head() == box.c[2]


def test_the_apply_reads_each_release_once_and_under_its_locks(box, monkeypatch):
    import contextlib

    from lhpc.core import stable_lane
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    box.push_tag("v2.9.0", box.c[2])
    real_guard, real_resolve, real_update = (ControllerService._source_operation_guard, stable_lane.resolve,
                                            ControllerService.update)
    state, reads = {"apply": False, "locked": False}, []

    @contextlib.contextmanager
    def guard(self, *a, **k):
        with real_guard(self, *a, **k):
            state["locked"] = True
            try:
                yield
            finally:
                state["locked"] = False

    def update(self, *a, **k):
        state["apply"] = k.get("apply", False)
        return real_update(self, *a, **k)

    def resolve(run, remote, branch, paths, history=None, **kw):
        if state["apply"]:
            reads.append(state["locked"])
        return real_resolve(run, remote, branch, paths, history, **kw)
    monkeypatch.setattr(ControllerService, "_source_operation_guard", guard)
    monkeypatch.setattr(ControllerService, "update", update)
    monkeypatch.setattr(stable_lane, "resolve", resolve)
    assert box.cli("update", "s", "--yes") == 0
    assert reads == [True]                            # RED before: [False, True] (a gate before the locks too)
    assert box.head() == box.c[2]


def test_a_suggested_command_keeps_an_explicit_pinned_source(box, monkeypatch, capsys):
    from lhpc.core import reslock
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0
    capsys.readouterr()
    assert box.cli("update", "s", "--source", "pinned") == 0       # the plan
    assert "lhpc update s --source pinned --yes" in capsys.readouterr().out   # RED before: lhpc update s --yes

    def busy(self, *a, **k):
        raise reslock.ResourceBusy("source:src/app", {"operation": "update", "target": "s", "pid": 1})
    monkeypatch.setattr(ControllerService, "_source_operation_guard", busy)
    assert box.cli("update", "s", "--source", "pinned", "--yes") != 0
    assert "lhpc update s --source pinned --yes" in capsys.readouterr().out   # RED before: lhpc update s --yes


def test_a_selector_less_run_action_update_keeps_the_installed_lane(box):
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0
    tip = box.advance()
    assert box.svc().run_action("update", "s", apply=True).ok
    assert (box.head(), box.selector()) == (tip, "dev")        # RED before: moved to the pin (c1)


def test_an_explicit_switch_from_dev_to_stable_moves_back_to_the_release(box):
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0
    assert box.head() == box.c[2]                     # the dev tip, ahead of v2.7.0 and without a version
    assert box.cli("update", "s", "--source", "stable", "--yes") == 0   # control: a switch is the user's choice
    assert (box.head(), box.selector()) == (box.c[0], "stable")


def test_a_switch_to_stable_without_a_release_version_lands_on_the_branch_tip(box, git, capsys):
    """STABLE-LANE R8 (was: refused, "only to a release or tag the history places"): no version upstream at all,
    the switch lands on the stable target, the branch tip."""
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0
    git(box.work, "push", "-q", "origin", "--delete", "v2.7.0", "v2.8.0.7239fe8")   # no version upstream at all
    capsys.readouterr()
    assert box.cli("update", "s", "--source", "stable", "--yes") == 0
    assert "warning" not in capsys.readouterr().out
    assert (box.head(), box.selector()) == (box.c[2], "stable")


def test_a_release_the_tag_list_does_not_show_yet_is_not_verified(box, capsys):
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    assert box.head() == box.c[0]                     # v2.7.0
    box.push_tag("v2.9.0", box.c[2])
    box.release = "v4.0.0.abcdef4"                    # published after the tag listing: not in it yet
    box.cli("source-check", "s")
    assert box.status() == su.ERROR                   # RED before: behind, verified on v2.9.0
    capsys.readouterr()
    assert box.cli("update", "s", "--source", "stable", "--yes") != 0   # RED before: updated to v2.9.0
    assert "releases could not be checked — try again later" in capsys.readouterr().out
    assert box.head() == box.c[0]


def test_one_source_path_is_resolved_once_per_gate(box):
    from lhpc.core import stable_lane
    box.use(GH, lib=True, lib_path=REL)               # two components share one checkout
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    svc = box.svc()
    items = [(svc.stack("s"), c) for c in svc.stack("s").components]
    box.api_calls.clear()
    sel, refs, refused, _kept, _warned = stable_lane.update_gate(svc._system.runner.run, svc._paths, items, "stable",
                                                 svc._effective_remote, None)
    assert len(box.api_calls) == 1 and list(refs) == [REL] and refused == []   # RED before: 2 calls


def test_control_a_release_less_source_still_installs_its_default_branch_head(box, git):
    git(box.work, "push", "-q", "origin", "--delete", "v2.7.0", "v2.8.0.7239fe8")
    box.release = "404"                               # no release at all: the default-branch HEAD (L6)
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    assert box.head() == box.c[2]


# ---- MESHCOM-STABLE slice A: the history decides (the LoRaHAM_Daemon `v112` class) -----------------------------

OWN = "is not on the configured branch or a tag upstream; installing deletes"        # STABLE-LANE X4/R11/R-2: the own-changes warning
NOT_ONE_LINE = "its release and version tags are not one line of history; refused; use --source pinned or dev"


def test_a_tag_in_the_releases_past_is_never_the_stable_target(box):
    box.drop_tags("v2.7.0", "v2.8.0.7239fe8")
    box.push_tag("v112", box.c[0])                    # an older numbering, in the release's past
    box.push_tag("v1.4.0", box.c[1])
    box.release = "v1.4.0"
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    assert box.head() == box.c[1]                     # RED before: c1 (v112 read as version 112)
    box.cli("source-check", "s")
    assert box.status() == su.UP_TO_DATE


def test_an_old_tag_pushed_into_the_installed_releases_past_moves_nothing(box, capsys):
    box.drop_tags("v2.7.0", "v2.8.0.7239fe8")
    box.push_tag("v1.4.0", box.c[1])
    box.release = "v1.4.0"
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    box.push_tag("v112", box.c[0])
    box.cli("source-check", "s")
    assert box.status() == su.UP_TO_DATE              # RED before: behind (a "newer" v112)
    assert box.cli("update", "s", "--yes") == 0
    assert box.cli("update", "s", "--source", "stable", "--yes") == 0
    assert (box.head(), box.selector()) == (box.c[1], "stable")   # RED before: moved back to c1


def test_a_box_on_an_old_scheme_tag_is_offered_the_release_in_its_future(box):
    box.drop_tags("v2.7.0", "v2.8.0.7239fe8")
    box.push_tag("v112", box.c[0])
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0   # no release yet: v112 is the newest tag
    assert box.head() == box.c[0]
    box.push_tag("v1.4.0", box.c[1])
    box.release = "v1.4.0"
    box.cli("source-check", "s")
    assert box.status() == su.BEHIND                  # RED before: up to date (112 > 1.4)
    assert box.cli("update", "s", "--yes") == 0
    assert box.head() == box.c[1]


def test_a_higher_tag_in_the_installed_commits_past_is_not_a_stable_update(box, capsys, web, csrf):
    box.drop_tags("v2.7.0", "v2.8.0.7239fe8")
    box.push_tag("v1.4.0", box.c[1])
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0   # no release: the tags decide
    box.push_tag("v1.5.0", box.c[0])                  # a higher number, on an ancestor of the installed commit
    box.cli("source-check", "s")
    assert box.status() == su.UP_TO_DATE              # RED before: behind
    assert box.cli("update", "s", "--source", "stable", "--yes") == 0
    assert box.head() == box.c[1]                     # RED before: moved back to c1
    client = web(system=RealSystem(), manifest=box.manifest, paths=Paths(runtime_root=box.rt))
    client.post("/action", data={"_csrf": csrf(client), "op": "update", "target": "s", "source": "stable"})
    assert box.head() == box.c[1]


def test_a_release_beside_the_installed_line_reads_update_available_and_moves_with_the_warning(box, capsys):
    """STABLE-LANE R6/R10 (was: "could not check" and refused by name): beside is a move, with the warning."""
    box.drop_tags("v2.7.0", "v2.8.0.7239fe8")
    box.push_tag("v2.8.0", box.c[1])
    box.release = "v2.8.0"
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    d = box.side(box.c[0])                            # diverged: neither ancestor nor descendant of c2
    box.push_tag("v3.0", d)
    box.release = "v3.0"
    box.cli("source-check", "s")
    assert box.status() == su.BEHIND
    capsys.readouterr()
    assert box.cli("update", "s", "--source", "stable", "--yes") == 0
    out = capsys.readouterr().out
    assert "is on another line than the installed version" in out and "try again later" not in out, out
    assert box.head() == d


def test_an_unpublished_installed_commit_is_named_and_moves_on_confirm(box, git, capsys):
    """STABLE-LANE X4/R11 (was: refused by name): the warning names the commit it deletes; on --yes the install
    replaces the checkout and the ownership record names the new commit."""
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0   # v2.7.0 (c1)
    git(box.dest, "commit", "-q", "--allow-empty", "-m", "local")        # a commit only this box has
    local = box.head()
    box.push_tag("v2.9.0", box.c[2])
    box.cli("source-check", "s")
    assert box.status() == su.BEHIND                  # RED before: up to date (STABLE-LANE X5: local commits on an
    capsys.readouterr()                               # older base, upstream moved on: the badge; was "could not check")
    assert box.cli("update", "s", "--source", "stable", "--yes") == 0
    out = capsys.readouterr().out                     # RED before: "not newer"
    assert f"the installed commit {local[:9]} {OWN} 1 commit(s)" in out and f"{local[:7]} local" in out, out
    assert box.head() == box.c[2]
    assert source_registry.read_record(Paths(runtime_root=box.rt), REL).resolved_commit == box.c[2]


def test_a_version_tag_only_a_deleted_branch_reached_is_not_on_the_branch(box, git):
    """STABLE-LANE O6 (was: such a tag was a stable target and moved forward): only the manifest branch's line
    counts, so tags whose branch is gone (LoRaHAM_Daemon: 5 of 32) never are; the branch tip is."""
    box.drop_tags("v2.7.0", "v2.8.0.7239fe8")
    s1 = box.side(box.c[0], "old")                    # a branch the upstream later deletes
    box.push_tag("v0.1.0", s1)
    git(box.work, "checkout", "-q", "old")
    (box.work / "g").write_text("2\n")
    git(box.work, "commit", "-qam", "old 2")
    s2 = git(box.work, "rev-parse", "HEAD")
    git(box.work, "checkout", "-q", "main")
    git(box.work, "push", "-q", "origin", "--delete", "old")    # only the tag reaches s1 (LoRaHAM_Daemon: 5 of 32)
    box.push_tag("v0.2.0", s2)
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    assert box.head() == box.c[2]


def test_a_commit_the_upstream_rewrote_away_is_not_published_although_the_mirror_holds_it(box, git, capsys):
    box.drop_tags("v2.7.0", "v2.8.0.7239fe8")
    box.push_tag("v3.0", box.c[2])
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0   # c3: the mirror now holds its object
    box.drop_tags("v3.0")
    git(box.work, "reset", "-q", "--hard", box.c[1])
    (box.work / "f").write_text("rewritten\n")
    git(box.work, "commit", "-qam", "rewritten")
    new = git(box.work, "rev-parse", "HEAD")
    git(box.work, "push", "-q", "-f", "origin", "main")      # c3 is no longer on any branch or tag
    box.push_tag("v3.1", new)
    box.release = "v3.1"
    box.cli("source-check", "s")
    git(box.mirror(), "cat-file", "-e", box.c[2])            # the old object is still there
    assert box.status() == su.BEHIND                  # STABLE-LANE X5 (was: "could not check"): it lacks v3.1
    capsys.readouterr()                               # X4/R7 (was: refused by name): the warning, then the move
    assert box.cli("update", "s", "--source", "stable", "--yes") == 0
    assert f"the installed commit {box.c[2][:9]} is not on the configured branch or a tag upstream" in capsys.readouterr().out
    assert box.head() == new


def test_a_rebuilt_mirror_never_fetches_a_commit_the_upstream_rewrote_away(box, git, capsys):
    box.drop_tags("v2.7.0", "v2.8.0.7239fe8")
    box.push_tag("v3.0", box.c[2])
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0   # c3
    box.drop_tags("v3.0")
    git(box.work, "reset", "-q", "--hard", box.c[1])
    git(box.work, "commit", "-q", "--allow-empty", "-m", "rewritten")
    git(box.work, "push", "-q", "-f", "origin", "main")      # the upstream still holds c3's object, no ref reaches it
    shutil.rmtree(box.mirror())                              # the mirror is rebuilt from the current refs only
    capsys.readouterr()                               # STABLE-LANE X4/R7 (was: refused by name): warned, then moved
    assert box.cli("update", "s", "--source", "stable", "--yes") == 0
    assert f"the installed commit {box.c[2][:9]} is not on the configured branch or a tag upstream" in capsys.readouterr().out
    assert box.head() != box.c[2]
    held = git(box.mirror(), "cat-file", "--batch-all-objects", "--batch-check=%(objectname)",
               env={"GIT_NO_LAZY_FETCH": "1"}).split()
    assert box.c[1] in held and box.c[2] not in held  # the read asked the upstream for no object (A-M14)


def test_a_once_shallow_dev_checkout_on_the_stable_lane_moves_forward_only(box, git, capsys):
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0
    assert git(box.dest, "rev-parse", "--is-shallow-repository") == "true"
    box.release = "v2.8.0.7239fe8"                    # c2, behind the dev tip c3
    assert box.cli("update", "s", "--source", "stable", "--yes") == 0   # the switch: the user's choice (landed U2)
    assert (box.head(), box.selector()) == (box.c[1], "stable")
    c4 = box.advance()
    box.push_tag("v2.9.0", c4)
    box.release = "v2.9.0"
    assert box.cli("update", "s", "--yes") == 0
    assert box.head() == c4
    box.release = "v2.8.0.7239fe8"                    # the marker moved back, the newer tag is gone upstream
    box.drop_tags("v2.9.0")
    box.cli("source-check", "s")
    assert box.status() == su.UP_TO_DATE
    capsys.readouterr()
    assert box.cli("update", "s", "--yes") == 0       # STABLE-LANE: kept (was: refused, "not newer")
    assert "is not newer than the installed version: kept" in capsys.readouterr().out
    assert box.head() == c4


def test_a_switch_onto_stable_from_an_unpublished_commit_warns_then_moves(box, git, capsys, web, csrf):
    """STABLE-LANE X4/R11 (was: refused by name): the web plan shows the warning before Confirm; --yes moves."""
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0
    git(box.dest, "commit", "-q", "--allow-empty", "-m", "local")
    local = box.head()
    box.release = "v2.8.0.7239fe8"
    capsys.readouterr()
    client = web(system=RealSystem(), manifest=box.manifest, paths=Paths(runtime_root=box.rt))
    page = client.post("/action", data={"_csrf": csrf(client), "op": "update", "target": "s",
                                        "source": "stable"}).get_data(as_text=True)
    assert OWN in page and (box.head(), box.selector()) == (local, "dev")
    assert box.cli("update", "s", "--source", "stable", "--yes") == 0   # RED before: switched back to c2 silently
    assert OWN in capsys.readouterr().out
    assert (box.head(), box.selector()) == (box.c[1], "stable")


def test_a_pin_that_its_upstream_does_not_have_is_named_and_moves_once_it_is_there(box, git, capsys):
    """The pin only on another branch: the refusal names it, its branch and its address, and does not say to try
    again. That stays for a history that could not be read."""
    from lhpc.core import stable_lane
    assert box.cli("install", "s", "--source", "pinned", "--yes") == 0
    pin = box.side(box.c[2])
    box.manifest.write_text(box.manifest.read_text().replace(f'pin_commit = "{box.c[0]}"', f'pin_commit = "{pin}"'))
    for lane in ((), ("--source", "pinned")):
        capsys.readouterr()
        assert box.cli("update", "s", *lane, "--yes") != 0
        line = next(ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("  app: "))
        assert all(w in line for w in (f"the pin {pin[:9]}", "'main'", GH, "update LHPC")) and "try again" not in line, line
        assert box.head() == box.c[0]
    comp = box.svc().stack("s").components[0]
    real = RealSystem().runner.run
    keeps = lambda lane, to, run=real: stable_lane.keeps(run, Paths(runtime_root=box.rt), box.dest, comp, GH, lane, to)  # noqa: E731
    why = keeps("pinned", "")                         # auto-install's reason: no command that is refused as well
    assert f"the pin {pin[:9]}" in why and "--source" not in why, why
    assert "try again later" in keeps("dev", pin)     # the branch moved between its two reads: no pin
    assert "try again later" in keeps("pinned", "", lambda argv, *a, **kw: CommandResult(128, "", "fatal") if argv[3:4] == [
        "cat-file"] else real(argv, *a, **kw))        # the read broke off
    box.fail_fetch = True
    assert box.cli("update", "s", "--yes") != 0
    out = capsys.readouterr().out
    assert "try again later" in out and "the pin" not in out
    box.fail_fetch = False
    git(box.work, "push", "-q", "origin", "side:main")
    box.fail_ancestry = True
    assert box.cli("update", "s", "--yes") != 0
    out = capsys.readouterr().out
    assert "try again later" in out and "the pin" not in out
    box.fail_ancestry = False
    assert box.cli("update", "s", "--yes") == 0
    assert (box.head(), box.selector()) == (pin, "pinned")


@pytest.mark.parametrize("lane", ["stable", "dev"])
def test_a_failed_ancestry_read_refuses_and_reads_could_not_check(box, capsys, lane):
    assert box.cli("install", "s", "--source", lane, "--yes") == 0
    before = box.head()
    box.push_tag("v2.9.0", box.advance())
    box.fail_ancestry = True                          # the mirror's merge-base exits 128
    if lane == "stable":                              # STABLE-LANE P-2 (was: "could not check"): the full clone lacks
        box.cli("source-check", "s")                  # the target, so it is not contained: an update
        assert box.status() == su.BEHIND
    capsys.readouterr()                               # the move's direction cannot be read: refused (N1)
    assert box.cli("update", "s", "--source", "stable", "--yes") != 0
    assert "could not check the installed commit's history — try again later" in capsys.readouterr().out
    assert (box.head(), box.selector()) == (before, lane)


def test_a_shallow_history_mirror_refuses_and_reads_could_not_check(box, capsys):
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    (box.mirror() / "shallow").write_text(box.c[0] + "\n")    # the mirror's history would be cut at c1
    box.push_tag("v2.9.0", box.c[2])
    box.cli("source-check", "s")
    assert box.status() == su.ERROR
    capsys.readouterr()
    assert box.cli("update", "s", "--source", "stable", "--yes") != 0
    assert "releases could not be checked — try again later" in capsys.readouterr().out
    assert box.head() == box.c[0]


def test_two_paths_of_one_remote_read_one_target_in_one_gate(box):
    from lhpc.core import stable_lane
    box.use(GH, lib=True)                             # src/app and src/lib, one remote
    box.release = "v2.8.0.7239fe8"
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    box.push_tag("v2.9.0", box.c[2])
    svc = box.svc()
    items = [(svc.stack("s"), c) for c in svc.stack("s").components]
    box.api_calls.clear()
    box.git_calls.clear()
    sel, refs, refused, _kept, _warned = stable_lane.update_gate(svc._system.runner.run, svc._paths, items, "stable",
                                                 svc._effective_remote, None)
    fetches = [a for a in box.git_calls if a[3:4] == ["fetch"]]
    assert len(box.api_calls) == 1 and len(fetches) == 1      # RED before: 2 API calls
    assert sorted(refs) == sorted([LIB, REL]) and refs[REL] is refs[LIB] and refused == []
    assert box.cli("update", "s", "--yes") == 0
    assert box.head() == box.head(LIB) == box.c[2]


def test_two_paths_of_one_remote_read_one_target_in_one_source_check(box):
    box.use(GH, lib=True)                             # src/app and src/lib, one remote
    box.release = "v2.8.0.7239fe8"
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    box.push_tag("v2.9.0", box.c[2])
    box.api_calls.clear()
    box.git_calls.clear()
    box.cli("source-check", "s")
    fetches = [a for a in box.git_calls if a[3:4] == ["fetch"]]
    assert len(box.api_calls) == 1 and len(fetches) == 1      # RED before: 2 API calls, 2 mirror fetches
    assert box.status("app") == box.status("lib") == su.BEHIND


def test_two_paths_of_one_remote_read_one_target_in_one_install(box):
    box.use(GH, lib=True)
    box.release = "v2.8.0.7239fe8"
    box.api_calls.clear()
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    assert len(box.api_calls) == 1                    # RED before: one releases read per path
    assert box.head() == box.head(LIB) == box.c[1]


def test_an_update_installing_a_second_path_of_one_remote_reads_only_the_gates_target(box, monkeypatch):
    from lhpc.core import stable_lane
    box.release = "v2.8.0.7239fe8"
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0   # src/app on the release
    box.use(GH, lib=True)                             # src/lib of the same remote, not installed
    gates = []
    real_gate = stable_lane.update_gate
    monkeypatch.setattr(stable_lane, "update_gate", lambda *a, **k: (gates.append(1), real_gate(*a, **k))[1])
    box.api_calls.clear()
    assert box.cli("update", "s", "--source", "stable", "--yes") == 0
    assert gates and len(box.api_calls) == len(gates)  # RED before: the plan read the remote again for src/lib
    assert box.head() == box.head(LIB) == box.c[1]


def test_a_failed_release_read_never_makes_tags_beside_each_other_a_final_refusal(box, capsys):
    box.drop_tags("v2.7.0", "v2.8.0.7239fe8")
    box.push_tag("v1.0", box.c[1])
    box.push_tag("v0.9", box.side(box.c[0]))         # a tag beside v1.0's line
    assert box.cli("install", "s", "--source", "pinned", "--yes") == 0
    box.release = "503"                               # the releases API fails: only verified facts may refuse
    capsys.readouterr()
    assert box.cli("update", "s", "--source", "stable", "--yes") != 0
    out = capsys.readouterr().out
    assert "try again later" in out and NOT_ONE_LINE not in out      # RED before: the final refusal
    assert (box.head(), box.selector()) == (box.c[0], "pinned")
    box.release = "v1.0"                              # the read recovers: the release names the target
    assert box.cli("update", "s", "--source", "stable", "--yes") == 0
    assert box.head() == box.c[1]


def test_one_line_of_many_tags_is_placed_with_one_history_read(box):
    box.drop_tags("v2.7.0", "v2.8.0.7239fe8")
    for n in range(8):
        box.push_tag(f"v1.{n}", box.advance())
    box.git_calls.clear()
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    assert box.head() == box.c[-1]
    walks = [a for a in box.git_calls if "stable-history" in a[2] and a[3] in ("merge-base", "rev-list")]
    assert len(walks) == 1                            # RED before: one read per pair of tagged commits (64); now the
    #                                                   branch's one first-parent walk (STABLE-LANE O2)


def test_tags_that_are_not_one_line_of_history_take_the_branchs_nearest(box, capsys):
    """STABLE-LANE R1 (was: refused by name, final): the walk back from the branch tip gives one answer."""
    box.drop_tags("v2.7.0", "v2.8.0.7239fe8")
    box.push_tag("v1.0", box.c[1])
    box.push_tag("v0.9", box.side(box.c[0]))         # no release; a tag beside v1.0's line
    assert box.cli("install", "s", "--source", "pinned", "--yes") == 0
    capsys.readouterr()
    assert box.cli("update", "s", "--source", "stable", "--yes") == 0
    assert "warning" not in capsys.readouterr().out   # forward along main
    assert (box.head(), box.selector()) == (box.c[1], "stable")


def test_the_release_names_its_commit_beside_a_higher_plain_tag_on_it(box, capsys):
    box.push_tag("v3.0", box.c[2])
    box.release = "v3.0"
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0   # c3
    box.drop_tags("v3.0")
    box.push_tag("v2.9.0", box.c[1])                  # the same commit as the release v2.8.0.7239fe8
    box.release = "v2.8.0.7239fe8"                    # the release moves back to an ancestor
    capsys.readouterr()                               # STABLE-LANE: a bare update keeps it (was: refused)
    assert box.cli("update", "s", "--yes") == 0
    assert (f"the stable target (stable v2.8.0.7239fe8 @ {box.c[1][:9]}) is not newer than the installed version: "
            "kept") in capsys.readouterr().out
    assert box.head() == box.c[2]


def test_an_installed_commit_with_only_an_unparseable_tag_reads_behind_a_release_in_its_future(box, git):
    box.drop_tags("v2.7.0")
    box.release = "v2.8.0.7239fe8"
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0   # c2
    box.drop_tags("v2.8.0.7239fe8")
    git(box.dest, "tag", "-d", "v2.8.0.7239fe8")
    box.push_tag("v3.0-rc1", box.c[1])                # the installed commit's only tag does not parse
    box.push_tag("v3.0", box.c[2])
    box.release = "v3.0"
    box.cli("source-check", "s")
    assert box.status() == su.BEHIND                  # RED before: ERROR ("could not check")
    assert box.cli("update", "s", "--yes") == 0
    assert box.head() == box.c[2]


@pytest.mark.parametrize("shapes, expected", [
    # each pinned upstream's real tag shapes, OLDEST first on main, every tag annotated (its peeled commit must be
    # taken); no release; moved here from test_source.py / test_auto_install.py (they faked `ls-remote --tags`,
    # which has no history): the index of the commit the rule must pick, None = the default-branch HEAD
    (["v0.4.0", "v112"], 1),                          # loraham-daemon before its first release: a bare number counts
    (["v0.5.1"], 0),                                  # kiss-tnc
    (["1.5.2", "1.8.2-pre"], 0),                      # reticulum: a prerelease name is no version
    (["v1.6.2", "v1.6.3"], 1),                        # meshcore-cli
    (["v2.7.26.54e0d8d", "v2.8.0.7239fe8"], None),    # meshtastic: build-suffixed snapshots count only as a release
    (["v4.35p.08.29", "v4.35s"], None),               # meshcom-firmware: no version shape (plan B: its release)
    ([], None),                                       # no tags at all
], ids=["loraham-daemon", "kiss-tnc", "reticulum", "meshcore-cli", "meshtastic", "meshcom-firmware", "no-tags"])
def test_the_real_manifest_tag_shapes_resolve_on_their_history(box, git, shapes, expected):
    box.drop_tags("v2.7.0", "v2.8.0.7239fe8")
    for i, name in enumerate(shapes):
        git(box.work, "tag", "-a", "-m", name, name, box.c[i])
        git(box.work, "push", "-q", "origin", name)
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    assert box.head() == (box.c[2] if expected is None else box.c[expected])


# ---- MESHCOM-STABLE slice B: the release of any name (MeshCom's `v4.40a.11.14`) -------------------------------

def _meshcom_tags(box, git, *pairs):
    """Tag each (name, commit index) annotated on main and push it; the fixture's own tags go first."""
    box.drop_tags("v2.7.0", "v2.8.0.7239fe8")
    for name, i in pairs:
        git(box.work, "tag", "-a", "-m", name, name, box.c[i])
        git(box.work, "push", "-q", "origin", name)


def test_a_release_without_a_version_shape_is_the_stable_target(box, git):
    _meshcom_tags(box, git, ("v4.40a.11.07", 0), ("v4.40a.11.14", 1))
    box.release = "v4.40a.11.14"
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0   # RED before: refused NO_VERSION
    assert box.head() == box.c[1]
    box.cli("source-check", "s")
    assert box.status() == su.UP_TO_DATE


def test_a_dated_build_after_the_installed_one_is_a_stable_update(box, git):
    _meshcom_tags(box, git, ("v4.40a.11.07", 0), ("v4.40a.11.14", 1))
    box.release = "v4.40a.11.07"
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0   # RED before: refused NO_VERSION
    assert box.head() == box.c[0]
    box.release = "v4.40a.11.14"
    box.cli("source-check", "s")
    assert box.status() == su.BEHIND
    assert box.cli("update", "s", "--yes") == 0
    assert box.head() == box.c[1]


def test_dated_builds_across_a_new_year_follow_the_history_not_the_date(box, git, capsys):
    _meshcom_tags(box, git, ("v4.40a.12.30", 0), ("v4.40a.01.05", 1))   # 01.05 is the NEWER build
    box.release = "v4.40a.12.30"
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0   # RED before: refused NO_VERSION
    box.release = "v4.40a.01.05"
    assert box.cli("update", "s", "--yes") == 0
    assert box.head() == box.c[1]
    box.release = "v4.40a.12.30"                      # the marker moved back
    capsys.readouterr()
    assert box.cli("update", "s", "--yes") == 0       # STABLE-LANE: kept (was: refused)
    assert "is not newer than the installed version: kept" in capsys.readouterr().out
    assert box.head() == box.c[1]


def test_a_switch_from_pinned_onto_a_release_without_a_version_shape(box, git):
    _meshcom_tags(box, git, ("v4.40a.11.14", 1))
    assert box.cli("install", "s", "--source", "pinned", "--yes") == 0   # the pin: c1
    box.release = "v4.40a.11.14"
    assert box.cli("update", "s", "--source", "stable", "--yes") == 0   # RED before: refused NO_VERSION
    assert (box.head(), box.selector()) == (box.c[1], "stable")


@pytest.mark.parametrize("where, expected", [("future", "v5.0"), ("past", "v4.40a.11.14"), ("beside", "v4.40a.11.14")])
def test_a_version_tag_beside_a_release_without_a_version_shape_is_placed_by_history(box, git, where, expected):
    _meshcom_tags(box, git, ("v4.40a.11.14", 1))
    at = {"future": box.c[2], "past": box.c[0], "beside": box.side(box.c[0])}[where]
    git(box.work, "tag", "-a", "-m", "v5.0", "v5.0", at)
    git(box.work, "push", "-q", "origin", "v5.0")
    box.release = "v4.40a.11.14"
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0   # RED before: refused NO_VERSION
    assert box.head() == (at if expected == "v5.0" else box.c[1])


def test_a_release_named_by_a_word_is_the_upstreams_statement(box, git):
    _meshcom_tags(box, git, ("v2.7.0", 0), ("release-2.8.0", 1))
    box.release = "release-2.8.0"
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0   # RED before: refused NO_VERSION
    assert box.head() == box.c[1]


# ---- G2 group 11: the release and the artifact's HEAD, the switch's dry run, an unchecked target ----------------

@pytest.mark.parametrize("lib_first", [False, True], ids=["release-first", "artifact-first"])
def test_a_release_and_an_artifacts_head_on_one_remote_never_share_a_target(box, lib_first):
    box.release = "v2.8.0.7239fe8"                    # S = c2; the default-branch HEAD H = c3
    box.use(GH, lib=True, lib_artifact=True, lib_first=lib_first)   # src/lib declares source.artifact
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    assert (box.head(), box.head(LIB)) == (box.c[1], box.c[2])   # RED before: both on S, or both on H
    h = box.advance()                                 # a new HEAD, no new tag
    assert box.cli("update", "s", "--yes") == 0       # the gate's S is seeded for src/app only
    assert (box.head(), box.head(LIB)) == (box.c[1], h)          # RED before: src/lib rolled back to S


def test_a_switch_to_stable_checks_freshness_against_its_target_not_the_recorded_lane(box, capsys):
    box.release = "v2.8.0.7239fe8"                    # S = c2, an ancestor of the dev tip D = c3
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0
    assert box.head() == box.c[2]
    capsys.readouterr()
    assert box.cli("update", "s", "--source", "stable") == 0       # the dry run
    out = capsys.readouterr().out                     # STABLE-LANE X5 (was: "update available"): c3 contains S, so
    assert "app: current" in out and "is older than the installed version" in out, out   # no badge; the back warning
    assert box.head() == box.c[2]
    assert box.cli("update", "s", "--source", "stable", "--yes") == 0
    assert box.head() == box.c[1]


def test_an_unchecked_target_beside_the_installed_release_reads_try_again_later(box, capsys):
    box.release = "v2.8.0.7239fe8"
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    box.push_tag("v3.0", box.side(box.c[0]))          # a plain tag beside the installed release's line
    box.release = "503"                               # the releases API fails: the tags alone name v3.0
    capsys.readouterr()
    assert box.cli("update", "s", "--yes") != 0
    out = capsys.readouterr().out
    assert "try again later" in out and "is not in the history" not in out   # RED before: a divergence
    assert box.head() == box.c[1]
    box.release = "v2.8.0.7239fe8"                    # the read recovers: the release is the target, current
    assert box.cli("update", "s", "--yes") == 0
    assert box.head() == box.c[1]


@pytest.mark.parametrize("how", ["tag-upstream", "tag-withdrawn", "tagged-after-install"])
def test_a_lower_numbered_plain_tag_after_the_installed_version_is_a_forward_move(box, capsys, how):
    """STABLE-LANE R2 (was: refused by the version floor): history decides, whatever the number."""
    box.drop_tags("v2.7.0", "v2.8.0.7239fe8")
    if how != "tagged-after-install":
        box.push_tag("v2.0", box.c[2])
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0   # on v2.0, or on the default-branch HEAD
    assert box.head() == box.c[2]
    if how == "tag-withdrawn":
        box.drop_tags("v2.0")                         # the checkout's own tag still counts
    if how == "tagged-after-install":
        box.push_tag("v2.0", box.c[2])                # only the history mirror knows it
    box.push_tag("v1.0", box.advance())               # the installed commit's child, a lower number, no release
    box.cli("source-check", "s")
    assert box.status() == su.BEHIND
    assert box.cli("update", "s", "--yes") == 0
    assert box.head() == box.c[3]


@pytest.mark.parametrize("where", ["local", "mirror"], ids=["checkout", "history-mirror"])
def test_an_unread_tag_list_of_the_installed_commit_no_longer_matters(box, capsys, where):
    """STABLE-LANE R2 (was: "could not check", the floor needed the installed commit's tags): no tag list is read."""
    box.drop_tags("v2.7.0", "v2.8.0.7239fe8")
    box.push_tag("v2.0", box.c[2])
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    box.push_tag("v3.0", box.advance())               # a higher plain tag after it: forward once its tags are read
    setattr(box, f"fail_{where}_tags", True)
    box.cli("source-check", "s")
    assert box.status() == su.BEHIND
    assert box.cli("update", "s", "--yes") == 0
    assert box.head() == box.c[3]


def test_an_equal_version_after_the_installed_one_is_a_forward_move(box):
    box.drop_tags("v2.7.0", "v2.8.0.7239fe8")
    box.push_tag("v2.0", box.c[1])
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    assert box.head() == box.c[1]
    box.push_tag("2.0", box.c[2])                     # the same version on a later commit, no release
    assert box.cli("update", "s", "--yes") == 0       # the floor refuses only a LOWER version, as before
    assert box.head() == box.c[2]


def test_a_lower_plain_tag_after_an_older_release_is_the_target(box, capsys):
    """STABLE-LANE R2/X2 (was: held back by the floor): the plain tag nearest the tip after the release."""
    box.drop_tags("v2.7.0", "v2.8.0.7239fe8")
    box.push_tag("v0.5", box.c[0])
    box.release = "v0.5"                              # an older release, an ancestor
    box.push_tag("v2.0", box.c[1])
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    assert box.head() == box.c[1]                     # v2.0, a plain tag in the release's future
    box.push_tag("v1.0", box.c[2])                    # a lower-numbered plain tag after it
    assert box.cli("update", "s", "--yes") == 0
    assert box.head() == box.c[2]


def _v112_then_a_release_and_a_plain_tag_after_it(box):
    box.drop_tags("v2.7.0", "v2.8.0.7239fe8")
    box.push_tag("v112", box.c[0])
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0   # only v112 exists: c1
    box.push_tag("v1.4.0", box.c[1])
    box.release = "v1.4.0"
    box.push_tag("v1.4.1", box.c[2])                  # a tag after the release, not released yet: the target


def test_a_box_on_v112_is_offered_the_plain_tag_after_the_release(box, capsys):
    """STABLE-LANE R2/R3/X2 (was: the floor held it back and the release fallback stood in): v112 is no
    constraint; the plain tag after the release on the branch is every box's one target."""
    _v112_then_a_release_and_a_plain_tag_after_it(box)
    box.cli("source-check", "s")
    assert box.status() == su.BEHIND
    assert su.view(Paths(runtime_root=box.rt))["components"]["app"]["upstream_head"] == box.c[2]
    capsys.readouterr()
    assert box.cli("update", "s") == 0                # the dry run
    assert "app: update available" in capsys.readouterr().out
    assert box.cli("update", "s", "--yes") == 0
    assert box.head() == box.c[2]


def test_two_paths_of_one_remote_and_branch_take_one_target(box):
    """STABLE-LANE R3 (was: src/app took its release fallback, src/lib the remote's target)."""
    _v112_then_a_release_and_a_plain_tag_after_it(box)
    box.use(GH, lib=True)                             # src/lib of the same remote, not installed
    assert box.cli("update", "s", "--source", "stable", "--yes") == 0
    assert (box.head(), box.head(LIB)) == (box.c[2], box.c[2])


def test_an_unread_ancestry_of_the_installed_commit_reads_could_not_check(box, capsys):
    """STABLE-LANE P-2/N1 (was: the release fallback's ancestry): "does the checkout contain the target?" cannot be
    read in the mirror nor the checkout: could not check, never a move."""
    _v112_then_a_release_and_a_plain_tag_after_it(box)
    box.fail_ancestry_to = (box.c[0], "HEAD")         # "is X in the installed commit's past?" fails, mirror and checkout
    capsys.readouterr()
    assert box.cli("update", "s", "--yes") != 0
    out = capsys.readouterr().out
    assert "could not check" in out and "is not newer" not in out, out
    assert box.head() == box.c[0]
    box.cli("source-check", "s")
    assert box.status() == su.ERROR
    box.fail_ancestry_to = ""
    assert box.cli("update", "s", "--yes") == 0
    assert box.head() == box.c[2]


# ---- U6: one lane verdict per source (current / update available / update LHPC first / could not check) ----

def _versions_line(box, capsys, cid="app"):
    """The component's line of `lhpc status --versions` (local only)."""
    capsys.readouterr()
    box.cli("status", "--versions")
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.split()[:1] == [cid]]
    assert len(lines) == 1, lines
    return lines[0]


def _check_detail(box, capsys, cid="app"):
    """The component's detail of a public `lhpc source-check s`, and the whole output."""
    capsys.readouterr()
    box.cli("source-check", "s")
    out = capsys.readouterr().out
    lines = [ln.split(": ", 1)[1] for ln in out.splitlines() if ln.strip().startswith(f"{cid}: ")]
    assert len(lines) == 1, out
    return lines[0], out


def _install_pill(box, web):
    """The Installed-version pill of stack s, from the rendered stack body."""
    client = web(system=RealSystem(), manifest=box.manifest, paths=Paths(runtime_root=box.rt))
    doc = htmlq.parse(client.get("/stacks/s/body").get_data(as_text=True))
    pills = doc.within(doc.by_id("stack-install-s")).find("span", class_="ver")
    return " ".join(p.text.strip() for p in pills)


def test_a_dev_source_at_its_tip_reads_current_in_status_and_check(box, capsys):
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0
    assert box.head() == box.c[2]                    # the tip, not the pin
    detail = _check_detail(box, capsys)[0]
    line = _versions_line(box, capsys)
    assert "differs" not in line and "current" in line.split(), line   # RED before: status said "differs"
    assert detail == "current"


def test_a_stable_source_at_its_resolved_tag_reads_current_in_status_and_check(box, capsys):
    box.release = "v2.8.0.7239fe8"
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    assert box.head() == box.c[1]
    detail = _check_detail(box, capsys)[0]
    line = _versions_line(box, capsys)
    assert "differs" not in line and "current" in line.split(), line
    assert detail == "current"


def test_control_a_pinned_source_at_its_pin_reads_current_in_both(box, capsys):
    assert box.cli("install", "s", "--yes") == 0
    assert box.head() == box.c[0]
    assert _check_detail(box, capsys)[0] == "current"
    assert "current" in _versions_line(box, capsys).split()


def _status_src(box, capsys, cid="app"):
    """The `src` word of the component's line in `lhpc status s`."""
    capsys.readouterr()
    box.cli("status", "s")
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.split()[:1] == [cid]]
    assert len(lines) == 1, lines
    return lines[0].split(" src ", 1)[1].strip()


def _info_card(box, web):
    """The "Source / profile" row of stack s's info card, from the rendered stack body."""
    client = web(system=RealSystem(), manifest=box.manifest, paths=Paths(runtime_root=box.rt))
    doc = htmlq.parse(client.get("/stacks/s/body").get_data(as_text=True))
    card = doc.within(doc.by_id("stack-info-s"))
    rows = [card.within(tr).find("td")[0].text for tr in card.find("tr")
            if [th.text for th in card.within(tr).find("th")] == ["Source / profile"]]
    assert len(rows) == 1, rows
    return rows[0]


@pytest.mark.parametrize("lane", ["dev", "stable"])
def test_a_source_at_its_lane_target_reads_current_in_status_and_on_the_info_card(box, capsys, web, lane):
    box.release = "v2.8.0.7239fe8"
    assert box.cli("install", "s", "--source", lane, "--yes") == 0
    assert box.head() != box.c[0]                    # not at the pin
    assert _check_detail(box, capsys)[0] == "current"
    assert _status_src(box, capsys) == "current"                         # RED before: "differs"
    assert _info_card(box, web) == "current / installed-unvalidated"     # RED before: "differs / candidate-available"


def test_a_dev_source_behind_its_tip_offers_the_candidate_on_every_surface(box, capsys, web):
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0
    box.advance()
    assert _check_detail(box, capsys)[0] == "update available"
    assert "update available" in _versions_line(box, capsys)
    assert _status_src(box, capsys) == "update available"                # RED before: "differs"
    assert _info_card(box, web) == "update available / candidate-available"
    assert _install_pill(box, web) == "update available"


def test_a_source_not_yet_checked_reads_unchecked_not_a_candidate(box, capsys, web):
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0      # no source-check ran
    assert _status_src(box, capsys) == "unchecked"                       # RED before: "differs"
    assert _info_card(box, web) == "unchecked / installed-unvalidated"   # RED before: "differs / candidate-available"


def test_control_a_dirty_checkout_keeps_its_probe_fact_on_every_surface(box, capsys, web):
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0
    _check_detail(box, capsys)
    (box.dest / "f").write_text("local edit\n")
    assert _status_src(box, capsys) == "dirty"
    assert "dirty" in _versions_line(box, capsys).split()
    assert _info_card(box, web) == "dirty / locally-modified"


def _fail_branch_probe(monkeypatch):
    """`git ls-remote <remote> refs/heads/main` (the dev and pinned probe) fails; the stable lane's tag reads do not."""
    inner = backends.RealCommandRunner.run

    def run(self, argv, timeout, cwd=None, env=None):
        if argv[:2] == ["git", "ls-remote"] and argv[-1] == "refs/heads/main":
            return CommandResult(128, "", "fatal: unable to access the remote")
        return inner(self, argv, timeout, cwd=cwd, env=env)
    monkeypatch.setattr(backends.RealCommandRunner, "run", run)


def test_a_probe_that_fails_reads_could_not_check(box, capsys, web, monkeypatch):
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0
    _fail_branch_probe(monkeypatch)
    assert _check_detail(box, capsys)[0] == "could not check"     # RED before: "error"
    assert _install_pill(box, web) == "could not check"           # RED before: "check failed"


def test_an_update_beside_a_failed_check_leads_the_summary(box, capsys, monkeypatch):
    box.use(GH, lib=True)
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0
    assert box.cli("update", "lib", "--source", "stable", "--yes") == 0
    box.push_tag("v2.9.0", box.c[2])                 # lib (stable) has a verified update
    _fail_branch_probe(monkeypatch)                  # app (dev) cannot be checked
    detail, out = _check_detail(box, capsys, "lib")
    summary = out.splitlines()[0]
    # RED before: the summary led with "could not be checked" (errors first)
    assert 0 <= summary.find("update") < summary.find("could not be checked"), summary
    assert detail == "update available"


def _lhpc_upstream(box, git, make_repo, monkeypatch, pin=None, text=None, ahead=True):
    """A local LHPC checkout (HEAD ships this LHPC's manifest) and the self-update cache naming the head its last
    check fetched: a commit AHEAD of HEAD on a side branch whose shipped manifest pins `app` at `pin` (or holds
    `text`; `text=""` removes the file). `ahead=False`: the fetched head IS HEAD, its manifest pinning `pin`
    (a box whose own manifest differs from the shipped one). Returns the fetched head."""
    from lhpc.core import selfupdate
    rel, n = "lhpc/data/manifest.example.toml", 0
    while (box.rt.parent / f"lhpc-checkout-{n}").exists():          # each call: its own checkout
        n += 1
    repo = box.lhpc_repo = box.rt.parent / f"lhpc-checkout-{n}"
    pinned = lambda c: box.manifest.read_text().replace(f'pin_commit = "{box.c[0]}"', f'pin_commit = "{c}"')  # noqa: E731
    shipped = pinned(pin) if text is None else text
    if not ahead:
        head = make_repo(repo, {rel: shipped})
    else:
        make_repo(repo, {rel: pinned(box.c[0])})
        git(repo, "checkout", "-q", "-b", "up")
        (repo / "NEXT").write_text("the next LHPC\n")                  # never an empty commit
        git(repo, "add", "NEXT")
        if shipped == "":
            git(repo, "rm", "-q", rel)
        else:
            (repo / rel).write_text(shipped)
            git(repo, "add", rel)
        git(repo, "commit", "-qm", "the next LHPC")
        head = git(repo, "rev-parse", "HEAD")
        git(repo, "checkout", "-q", "-")
    monkeypatch.setattr(selfupdate, "repo_root", lambda: repo)
    _self_update_refresh(box, git, head)
    return head


def _self_update_refresh(box, git, head):
    """The self-update cache as one refresh writes it: the fetched head and this checkout's own HEAD beside it."""
    from lhpc.core import selfupdate
    selfupdate.write_cache(Paths(runtime_root=box.rt),
                           {"schema_version": selfupdate.CACHE_SCHEMA_VERSION,
                            "local": {"is_git": True, "head": git(box.lhpc_repo, "rev-parse", "HEAD")},
                            "upstream": {"ok": True, "upstream_head": head, "upstream_head_short": head[:9]}})


def test_a_pinned_source_whose_next_lhpc_pins_another_commit_reads_update_lhpc_first(box, capsys, git,
                                                                                    make_repo, monkeypatch, web):
    assert box.cli("install", "s", "--yes") == 0                 # at this LHPC's pin c1
    _lhpc_upstream(box, git, make_repo, monkeypatch, box.c[1])
    assert _check_detail(box, capsys)[0] == "update LHPC first"   # RED before: "up to date"
    # the same verdict on every reader while its evidence holds (today's pin and fetched LHPC passed to the rule)
    assert "update LHPC first" in _versions_line(box, capsys)
    assert _install_pill(box, web) == "update LHPC first"


def test_a_pinned_source_behind_its_own_pin_reads_update_available_beside_a_next_lhpc(box, capsys, git, make_repo,
                                                                                     monkeypatch):
    assert box.cli("install", "s", "--yes") == 0                 # at c1
    _lhpc_upstream(box, git, make_repo, monkeypatch, box.c[2])   # the next LHPC pins c3
    box.manifest.write_text(box.manifest.read_text().replace(f'pin_commit = "{box.c[0]}"', f'pin_commit = "{box.c[1]}"'))
    assert _check_detail(box, capsys)[0] == "update available"   # this LHPC pins c2: the update is here, not next


def test_a_summary_without_an_update_leads_with_lhpc_first_before_could_not_check(box, capsys, git, make_repo,
                                                                                   monkeypatch):
    box.use(GH, lib=True)
    assert box.cli("install", "s", "--yes") == 0                 # app and lib pinned at c1
    assert box.cli("update", "lib", "--source", "dev", "--yes") == 0
    _lhpc_upstream(box, git, make_repo, monkeypatch, box.c[1])   # app: update LHPC first
    _fail_branch_probe(monkeypatch)                              # lib (dev): could not check
    first = _check_detail(box, capsys, "lib")[1].splitlines()[0]
    assert "need LHPC updated first" in first and first.find("LHPC") < first.find("could not be checked"), first


def test_control_the_same_pin_upstream_gives_no_hint(box, capsys, git, make_repo, monkeypatch):
    assert box.cli("install", "s", "--yes") == 0
    _lhpc_upstream(box, git, make_repo, monkeypatch, box.c[0])
    assert _check_detail(box, capsys)[0] == "current"


def test_an_unreadable_upstream_manifest_gives_no_hint(box, capsys, git, make_repo, monkeypatch):
    assert box.cli("install", "s", "--yes") == 0
    _lhpc_upstream(box, git, make_repo, monkeypatch, text="")    # the fetched head ships no manifest
    assert _check_detail(box, capsys)[0] == "current"            # no hint, never "could not check"


def test_a_cached_head_not_ahead_of_this_checkout_gives_no_hint(box, capsys, git, make_repo, monkeypatch):
    """A self-update check older than the running checkout (it moved on since) names no next LHPC."""
    assert box.cli("install", "s", "--yes") == 0
    _lhpc_upstream(box, git, make_repo, monkeypatch, box.c[1])
    repo = box.lhpc_repo
    (repo / "later.txt").write_text("x\n")
    git(repo, "add", "later.txt")
    git(repo, "commit", "-qm", "the running checkout moved on, not over the cached head")
    assert _check_detail(box, capsys)[0] == "current"


def test_a_cached_head_equal_to_this_checkout_gives_no_hint(box, capsys, git, make_repo, monkeypatch):
    """G1 B4: the fetched head is the running checkout itself (nothing newer) while this box's manifest pins
    differently from the shipped one: no next LHPC exists, so no hint."""
    assert box.cli("install", "s", "--yes") == 0
    _lhpc_upstream(box, git, make_repo, monkeypatch, box.c[1], ahead=False)
    assert _check_detail(box, capsys)[0] == "current"            # RED before: "update LHPC first"


def test_the_update_plan_of_a_source_waiting_for_lhpc_says_update_lhpc_first(box, capsys, git, make_repo,
                                                                            monkeypatch):
    """`lhpc update s` (the plan, a live probe) prints the one label: the prerequisite is kept (G2-B1 B3)."""
    assert box.cli("install", "s", "--yes") == 0
    _lhpc_upstream(box, git, make_repo, monkeypatch, box.c[1])
    capsys.readouterr()
    box.cli("update", "s")
    assert "app: update LHPC first" in capsys.readouterr().out   # RED before: "app: upstream up-to-date"


def test_a_malformed_upstream_manifest_gives_no_hint(box, capsys, git, make_repo, monkeypatch):
    assert box.cli("install", "s", "--yes") == 0
    _lhpc_upstream(box, git, make_repo, monkeypatch, text="[[stack]\nid = broken\n")
    assert _check_detail(box, capsys)[0] == "current"


def test_a_second_check_of_one_service_reads_the_newer_self_update_check(box, git, make_repo, monkeypatch):
    """G1 B2: one service checks twice; the self-update check between them fetched an LHPC with another pin.
    The second check must read it (a service the web keeps for its background checks lives that long)."""
    assert box.cli("install", "s", "--yes") == 0
    svc = box.svc()
    _lhpc_upstream(box, git, make_repo, monkeypatch, box.c[0])
    svc.source_check("s")
    assert box.status() == su.UP_TO_DATE
    _lhpc_upstream(box, git, make_repo, monkeypatch, box.c[1])
    svc.source_check("s")
    assert box.status() == su.LHPC_FIRST                          # RED before: the first read was kept


def test_a_moved_manifest_pin_turns_a_stored_verdict_unchecked(box, capsys, git, make_repo, monkeypatch, web):
    """G1 B3: after the LHPC update applied the new pin (this checkout unchanged), the verdict stored against the
    old pin no longer describes the source: `status --versions` and the page read "unchecked" until a check."""
    assert box.cli("install", "s", "--yes") == 0
    _lhpc_upstream(box, git, make_repo, monkeypatch, box.c[1])
    assert _check_detail(box, capsys)[0] == "update LHPC first"
    box.manifest.write_text(box.manifest.read_text().replace(f'pin_commit = "{box.c[0]}"', f'pin_commit = "{box.c[1]}"'))
    line = _versions_line(box, capsys)
    assert "unchecked" in line.split(), line                      # RED before: "update LHPC first"
    assert _install_pill(box, web) == ""                          # the page: no lane pill, "unchecked"


def test_a_pinned_source_needs_no_remote_read(box, capsys, git, make_repo, monkeypatch):
    """G1 N1: the pinned lane's target is this LHPC's manifest pin, so its verdict is local: a remote that
    cannot be read does not hide "update LHPC first" (or "current") behind "could not check"."""
    assert box.cli("install", "s", "--yes") == 0
    _lhpc_upstream(box, git, make_repo, monkeypatch, box.c[1])
    _fail_branch_probe(monkeypatch)
    assert _check_detail(box, capsys)[0] == "update LHPC first"   # RED before: "could not check"


# ---- U6 gate-1 round 2: one rule for every stored verdict (head, manifest pin, the fetched LHPC) ----

def test_a_stored_verdict_reads_unchecked_once_the_self_update_check_fetched_another_lhpc(box, capsys, git,
                                                                                       make_repo, monkeypatch, web):
    """G1 R2 B1(A): "update LHPC first" stands on the self-update check that produced it. A later self-update check
    that fetched another LHPC (this one pins the same commit) leaves the stored verdict without its evidence:
    `status --versions` and the page read "unchecked" until a check, never the old hint."""
    assert box.cli("install", "s", "--yes") == 0
    _lhpc_upstream(box, git, make_repo, monkeypatch, box.c[1])
    assert _check_detail(box, capsys)[0] == "update LHPC first"
    _lhpc_upstream(box, git, make_repo, monkeypatch, box.c[0])   # the self-update check fetched again
    line = _versions_line(box, capsys)
    assert "unchecked" in line.split(), line                      # RED before: "update LHPC first"
    assert _install_pill(box, web) == ""                          # the page: no lane pill, "unchecked"
    assert _check_detail(box, capsys)[0] == "current"             # a check computes it again


def test_a_verdict_stored_before_u6_reads_unchecked(box, capsys, web):
    """G1 R2 B1(B): an entry without the evidence its verdict needs (written before one verdict per lane: no
    manifest pin, no fetched LHPC) is not shown as a verdict: "unchecked" until the next check."""
    assert box.cli("install", "s", "--yes") == 0
    su.record(Paths(runtime_root=box.rt), {"app": {"remote": GH, "source_path": REL, "local_head_at_check": box.c[0],
                                                   "upstream_head": box.c[0], "status": su.UP_TO_DATE}})
    line = _versions_line(box, capsys)
    assert "unchecked" in line.split(), line                      # RED before: "current"
    assert _install_pill(box, web) == ""                          # RED before: "current"


# ---- G2-B1: a stored verdict stands only on every input it was computed from (one lane key) ----

def _readers(box, capsys, web):
    """The verdict word of `lhpc status`, `status --versions` and the info card (its source half)."""
    return (_status_src(box, capsys), _versions_line(box, capsys).split()[1], _info_card(box, web).split(" / ")[0])


def _pinned_at_the_dev_tip_waiting_for_lhpc(box, capsys, git, make_repo, monkeypatch):
    """`app` pinned at c3, which is also the dev tip; the fetched next LHPC pins c2: "update LHPC first"."""
    _lhpc_upstream(box, git, make_repo, monkeypatch, box.c[1])
    box.manifest.write_text(box.manifest.read_text().replace(f'pin_commit = "{box.c[0]}"', f'pin_commit = "{box.c[2]}"'))
    assert box.cli("install", "s", "--yes") == 0
    assert box.head() == box.c[2] and box.selector() == "pinned"
    assert _check_detail(box, capsys)[0] == "update LHPC first"


def test_a_pinned_verdict_reads_unchecked_once_the_source_follows_dev_at_the_same_head(box, capsys, git, make_repo,
                                                                                         monkeypatch, web):
    _pinned_at_the_dev_tip_waiting_for_lhpc(box, capsys, git, make_repo, monkeypatch)
    assert box.cli("update", "s", "--source", "dev", "--yes") == 0
    assert box.head() == box.c[2] and box.selector() == "dev"         # the head, the pin and the fetched LHPC stay
    assert _readers(box, capsys, web) == ("unchecked",) * 3            # RED before: "update LHPC first"
    assert _check_detail(box, capsys)[0] == "current"                  # the dev lane's own verdict


def test_a_pinned_verdict_reads_unchecked_once_the_running_lhpc_moved_beside_the_fetched_one(box, capsys, git,
                                                                                               make_repo,
                                                                                               monkeypatch, web):
    _pinned_at_the_dev_tip_waiting_for_lhpc(box, capsys, git, make_repo, monkeypatch)
    repo = box.lhpc_repo                                               # a commit beside the fetched head
    (repo / "BESIDE").write_text("another LHPC\n")
    git(repo, "add", "BESIDE")
    git(repo, "commit", "-qm", "beside")
    _self_update_refresh(box, git, git(repo, "rev-parse", "up"))           # the next refresh records it
    assert _readers(box, capsys, web) == ("unchecked",) * 3            # RED before: "update LHPC first"
    assert _check_detail(box, capsys)[0] == "current"                  # the fetched head is no newer LHPC now


def test_a_manual_lhpc_move_shows_after_the_next_check(box, capsys, git, make_repo, monkeypatch, web):
    """The readers never probe the LHPC checkout (a GET): a hand move without a self-update keeps the stored
    verdict (docs/provenance.md says so); the next check reads the moved checkout."""
    _pinned_at_the_dev_tip_waiting_for_lhpc(box, capsys, git, make_repo, monkeypatch)
    repo = box.lhpc_repo                                               # moved by hand: the cache stays
    (repo / "BESIDE").write_text("another LHPC\n")
    git(repo, "add", "BESIDE")
    git(repo, "commit", "-qm", "beside")
    assert _status_src(box, capsys) == "update LHPC first"
    assert "update LHPC first" in _versions_line(box, capsys) and _install_pill(box, web) == "update LHPC first"
    assert _check_detail(box, capsys)[0] == "current"                  # the checkout moved since that refresh
    assert _readers(box, capsys, web) == ("current",) * 3


def test_a_dev_verdict_reads_unchecked_after_a_saved_remote_override(box, capsys, web):
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0
    assert _check_detail(box, capsys)[0] == "current"
    (box.rt / "config" / "local.toml").write_text(f'[remotes]\napp = "{OTHER}"\n')
    assert _readers(box, capsys, web) == ("unchecked",) * 3            # RED before: "current" (another remote)


def test_a_remote_override_saved_during_the_check_reads_unchecked(box, capsys, monkeypatch, web):
    """The key is read before the probe: an input saved while the check reads the remote never stamps its verdict."""
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0
    inner = backends.RealCommandRunner.run

    def run(self, argv, timeout, cwd=None, env=None):
        if argv[:2] == ["git", "ls-remote"]:                           # saved while the check reads the remote
            (box.rt / "config" / "local.toml").write_text(f'[remotes]\napp = "{OTHER}"\n')
        return inner(self, argv, timeout, cwd=cwd, env=env)
    monkeypatch.setattr(backends.RealCommandRunner, "run", run)
    assert _check_detail(box, capsys)[0] == "current"                  # against the remote it read
    assert _readers(box, capsys, web) == ("unchecked",) * 3            # RED before: "current" (the new remote's key)


def test_a_stable_verdict_reads_unchecked_after_a_saved_remote_override(box, capsys, web):
    box.release = "v2.8.0.7239fe8"
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    assert _check_detail(box, capsys)[0] == "current"
    (box.rt / "config" / "local.toml").write_text(f'[remotes]\napp = "{OTHER}"\n')
    assert _readers(box, capsys, web) == ("unchecked",) * 3            # RED before: "current" (another remote)


def test_a_dev_verdict_reads_unchecked_once_the_manifest_follows_another_branch(box, capsys, web):
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0
    assert _check_detail(box, capsys)[0] == "current"
    box.side(box.c[2], "next")
    box.manifest.write_text(box.manifest.read_text().replace('branch = "main"', 'branch = "next"'))
    assert _readers(box, capsys, web) == ("unchecked",) * 3            # RED before: "current" (another branch)


@pytest.mark.parametrize("key", ["another lane", 7])
def test_a_stored_verdict_with_another_or_a_malformed_key_reads_unchecked(box, capsys, web, key):
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0
    assert _check_detail(box, capsys)[0] == "current"
    cache = box.rt / "state" / "stackupdates.json"
    data = json.loads(cache.read_text())
    data["components"]["app"]["lane_key"] = key
    cache.write_text(json.dumps(data))
    assert _readers(box, capsys, web) == ("unchecked",) * 3            # RED before: "current"


def test_a_component_without_a_source_is_listed_by_status_versions(box, capsys):
    """G1 R2 B2 (pinned, green before): `status --versions` reads a component's pin only behind its source check;
    a component without a source is skipped, the command succeeds."""
    box.manifest.write_text(box.manifest.read_text() + '[[stack.component]]\nid = "tool"\nname = "tool"\n'
                            'kind = "service"\nrun_argv = ["true"]\nreadiness = "process"\n')
    assert box.cli("install", "s", "--yes") == 0
    capsys.readouterr()
    assert box.cli("status", "--versions") == 0
    out = capsys.readouterr().out
    assert any(ln.split()[:1] == ["app"] for ln in out.splitlines()) and "tool " not in out, out


# ---- G2 class sweep (U6): a branch is read by its exact name, "unknown" stands on its inputs ----

def test_a_dev_auto_install_freezes_its_branch_by_its_exact_name(box):
    """The auto-install plan freezes one commit per dev group (`_frozen_ref`); a plain install clones the branch."""
    box.side(box.c[0], "feature/main")                                 # its name ends like the branch
    assert box.cli("auto-install", "--source", "dev", "--yes") == 0
    assert box.head() == box.c[2]                                      # RED before: the feature/main commit


def test_a_dev_check_reads_its_branch_by_its_exact_name(box, capsys):
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0
    box.side(box.c[0], "feature/main")
    assert _check_detail(box, capsys)[0] == "current"                  # RED before: "update available"


# ---- `dev_branch`: the dev lane follows its own branch; `branch` stays the release line (pin, stable, history) ----

def _develop(box, git):
    """Upstream `develop` beside main: one commit from c3 carrying a plain tag v2.9.0 that main's line never reaches
    (so a stable read of develop would pick it, main's stable target is v2.7.0 = c1); `b.dev()` adds a commit."""
    d1 = box.side(box.c[2], "develop")
    box.push_tag("v2.9.0", d1)

    def dev():
        git(box.work, "checkout", "-q", "develop")
        (box.work / "g").write_text("next\n")
        git(box.work, "commit", "-qam", "next on develop")
        git(box.work, "push", "-q", "origin", "develop")
        sha = git(box.work, "rev-parse", "HEAD")
        git(box.work, "checkout", "-q", "main")
        return sha
    box.dev = dev
    box.use(GH, dev_branch="develop")
    return d1


def test_the_dev_lane_clones_checks_and_updates_its_dev_branch(box, git, capsys):
    d1 = _develop(box, git)
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0
    assert box.head() == d1                                            # RED before: c3, main's tip
    assert git(box.dest, "rev-parse", "--abbrev-ref", "HEAD") == "develop"
    assert _check_detail(box, capsys)[0] == "current"                  # the check reads develop's tip
    d2 = box.dev()
    assert _check_detail(box, capsys)[0] == "update available"
    assert box.cli("update", "s", "--yes") == 0                        # a bare update stays on dev: develop's tip
    assert box.head() == d2 and box.selector() == "dev"


def test_the_pinned_and_stable_lanes_keep_the_release_line_beside_a_dev_branch(box, git, capsys):
    _develop(box, git)
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    assert box.head() == box.c[0]                                      # v2.7.0 on main, never develop's v2.9.0
    assert _check_detail(box, capsys)[0] == "current"
    assert box.cli("update", "s", "--yes") == 0                        # a bare update stays on main's stable target
    assert box.head() == box.c[0] and box.selector() == "stable"
    assert box.cli("update", "s", "--source", "pinned", "--yes") == 0
    assert box.head() == box.c[0]


def test_a_dev_auto_install_moves_forward_on_the_dev_branch(box, git):
    """Auto-install's "never back or sideways" check (`keeps`) places a dev target on the dev branch's history."""
    d1 = _develop(box, git)
    assert box.cli("auto-install", "--source", "dev", "--yes") == 0 and box.head() == d1
    d2 = box.dev()
    assert box.cli("auto-install", "--source", "dev", "--yes") == 0
    assert box.head() == d2                                            # RED before: kept at d1 ("could not check")


def test_an_unavailable_dev_branch_is_named_and_the_install_falls_back_to_the_pin(box, capsys):
    box.use(GH, dev_branch="gone")
    capsys.readouterr()
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0
    out = capsys.readouterr().out
    assert "selector unavailable" in out and "'gone'" in out, out      # names the branch (the owner row's form)
    assert box.head() == box.c[0] and box.selector() == "pinned", out  # the fallback: the pin (RED before: c3)


def test_a_dev_auto_install_freezes_the_dev_branch(box, git):
    """`_frozen_ref` (the auto-install dev plan, the binary -> dev switch) asks for `refs/heads/<dev_branch>`."""
    d1 = _develop(box, git)
    box.git_calls.clear()
    assert box.cli("auto-install", "--source", "dev", "--yes") == 0
    assert box.head() == d1                                            # RED before: c3
    asked = [a[-1] for a in box.git_calls if a[:2] == ["git", "ls-remote"]]
    assert "refs/heads/develop" in asked and "refs/heads/main" not in asked, asked


def test_a_dev_verdict_reads_unchecked_once_the_dev_branch_changes(box, git, capsys, web):
    """The verdict's lane key names the dev lane's branch (`lane_key`)."""
    _develop(box, git)
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0
    assert _check_detail(box, capsys)[0] == "current"
    box.side(box.c[2], "next")
    box.use(GH, dev_branch="next")
    assert _readers(box, capsys, web) == ("unchecked",) * 3            # RED before: "current" (another branch)


def test_a_dev_checkout_on_the_old_branch_moves_to_the_dev_branch_on_a_dev_update(box, git, capsys):
    """A box whose dev checkout was cloned from `branch` before the source named a `dev_branch` (the lane move needs
    no special handling): the check reads develop's tip, and a dev update re-clones onto develop."""
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0
    assert git(box.dest, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    d1 = _develop(box, git)
    assert _check_detail(box, capsys)[0] == "update available"         # c3 lacks develop's d1
    assert box.cli("update", "s", "--source", "dev", "--yes") == 0
    assert box.head() == d1 and git(box.dest, "rev-parse", "--abbrev-ref", "HEAD") == "develop"


def test_a_dev_checkout_on_the_old_branch_beside_a_diverged_dev_branch_moves_on_an_explicit_dev_update(box, git, capsys):
    """The real upstream's topology (plan A1: master and develop diverged): the box's dev checkout is on `branch`'s tip,
    which the dev branch never contains. Check cannot place it (the dev lane's history is the dev branch's), auto-install
    keeps it and names the step (never sideways), and `update --source dev` moves it onto the dev branch."""
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0
    assert box.head() == box.c[2] and git(box.dest, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    d1 = box.side(box.c[1], "develop")                                 # from c2: c3 is not on develop
    box.use(GH, dev_branch="develop")
    assert _check_detail(box, capsys)[0] == "could not check"
    capsys.readouterr()
    assert box.cli("auto-install", "--source", "dev", "--yes") == 0
    out = capsys.readouterr().out
    assert box.head() == box.c[2] and "[kept] src/app" in out and "--source dev" in out, out   # kept, its step named
    assert box.cli("update", "s", "--source", "dev", "--yes") == 0
    assert box.head() == d1 and git(box.dest, "rev-parse", "--abbrev-ref", "HEAD") == "develop"
    assert box.selector() == "dev" and _check_detail(box, capsys)[0] == "current"


def test_an_unknown_verdict_reads_unchecked_once_the_source_is_installed(box, capsys, web):
    assert _check_detail(box, capsys)[0] == "unknown"                  # not installed: nothing to compare
    assert box.cli("install", "s", "--yes") == 0
    assert _readers(box, capsys, web) == ("unchecked",) * 3            # RED before: "unknown"


def test_an_unknown_verdict_reads_unchecked_once_the_invalid_remote_override_is_gone(box, capsys, web):
    assert box.cli("install", "s", "--yes") == 0
    local = box.rt / "config" / "local.toml"
    local.write_text('[remotes]\napp = "--upload-pack=evil"\n')
    assert _check_detail(box, capsys)[0] == "unknown"                  # an invalid override: nothing to compare
    local.write_text("")
    assert _readers(box, capsys, web) == ("unchecked",) * 3            # RED before: "unknown"


def test_the_stack_page_words_an_unknown_verdict_as_every_reader(box, capsys, web):
    """One wording for one verdict: the Installed-version pill says what `lhpc status` says."""
    assert box.cli("install", "s", "--yes") == 0
    (box.rt / "config" / "local.toml").write_text('[remotes]\napp = "--upload-pack=evil"\n')
    assert _check_detail(box, capsys)[0] == "unknown"
    client = web(system=RealSystem(), manifest=box.manifest, paths=Paths(runtime_root=box.rt))
    doc = htmlq.parse(client.get("/stacks/s/body").get_data(as_text=True))
    words = " ".join(doc.within(doc.by_id("stack-install-s")).text.split())
    assert _status_src(box, capsys) == "unknown"
    assert "Installed version: unknown" in words, words                # RED before: "no remote"


@pytest.mark.parametrize("ref, out, sha", [
    ("main", f"{'1' * 40}\trefs/heads/feature/main\n{'2' * 40}\trefs/heads/main\n", "2" * 40),   # the exact name only
    ("main", f"{'1' * 40}\trefs/heads/feature/main\n", ""),                                    # no such branch
    ("main", "not-a-sha\trefs/heads/main\n", ""),                                              # an answer, no commit
    ("HEAD", f"{'3' * 40}\tHEAD\n{'4' * 40}\trefs/heads/HEAD\n", "3" * 40)])
def test_a_remote_tip_is_the_commit_of_the_exact_name(ref, out, sha):
    from lhpc.core import stable_lane
    asked = []

    def run(argv, timeout):
        asked.append(argv)
        return CommandResult(0, out, "")
    assert stable_lane.remote_tip(run, GH, ref, 5.0) == sha
    assert asked == [["git", "ls-remote", GH, "HEAD" if ref == "HEAD" else "refs/heads/main"]]
    assert stable_lane.remote_tip(lambda argv, timeout: CommandResult(128, out, "fatal"), GH, ref, 5.0) == ""


def _sweep(box, capsys):
    """What `lhpc source-check --json` prints on the box (real git), as the self-update's sweep receives it."""
    capsys.readouterr()
    rc = box.cli("source-check", "--json")
    return CommandResult(rc, capsys.readouterr().out, "")


def test_a_stack_that_needs_lhpc_updated_first_is_named_with_the_prerequisite(
        box, capsys, git, make_repo, monkeypatch, swept_update):
    # app sits at this LHPC's pin; the fetched next LHPC (still ahead of the running checkout) pins another commit.
    assert box.cli("install", "s", "--yes") == 0
    _lhpc_upstream(box, git, make_repo, monkeypatch, box.c[1])
    sweep = _sweep(box, capsys)
    data = json.loads(sweep.stdout)["data"]
    assert data["counts"][su.LHPC_FIRST] == 1 and data["counts"][su.BEHIND] == 0, sweep
    details = swept_update(sweep)
    assert "Stacks that need LHPC updated first: s (lhpc self-update --apply)." in details, details
    assert (data["stacks_lhpc_first"], data["stacks_behind"], data["stacks_unchecked"]) == (["s"], [], []), sweep


def test_a_stack_behind_and_one_waiting_for_lhpc_are_both_named_update_available_first(
        box, capsys, git, make_repo, monkeypatch, swept_update):
    tool = ('[[stack]]\nid = "t"\nname = "t"\nmain = "tool"\n[[stack.component]]\nid = "tool"\nname = "tool"\n'
            'kind = "service"\nrun_argv = ["true"]\nreadiness = "process"\n[stack.component.source]\n'
            f'path = "src/tool"\nremote = "{GH}"\nbranch = "main"\npin_commit = "{{}}"\n')
    box.manifest.write_text(box.manifest.read_text() + tool.format(box.c[0]))
    assert box.cli("install", "s", "--yes") == 0 and box.cli("install", "t", "--yes") == 0     # both at c1
    _lhpc_upstream(box, git, make_repo, monkeypatch, box.c[1])                 # s: update LHPC first
    box.use(GH)
    box.manifest.write_text(box.manifest.read_text() + tool.format(box.c[1]))  # t: this LHPC pins c2
    sweep = _sweep(box, capsys)
    data = json.loads(sweep.stdout)["data"]
    assert data["counts"][su.LHPC_FIRST] == 1 and data["stacks_behind"] == ["t"], sweep
    details = swept_update(sweep)
    assert [d for d in details if "Stacks" in d] == [
        "Stacks with an update: t. Stacks that need LHPC updated first: s (lhpc self-update --apply)."], details
    assert data["stacks_lhpc_first"] == ["s"], sweep


# ---- STABLE-LANE (plan v10): "the latest release or tag on the current branch"; every lane's badge and move ----------

def _run(box, capsys, *argv):
    """`(rc, output)` of one lhpc command on the box."""
    capsys.readouterr()
    rc = box.cli(*argv)
    return rc, capsys.readouterr().out


def _rewind(box, git, at):
    """The upstream force-pushes its main back to `at`: the later commits leave every ref."""
    git(box.work, "reset", "-q", "--hard", at)
    git(box.work, "push", "-q", "-f", "origin", "main")


def _local_commit(box, git):
    """A commit made in the installed checkout itself, never pushed; its sha."""
    (box.dest / "local.txt").write_text("mine\n")
    git(box.dest, "add", "local.txt")
    git(box.dest, "commit", "-qm", "mine")
    return git(box.dest, "rev-parse", "HEAD")


def _branch(box, name, which=-1):
    """The manifest's branch of the `which`-th source (-1: the last one written) becomes `name`."""
    parts = box.manifest.read_text().split('branch = "main"')
    which = which % (len(parts) - 1)
    box.manifest.write_text('branch = "main"'.join(parts[:which + 1]) + f'branch = "{name}"'
                            + 'branch = "main"'.join(parts[which + 1:]))


def test_a_newer_tag_on_another_branch_is_not_the_target(box):
    box.push_tag("v3.0.0", box.side(box.c[2]))
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    assert box.head() == box.c[0]                    # RED before: v3.0.0 on the side branch


def test_tags_on_two_lines_resolve_to_the_nearest_one_on_the_branch(box):
    box.push_tag("v3.0.0", box.side(box.c[0]))       # beside main's later commits
    box.push_tag("v2.9.0", box.c[2])
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    assert box.head() == box.c[2]                    # RED before: "not one line of history", refused


def test_a_forward_tag_with_a_lower_number_is_offered_and_installed(box):
    from lhpc.core import stable_lane
    box.push_tag("v3.0.0", box.c[0])
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    box.push_tag("v2.9.0", box.c[2])
    box.push_tag("v2.8.5", box.c[2])                 # two plain tags on the target: its label names the highest
    box.cli("source-check", "s")
    assert box.status() == su.BEHIND                 # RED before: the floor (v3.0.0 installed) said "not newer"
    assert box.cli("update", "s", "--yes") == 0
    assert box.head() == box.c[2]
    svc = box.svc()
    ref = stable_lane.resolve(svc._system.runner.run, GH, "main", svc._paths)
    assert (ref.sha, ref.label) == (box.c[2], f"stable v2.9.0 @ {box.c[2][:9]}")


def test_a_tag_reached_only_through_a_merged_side_branch_is_not_the_target(box, git):
    box.push_tag("v3.0.0", box.side(box.c[2], "feature"))
    git(box.work, "merge", "-q", "--no-ff", "-m", "merge feature", "feature")
    git(box.work, "push", "-q", "origin", "main")
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    assert box.head() == box.c[0]                    # RED before: v3.0.0, reached through the merge


def test_no_version_tag_on_the_branch_is_its_tip(box):
    box.drop_tags("v2.7.0")                          # the suffixed v2.8.0.7239fe8 never counts
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    assert box.head() == box.c[2]


def test_a_release_and_a_tag_on_one_commit_carry_the_release_label(box):
    from lhpc.core import stable_lane
    box.push_tag("v2.9.0", box.c[2])
    box.push_tag("spring", box.c[2])
    box.release = "spring"
    svc = box.svc()
    ref = stable_lane.resolve(svc._system.runner.run, GH, "main", svc._paths)
    assert (ref.sha, ref.label.split(" @")[0], ref.released) == (box.c[2], "stable spring", True)


def test_an_installed_local_commit_moves_with_the_own_changes_warning(box, capsys, git):
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    mine = _local_commit(box, git)
    box.push_tag("v2.9.0", box.c[2])
    rc, out = _run(box, capsys, "update", "s", "--source", "stable")
    assert rc == 0 and f"the installed commit {mine[:9]} {OWN} 1 commit(s) only this checkout has, not recoverable " \
        f"by LHPC: {mine[:7]} mine; to keep them, push or copy them first" in out, out             # R-2: listed
    assert box.head() == mine                        # RED before: refused, not in the published history
    rc, out = _run(box, capsys, "update", "s", "--source", "stable", "--yes")
    assert rc == 0 and OWN in out and box.head() == box.c[2], out                # R11: the confirmed move overwrites
    assert source_registry.read_record(Paths(runtime_root=box.rt), REL).resolved_commit == box.c[2]


def test_a_lane_switch_back_installs_with_the_back_warning(box, capsys):
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0
    rc, out = _run(box, capsys, "update", "s", "--source", "pinned")
    assert rc == 0 and "is older than the installed version" in out, out     # RED before: no warning
    assert "if the stack fails: remove it, reinstall Known working" in out, out
    rc, out = _run(box, capsys, "update", "s", "--source", "pinned", "--yes")
    assert rc == 0 and "older than the installed version" in out and box.head() == box.c[0], out


def test_a_lane_switch_sideways_installs_with_the_sideways_warning(box, capsys):
    rel = box.side(box.c[1], "release")
    box.push_tag("v3.0.0", rel)
    box.release = "v3.0.0"                           # a release on another branch: the target
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    assert box.head() == rel
    rc, out = _run(box, capsys, "update", "s", "--source", "dev", "--yes")
    assert rc == 0 and "is on another line than the installed version" in out, out   # RED before: no warning
    assert box.head() == box.c[2]


def test_the_lane_switch_warning_is_on_the_web_confirm_page(box, web, csrf):
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0
    client = web(system=RealSystem(), manifest=box.manifest, paths=Paths(runtime_root=box.rt))
    page = client.post("/action", data={"_csrf": csrf(client), "op": "update", "target": "s",
                                        "source": "pinned"}).get_data(as_text=True)
    assert "is older than the installed version" in page    # RED before: no warning before Confirm
    assert box.head() == box.c[2]


def test_a_changed_manifest_branch_reads_unchecked_once(box, capsys):
    box.side(box.c[2], "next")
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    box.cli("source-check", "s")
    assert box.status() == su.UP_TO_DATE
    _branch(box, "next")
    assert "unchecked" in _versions_line(box, capsys).split()   # RED before: the old branch's verdict stands


def test_an_installed_commit_force_pushed_away_moves_with_the_own_changes_warning(box, capsys, git):
    box.drop_tags("v2.7.0")                          # stable: the branch tip
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    assert box.head() == box.c[2]
    _rewind(box, git, box.c[1])
    new = box.advance()                              # main: c1, c2, new; c3 is in no ref
    rc, out = _run(box, capsys, "update", "s", "--yes")
    assert rc == 0 and f"the installed commit {box.c[2][:9]} is not on the configured branch or a tag upstream" in out, out   # RED before: refused
    assert box.head() == new


def test_a_release_on_another_branch_is_the_target(box):
    rel = box.side(box.c[1], "release")
    box.push_tag("v3.0.0", rel)
    box.release = "v3.0.0"
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    assert box.head() == rel


def test_without_releases_a_suffixed_tag_is_never_the_target(box):
    box.push_tag("v2.9.0.d5f1619", box.c[2])
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    assert box.head() == box.c[0]


def test_a_manifest_branch_the_remote_lacks_is_refused_by_name(box, capsys):
    _branch(box, "gone")
    rc, out = _run(box, capsys, "install", "s", "--source", "stable", "--yes")
    assert rc != 0 and f"branch 'gone' is not on {GH}: refused; use --source pinned" in out, out   # RED before: c1
    assert not box.dest.exists()


def test_two_sources_of_one_remote_on_two_branches_get_two_targets(box):
    nxt = box.side(box.c[2], "next")
    box.push_tag("v3.0.0", nxt)
    box.use(GH, lib=True)
    _branch(box, "next")                             # src/lib follows `next`, src/app `main`
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    assert (box.head(), box.head(LIB)) == (box.c[0], nxt)   # RED before: one target per remote (nxt for both)


def test_one_source_path_on_two_branches_is_refused_and_nothing_changes(box, capsys):
    box.side(box.c[2], "next")
    box.use(GH, lib=True, lib_path=REL)
    _branch(box, "next")
    from lhpc.core.manifest import ManifestError
    with pytest.raises(ManifestError, match="share source path"):     # refused at load, before any change
        box.cli("install", "s", "--source", "stable", "--yes")
    assert not box.dest.exists()


def test_the_plans_source_identity_holds_the_branch(box):
    """B2: the plan's own identity of a shared path names the branch (the manifest refuses that shape at load, so
    the identity is reached here directly)."""
    box.use(GH, lib=True, lib_path=REL)
    svc = box.svc()
    (st,) = svc.stacks()
    app, lib = st.components
    lib = dataclasses.replace(lib, source=dataclasses.replace(lib.source, branch="next"))
    groups, conflicts = svc._plan_source_groups([(st, app), (st, lib)], "pinned")
    assert groups is None and "incompatible source identities" in conflicts[0], conflicts


def test_an_installed_commit_beside_the_target_moves_and_reads_update_available(box, capsys):
    rel = box.side(box.c[1], "release")
    box.push_tag("v3.0.0", rel)
    box.release = "v3.0.0"
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    box.push_tag("v3.1.0", box.c[2])
    box.release = "v3.1.0"                           # openhop-shaped: the new release is on main, beside rel
    box.cli("source-check", "s")
    assert box.status() == su.BEHIND                 # RED before: beside -> "could not check"
    rc, out = _run(box, capsys, "update", "s", "--yes")
    assert rc == 0 and "is on another line than the installed version" in out and box.head() == box.c[2], out


def test_an_old_all_branches_mirror_never_makes_a_commit_published(box, capsys, git):
    import hashlib
    feat = box.side(box.c[2], "feat")
    box.push_tag("v3.0.0", feat)
    box.release = "v3.0.0"
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0 and box.head() == feat
    old = box.rt / "state" / "stable-history" / (hashlib.sha256(GH.encode()).hexdigest()[:16] + ".git")
    git(box.rt, "init", "-q", "--bare", str(old))
    git(old, "fetch", "-q", git(box.work, "remote", "get-url", "origin"), "+refs/heads/*:refs/heads/*")
    git(box.work, "push", "-q", "origin", "--delete", "feat")
    box.drop_tags("v3.0.0")
    box.release = "404"                              # the old layout still holds `feat`; the lane's mirror never
    rc, out = _run(box, capsys, "update", "s", "--source", "stable", "--yes")
    assert rc == 0 and f"the installed commit {feat[:9]} is not on the configured branch or a tag upstream" in out and box.head() == box.c[0], out


def test_a_plain_tag_after_the_release_on_the_branch_is_the_target(box):
    box.push_tag("v2.9.0", box.c[2])
    box.release = "v2.7.0"
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    assert box.head() == box.c[2]


def test_a_suffixed_or_other_branch_tag_after_the_release_leaves_the_release(box):
    box.push_tag("v3.0.0", box.side(box.c[2]))
    box.push_tag("v2.9.0.d5f1619", box.c[2])
    box.release = "v2.7.0"
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    assert box.head() == box.c[0]                    # RED before: v3.0.0 on the side branch, in the release's future


def test_a_failed_release_read_refuses_a_first_install(box, capsys):
    box.release = "429"
    rc, out = _run(box, capsys, "install", "s", "--source", "stable", "--yes")
    assert rc != 0 and "releases could not be checked — try again later" in out, out   # RED before: installed c1
    assert not box.dest.exists()


def test_a_local_commit_on_the_target_is_kept_by_a_bare_update_and_moved_by_a_named_one(box, capsys, git):
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    mine = _local_commit(box, git)
    rc, out = _run(box, capsys, "update", "s", "--yes")
    assert rc == 0 and box.head() == mine and "warning" not in out, out   # RED before: refused, not published
    rc, out = _run(box, capsys, "update", "s", "--source", "stable", "--yes")
    assert rc == 0 and OWN in out and box.head() == box.c[0], out


def test_a_releases_404_is_no_release_only_from_a_visible_repository(box, capsys):
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0   # 404 from a visible repo: the tags decide
    assert box.head() == box.c[0]
    box.push_tag("v2.9.0", box.c[2])
    box.repo = "404"                                 # the API shows no repository: hidden or private
    rc, out = _run(box, capsys, "update", "s", "--yes")
    assert rc != 0 and "releases could not be checked — try again later" in out, out   # RED before: moved to c3
    assert box.head() == box.c[0]


def test_a_failed_history_read_is_could_not_check_never_a_warning(box, capsys):
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    box.push_tag("v2.9.0", box.c[2])
    box.fail_ancestry = True
    rc, out = _run(box, capsys, "update", "s", "--source", "stable", "--yes")
    assert rc != 0 and "could not check" in out and "warning" not in out and box.head() == box.c[0], out


def test_a_shallow_dev_checkout_after_a_rewind_the_mirror_saw_keeps_its_commit(box, capsys, git):
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0
    box.cli("source-check", "s")                     # the mirror now holds c3
    _rewind(box, git, box.c[1])
    box.cli("source-check", "s")
    assert box.status() == su.UP_TO_DATE             # RED before: "update available" (any difference)
    for argv in (("update", "s"), ("update", "s", "--yes")):
        rc, out = _run(box, capsys, *argv)
        assert rc == 0 and "not newer" in out and box.head() == box.c[2], out


def test_a_shallow_dev_checkout_after_a_rewind_the_mirror_never_saw_is_could_not_check(box, capsys, git):
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0
    _rewind(box, git, box.c[1])
    shutil.rmtree(box.rt / "state" / "stable-history-v2", ignore_errors=True)   # a new mirror: c3 never fetched
    box.cli("source-check", "s")
    assert box.status() == su.ERROR                  # RED before: "update available"
    rc, out = _run(box, capsys, "update", "s", "--yes")
    assert rc != 0 and "could not check" in out and box.head() == box.c[2], out


def test_a_shallow_checkout_with_a_local_commit_and_no_target_is_could_not_check(box, git):
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0
    _local_commit(box, git)
    box.advance()
    box.cli("source-check", "s")
    assert box.status() == su.ERROR                  # RED before: "update available" from a differing head


def test_a_known_working_checkout_ahead_of_its_pin_goes_back_only_by_name(box, capsys, git, web):
    assert box.cli("install", "s", "--yes") == 0     # Known working: the pin c1, a full clone
    git(box.dest, "checkout", "-q", box.c[1])
    box.cli("source-check", "s")
    assert box.status() == su.UP_TO_DATE             # RED before: "update available" (any difference)
    assert _status_src(box, capsys) == "ahead of the pin"   # P-3 = A+: no badge, the status says so
    assert "ahead of the pin" in _versions_line(box, capsys)
    assert "ahead of the pin" in _info_card(box, web)
    rc, out = _run(box, capsys, "source-check", "s", "--json")
    assert json.loads(out)["data"]["stacks_behind"] == [], out          # the U5 lists: not "with an update"
    rc, out = _run(box, capsys, "update", "s", "--yes")
    assert rc == 0 and "not newer" in out and box.head() == box.c[1], out
    rc, out = _run(box, capsys, "update", "s", "--source", "pinned", "--yes")
    assert rc == 0 and "older than the installed version" in out and box.head() == box.c[0], out


@pytest.mark.parametrize("lane", ["pinned", "stable"])
@pytest.mark.parametrize("case, badge", [("equal", False), ("older", False), ("newer", True), ("mine", False),
                                         ("mine_moved", True), ("sideways", True)])
def test_the_badge_shows_only_when_the_checkout_lacks_the_lanes_target(box, git, lane, case, badge):
    side = box.side(box.c[0]) if case == "sideways" else ""           # pushed before the (full) clone
    assert box.cli("install", "s", "--source", lane, "--yes") == 0
    assert box.head() == box.c[0]
    if case == "older":
        git(box.dest, "checkout", "-q", box.c[1])
    elif case in ("mine", "mine_moved"):
        _local_commit(box, git)
    elif case == "sideways":
        git(box.dest, "checkout", "-q", side)
    if case in ("newer", "mine_moved", "sideways"):                  # the lane's target moves on to c3
        if lane == "pinned":
            box.manifest.write_text(box.manifest.read_text().replace(box.c[0], box.c[2]))
        else:
            box.push_tag("v2.9.0", box.c[2])
    box.cli("source-check", "s")
    assert box.status() == (su.BEHIND if badge else su.UP_TO_DATE)


@pytest.mark.parametrize("case, status", [("equal", su.UP_TO_DATE), ("newer", su.BEHIND), ("mine", su.UP_TO_DATE)])
def test_a_shallow_dev_checkout_badges_only_a_newer_tip(box, git, case, status):
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0
    if case == "mine":
        _local_commit(box, git)
    elif case == "newer":
        box.advance()
    box.cli("source-check", "s")
    assert box.status() == status


def test_auto_install_never_moves_an_installed_source_back(box, capsys):
    """P-5: auto-install keeps an installed source whose target lies back; only a named update moves it."""
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0
    rc, out = _run(box, capsys, "auto-install", "--source", "pinned", "--yes")
    assert f"[kept] {REL}: already holds the pinned target {box.c[0][:9]}" in out, out   # RED before: back to c1
    assert box.head() == box.c[2]


def test_the_identity_waiver_is_the_update_paths_only(box, capsys, git):
    """R-1: only a confirmed update may replace a checkout whose HEAD moved; uninstall's ownership proof is unchanged."""
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    mine = _local_commit(box, git)
    rc, out = _run(box, capsys, "uninstall", "s", "--yes")
    assert rc != 0 and "identity drift" in out and box.head() == mine, out


def test_a_dirty_checkout_is_still_refused_after_the_warning(box, capsys, git):
    """R11: uncommitted edits to tracked files stay protected, Confirm or not."""
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    _local_commit(box, git)
    (box.dest / "f").write_text("edited, not committed\n")
    box.push_tag("v2.9.0", box.c[2])
    rc, out = _run(box, capsys, "update", "s", "--source", "stable", "--yes")
    assert rc != 0 and (box.dest / "f").read_text() == "edited, not committed\n", out


def test_a_head_moved_after_the_web_warning_is_refused(box, capsys, git, web, csrf):
    """R-3: the web Confirm stands on the HEAD its warning named; a commit made in between is never deleted unnamed."""
    import html
    import re
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    _local_commit(box, git)
    box.push_tag("v2.9.0", box.c[2])
    client = web(system=RealSystem(), manifest=box.manifest, paths=Paths(runtime_root=box.rt))
    page = client.post("/action", data={"_csrf": csrf(client), "op": "update", "target": "s",
                                        "source": "stable"}).get_data(as_text=True)
    heads = html.unescape(re.search(r"name=\"warned_heads\" value='([^']*)'", page).group(1))
    assert OWN in page and REL in heads, page
    (box.dest / "later.txt").write_text("later\n")
    git(box.dest, "add", "later.txt")
    git(box.dest, "commit", "-qm", "later")           # made after the warning was shown
    later = box.head()
    page = client.post("/action", data={"_csrf": csrf(client), "op": "update", "target": "s", "source": "stable",
                                        "confirmed": "yes", "warned_heads": heads},
                       follow_redirects=True).get_data(as_text=True)
    assert box.head() == later                        # RED without R-3: replaced, "later" deleted unnamed
    assert "the checkout changed after the warning you confirmed" in html.unescape(page)


def test_a_checkout_moved_by_hand_to_an_upstream_commit_moves_on_confirm(box, capsys, git):
    """N-3: HEAD moved by hand (no own commits): one more warning reason, the same Confirm applies."""
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    git(box.dest, "checkout", "-q", box.c[1])         # an upstream commit, not the one LHPC installed
    box.push_tag("v2.9.0", box.c[2])
    rc, out = _run(box, capsys, "update", "s", "--yes")
    assert rc == 0 and f"the checkout moved since LHPC installed it (HEAD {box.c[1][:9]}, installed " \
        f"{box.c[0][:9]})" in out, out                # RED before: identity drift, refused
    assert box.head() == box.c[2]


def test_a_commit_only_another_upstream_branch_reaches_is_not_upstream_for_the_lane(box, capsys, git):
    """R4: the lane's mirror holds the component's branch and the tags only; an untagged commit of another upstream
    branch is not on this lane (the own-changes warning, never "sideways")."""
    other = box.side(box.c[1], "topic")
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    git(box.dest, "checkout", "-q", other)                # the full clone has every upstream branch
    rc, out = _run(box, capsys, "update", "s", "--source", "stable")
    assert rc == 0 and f"the installed commit {other[:9]} {OWN}" in out and "on another line" not in out, out



def test_the_warning_names_own_commits_behind_a_merge(box, capsys, git):
    """R-2 / SR B-1: every own commit HEAD reaches is named, also one a merge of upstream work hides by date."""
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    mine = _local_commit(box, git)
    up = box.advance()
    git(box.dest, "fetch", "-q", git(box.work, "remote", "get-url", "origin"), "main")
    git(box.dest, "merge", "-q", "--no-edit", "-m", "merge upstream", "FETCH_HEAD")
    merge = box.head()
    box.push_tag("v2.9.0", up)
    rc, out = _run(box, capsys, "update", "s", "--source", "stable")
    assert rc == 0 and f"{OWN} 2 commit(s)" in out and f"{mine[:7]} mine" in out and f"{merge[:7]} merge" in out, out


def test_the_warning_counts_every_own_commit(box, capsys, git):
    """R-2 / SR B-1: twelve own commits read "12", ten are named, "and 2 more"."""
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    for n in range(12):
        git(box.dest, "commit", "-q", "--allow-empty", "-m", f"own {n}")
    rc, out = _run(box, capsys, "update", "s", "--source", "stable")
    assert rc == 0 and f"{OWN} 12 commit(s)" in out and "; and 2 more;" in out, out


def test_a_commit_made_after_the_gate_is_never_deleted(box, capsys, git, monkeypatch):
    """R-1/R-3 / SR B-2: the confirmed move may replace exactly the HEAD its warning named; a commit made between the
    gate's read and the adoption is refused by the identity check and kept (CLI --yes; the web the same)."""
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    _local_commit(box, git)
    box.push_tag("v2.9.0", box.c[2])
    later = {}

    def commit_in_between(self, comps):              # runs after the gate, before the first adoption
        git(box.dest, "commit", "-q", "--allow-empty", "-m", "later")
        later["sha"] = git(box.dest, "rev-parse", "HEAD")
        return ""
    monkeypatch.setattr(ControllerService, "meshcore_identity_guard", commit_in_between)
    rc, out = _run(box, capsys, "update", "s", "--source", "stable", "--yes")
    assert rc != 0 and "identity drift" in out and box.head() == later["sha"], out   # RED with a bare waiver


def test_the_warning_names_own_commits_a_shallow_checkout_holds_behind_a_merge(box, capsys, git):
    """R-2 / SR B-1: a shallow dev checkout lacking the upstream's tips: published commits it holds are excluded one
    by one, so an own commit behind a merge of newer upstream work is still named."""
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0            # depth 1, at c3
    mine = _local_commit(box, git)
    up = box.advance()
    git(box.dest, "fetch", "-q", git(box.work, "remote", "get-url", "origin"), "main")
    git(box.dest, "merge", "-q", "--no-edit", "-m", "merge upstream", "FETCH_HEAD")
    merge = box.head()
    box.advance()                                     # the upstream's tip is not in the checkout
    assert git(box.dest, "cat-file", "-t", up) == "commit"
    rc, out = _run(box, capsys, "update", "s", "--source", "dev")
    assert rc == 0 and f"{OWN} 2 commit(s)" in out and f"{mine[:7]} mine" in out and f"{merge[:7]} merge" in out, out


def test_a_confirmed_head_is_never_a_proof_of_ownership_by_itself(box, git):
    """R-1: the HEAD a confirmed move named lifts only the commit check; with no remote to match the origin against,
    ownership stays unprovable (direct: the update path gives no warning, so no accepted HEAD, without a remote)."""
    from lhpc.core import source_registry as sr
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    mine = _local_commit(box, git)
    svc, paths = box.svc(), Paths(runtime_root=box.rt)
    sr.write_record(paths, dataclasses.replace(sr.read_record(paths, REL), remote=""))
    comp = svc.stack("s").component("app")
    comp = dataclasses.replace(comp, source=dataclasses.replace(comp.source, remote=""))
    rec, why = sr.verify_identity(paths, svc._system, svc.config(), comp, box.dest, accept_head=mine)
    assert rec is None and "unprovable" in why, why


def test_a_plain_update_keeps_a_dev_source_whose_upstream_branch_is_gone(box, capsys, git):
    """His rule "a plain Update never goes back": the dev branch was deleted upstream and the manifest pin is behind
    the checkout, so a plain Update keeps it, named; --source pinned goes back with the back warning."""
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0             # c3; the pin is c1
    box.cli("source-check", "s")                      # the box's history copy (the 12-hourly check keeps one)
    git(box.work, "push", "-q", "origin", f"{box.c[2]}:refs/heads/keep")           # the bare repo keeps a HEAD
    git(git(box.work, "remote", "get-url", "origin"), "symbolic-ref", "HEAD", "refs/heads/keep")
    git(git(box.work, "remote", "get-url", "origin"), "update-ref", "-d", "refs/heads/main")
    rc, out = _run(box, capsys, "update", "s", "--yes")
    assert rc == 0 and f"upstream branch 'main' gone; kept {box.c[2][:9]}; --source pinned moves it to the pin, " \
        "after a warning" in out, out                         # RED before: the dev fallback moved it back to the pin c1
    assert box.head() == box.c[2]


def test_a_gone_branch_with_no_history_to_place_the_pin_names_the_way_out(box, capsys, git):
    """N-c: a shallow dev checkout, no history copy on the box, its branch gone upstream: nothing moves, and the line
    names the way that works without one (a retry cannot help; --source pinned would need a copy: G2 S1 N2)."""
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0             # depth 1, no history copy
    bare = git(box.work, "remote", "get-url", "origin")
    git(box.work, "push", "-q", "origin", f"{box.c[2]}:refs/heads/keep")
    git(bare, "symbolic-ref", "HEAD", "refs/heads/keep")
    git(bare, "update-ref", "-d", "refs/heads/main")
    rc, out = _run(box, capsys, "update", "s", "--yes")
    assert rc != 0 and "upstream branch 'main' gone and this box holds no history placing the pin: nothing moves; " \
        "this checkout may hold the only copy of its commits: copy them before any change" in out \
        and "reinstall" not in out and box.head() == box.c[2], out          # RED before: advised remove + reinstall


def test_a_shallow_checkout_holding_an_older_target_is_could_not_check(box, capsys, git):
    """G2-STABLELANE-S1 B1: a depth-1 dev checkout at c3 that also holds the older c2 (fetched shallow), the upstream
    rewound to c2, a new mirror without c3: the cut history hides c2 -> c3, so "not an ancestor" proves nothing."""
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0             # depth 1, at c3
    _rewind(box, git, box.c[1])
    shutil.rmtree(box.rt / "state" / "stable-history-v2", ignore_errors=True)   # a new mirror: c3 never fetched
    bare = git(box.work, "remote", "get-url", "origin")
    git(box.dest, "-c", "protocol.file.allow=always", "fetch", "-q", "--depth", "1", f"file://{bare}",
        "v2.8.0.7239fe8")                            # the older target's object, shallow
    assert git(box.dest, "cat-file", "-t", box.c[1]) == "commit"
    box.cli("source-check", "s")
    assert box.status() == su.ERROR                  # RED before: "update available" (an older target)
    rc, out = _run(box, capsys, "update", "s", "--yes")
    assert rc != 0 and "could not check" in out and box.head() == box.c[2], out   # RED before: moved back to c2


def test_containment_answers_for_the_installed_commit_not_the_live_head(box, git):
    """G2-STABLELANE-S1 N1: the checkout fallback places the target against the installed commit it was given,
    never against whatever HEAD is now (moved during the network reads)."""
    from lhpc.core import stable_lane
    assert box.cli("install", "s", "--yes") == 0     # Known working: the pin c1, a full clone
    git(box.dest, "checkout", "-q", box.c[2])        # HEAD moved to c3 after c1 was read
    run = backends.RealCommandRunner().run
    assert stable_lane.contains(run, None, box.dest, box.c[0], box.c[1]) is False   # RED before: True (c3 has c2)


def test_the_own_commits_are_those_of_the_installed_commit_not_the_live_head(box, git):
    """G2-STABLELANE-S1 N1: the warning's commit list is walked from the captured installed commit."""
    from lhpc.core import stable_lane
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    mine = _local_commit(box, git)
    box.cli("source-check", "s")                     # the box's history copy
    git(box.dest, "checkout", "-q", box.c[0])        # HEAD back at c1 after `mine` was read
    run = backends.RealCommandRunner().run
    mirror = next((box.rt / "state" / "stable-history-v2").iterdir())
    own = stable_lane.own_commits(run, mirror, box.dest, mine)
    assert [ln.split()[1] for ln in own] == ["mine"], own   # RED before: no `installed` (HEAD c1: nothing own)


def test_a_head_restored_after_the_web_warning_is_refused(box, capsys, git, web, csrf):
    """G2-STABLELANE-S1 B2: the Confirm named HEAD H (a local commit); the checkout is put back at the recorded c1
    before Confirm, so the apply gate warns no more: the confirmed HEAD is still checked, and nothing moves."""
    import html
    import re
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    _local_commit(box, git)
    box.push_tag("v2.9.0", box.c[1])
    client = web(system=RealSystem(), manifest=box.manifest, paths=Paths(runtime_root=box.rt))
    page = client.post("/action", data={"_csrf": csrf(client), "op": "update", "target": "s",
                                        "source": "stable"}).get_data(as_text=True)
    heads = html.unescape(re.search(r"name=\"warned_heads\" value='([^']*)'", page).group(1))
    assert OWN in page and REL in heads, page
    git(box.dest, "checkout", "-q", box.c[0])        # put back at the recorded commit after the warning was shown
    page = client.post("/action", data={"_csrf": csrf(client), "op": "update", "target": "s", "source": "stable",
                                        "confirmed": "yes", "warned_heads": heads},
                       follow_redirects=True).get_data(as_text=True)
    assert box.head() == box.c[0]                    # RED before: moved to c2 on a Confirm that named another HEAD
    assert "the checkout changed after the warning you confirmed" in html.unescape(page)


def test_the_pinned_way_out_of_a_gone_branch_goes_back_to_the_pin(box, capsys, git):
    """G2-STABLELANE-S1 N2: the kept line's way out (--source pinned) places the pin with the history this box
    holds, the branch being gone upstream, and warns first: c3 only the gone branch and `keep` reach is not upstream
    for the lane (its copy holds the branch and the tags; G2 R2 B1)."""
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0             # c3; the pin is c1
    box.cli("source-check", "s")                      # the box's history copy
    git(box.work, "push", "-q", "origin", f"{box.c[2]}:refs/heads/keep")
    git(git(box.work, "remote", "get-url", "origin"), "symbolic-ref", "HEAD", "refs/heads/keep")
    git(git(box.work, "remote", "get-url", "origin"), "update-ref", "-d", "refs/heads/main")
    rc, out = _run(box, capsys, "update", "s", "--source", "pinned", "--yes")
    assert rc == 0 and f"the installed commit {box.c[2][:9]} {OWN}" in out and box.head() == box.c[0], out
    #                                                   RED before 81807779: could not check


def test_a_confirmed_head_put_back_at_the_recorded_commit_is_refused(box, git):
    """G2-STABLELANE-S2 B1: a confirmed move names HEAD `mine`; the checkout reset to the recorded commit before the
    adoption no longer matches what was confirmed (the record no longer stands in for it)."""
    from lhpc.core import source_registry as sr
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    mine = _local_commit(box, git)
    git(box.dest, "reset", "-q", "--hard", box.c[0])  # back at the recorded commit after the gate checked `mine`
    svc, paths = box.svc(), Paths(runtime_root=box.rt)
    comp = svc.stack("s").component("app")
    rec, why = sr.verify_identity(paths, svc._system, svc.config(), comp, box.dest, accept_head=mine)
    assert rec is None and "identity drift" in why, why   # RED before: accepted (HEAD == the recorded commit)
    rec, why = sr.verify_identity(paths, svc._system, svc.config(), comp, box.dest)
    assert rec is not None, why                           # control: with nothing confirmed, the recorded commit holds


def test_auto_install_never_moves_an_installed_source_sideways(box, capsys):
    """G2-STABLELANE-S2 NOTE: the pin on a sibling history of the installed dev checkout: auto-install keeps it."""
    side = box.side(box.c[0])
    box.push_tag("sibling", side)                     # in the lane's history copy (its tags), not on main
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0             # c3
    box.manifest.write_text(box.manifest.read_text().replace(box.c[0], side))   # the pin beside main
    rc, out = _run(box, capsys, "auto-install", "--source", "pinned", "--yes")
    assert f"the pinned target {side[:9]} is on another line than the installed version" in out, out
    assert box.head() == box.c[2]


@pytest.mark.parametrize("field", ["unchanged", "missing", "edited"])
def test_the_web_confirm_moves_only_on_the_warned_heads_it_showed(box, capsys, git, web, csrf, field):
    """G2-STABLELANE-S2 NOTE: the Confirm carrying the HEADs its warning showed moves; a missing or edited field
    refuses and nothing moves (a forged field naming the live HEAD is a stated limit: the field guards a stale
    page, an operator's CLI `--yes` has the same authority)."""
    import html
    import re
    assert box.cli("install", "s", "--source", "stable", "--yes") == 0
    mine = _local_commit(box, git)
    box.push_tag("v2.9.0", box.c[1])
    client = web(system=RealSystem(), manifest=box.manifest, paths=Paths(runtime_root=box.rt))
    page = client.post("/action", data={"_csrf": csrf(client), "op": "update", "target": "s",
                                        "source": "stable"}).get_data(as_text=True)
    heads = html.unescape(re.search(r"name=\"warned_heads\" value='([^']*)'", page).group(1))
    data = {"_csrf": csrf(client), "op": "update", "target": "s", "source": "stable", "confirmed": "yes"}
    if field != "missing":
        data["warned_heads"] = heads if field == "unchanged" else json.dumps({REL: box.c[0]})
    page = client.post("/action", data=data, follow_redirects=True).get_data(as_text=True)
    if field == "unchanged":
        assert box.head() == box.c[1], page
    else:
        assert box.head() == mine and "the checkout changed after the warning you confirmed" in html.unescape(page)


def test_the_pinned_move_uses_the_boxs_copy_only_when_the_branch_is_gone(box, capsys, git):
    """G2-STABLELANE-S1 N2 / SR T-1: with the branch still upstream but the history read failing (remote
    unreachable), the box's copy never stands in: could not check, nothing moves."""
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0             # c3; the pin is c1
    box.cli("source-check", "s")                      # the box's history copy
    box.advance()                                     # the copy is now behind the upstream
    box.fail_fetch = True                             # a failing read, not a gone branch
    rc, out = _run(box, capsys, "update", "s", "--source", "pinned", "--yes")
    assert rc != 0 and "could not check" in out and box.head() == box.c[2], out  # mutant Y1: back to the pin c1


def _delete_main(box, git, keep):
    """The upstream deletes main; the branch `keep` (already pushed) stays and carries the bare repository's HEAD."""
    bare = git(box.work, "remote", "get-url", "origin")
    git(bare, "symbolic-ref", "HEAD", f"refs/heads/{keep}")
    git(bare, "update-ref", "-d", "refs/heads/main")


def test_a_gone_branchs_cached_tip_is_not_upstream_for_the_pinned_move(box, capsys, git):
    """G2-STABLELANER2 B1: main deleted upstream, the box's copy still holding refs/heads/main at c3; c3 only that
    gone branch reached (its tag deleted too): --source pinned warns that it deletes commits not upstream (not only
    "older than")."""
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0             # c3; the pin is c1
    box.push_tag("v2.9.0", box.c[2])
    box.cli("source-check", "s")                      # the box's copy: main and v2.9.0 at c3
    box.side(box.c[0], "keep")                        # an unrelated branch stays
    _delete_main(box, git, "keep")
    box.drop_tags("v2.9.0")                           # c3's tag goes too: the copy's tags are read again
    rc, out = _run(box, capsys, "update", "s", "--source", "pinned")
    assert rc == 0 and f"the installed commit {box.c[2][:9]} {OWN} 1 commit(s)" in out, out  # RED before: "older
    assert box.head() == box.c[2]                                                       # than" only


def test_a_plain_update_keeps_a_dev_source_whose_branch_is_gone_and_pin_is_sideways(box, capsys, git):
    """G2-STABLELANER2 B2: main deleted upstream, the pin on a sibling line (tagged, in the box's copy): a plain
    Update keeps the checkout, named; it never falls through to the pin."""
    side = box.side(box.c[0])
    box.push_tag("sibling", side)
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0             # c3
    box.manifest.write_text(box.manifest.read_text().replace(box.c[0], side))   # the pin beside main
    box.cli("source-check", "s")                      # the box's copy holds c3 and the pin
    _delete_main(box, git, "side")
    rc, out = _run(box, capsys, "update", "s", "--yes")
    assert rc == 0 and f"upstream branch 'main' gone; kept {box.c[2][:9]}" in out, out   # RED before: no line
    assert box.head() == box.c[2]                     # RED before: moved sideways to the pin


def test_a_plain_update_moves_a_dev_source_whose_branch_is_gone_forward_to_a_newer_pin(box, capsys, git):
    """G2-STABLELANER2 B2 control: main deleted upstream, the pin a tagged commit after the checkout: a plain
    forward move, so the plain Update installs the pin (disclosed), as for an unreadable branch."""
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0             # c3
    newer = box.advance()
    box.push_tag("v3.0.0", newer)
    box.manifest.write_text(box.manifest.read_text().replace(box.c[0], newer))  # the pin after the checkout
    box.cli("source-check", "s")                      # the box's copy holds c3 and the pin
    box.side(box.c[0], "keep")
    _delete_main(box, git, "keep")
    rc, out = _run(box, capsys, "update", "s", "--yes")
    assert rc == 0 and "gone; kept" not in out and box.head() == newer, out


def test_a_gone_branch_whose_pin_cannot_be_placed_is_could_not_check(box, capsys, git):
    """G2-STABLELANER2 B2: main deleted, the box's copy holds the sibling pin but the direction read fails: a plain
    Update refuses (could not check), never keeps silently or moves."""
    side = box.side(box.c[0])
    box.push_tag("sibling", side)
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0             # c3
    box.manifest.write_text(box.manifest.read_text().replace(box.c[0], side))
    box.push_tag("v2.9.0", box.c[2])                  # c3 stays upstream (tagged): only the direction is asked
    box.cli("source-check", "s")
    _delete_main(box, git, "side")
    box.fail_ancestry_to = side                       # "is the pin after c3?" cannot be read
    rc, out = _run(box, capsys, "update", "s", "--yes")
    assert rc != 0 and "could not check" in out and box.head() == box.c[2], out


def test_a_plain_update_keeps_an_upstream_dev_commit_whose_branch_is_gone_and_pin_is_sideways(box, capsys, git):
    """G2-STABLELANER2 B2 / SR T-1: main deleted, the installed c3 still upstream through a tag it keeps, the pin on
    a sibling line: the move reads "sideways" (not "own"), and a plain Update keeps the checkout, named."""
    side = box.side(box.c[0])
    box.push_tag("sibling", side)
    box.push_tag("v2.9.0", box.c[2])                  # the upstream keeps c3 through this tag
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0             # c3
    box.manifest.write_text(box.manifest.read_text().replace(box.c[0], side))   # the pin beside main
    box.cli("source-check", "s")
    _delete_main(box, git, "side")
    rc, out = _run(box, capsys, "update", "s", "--yes")
    assert rc == 0 and f"upstream branch 'main' gone; kept {box.c[2][:9]}; --source pinned moves it to the pin, " \
        "after a warning" in out and box.head() == box.c[2], out    # mutant W5 (sideways falls through): the pin


def test_a_gone_branch_whose_copy_cannot_be_read_again_is_could_not_check(box, capsys, git):
    """G2-STABLELANER3 B1: main deleted upstream, the history copy's tags cannot be read again: fail closed (could
    not check), never the unreadable-branch fallback to the pin."""
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0             # c3; the pin is c1
    box.cli("source-check", "s")
    box.side(box.c[0], "keep")
    _delete_main(box, git, "keep")
    box.fail_tag_refresh = True
    rc, out = _run(box, capsys, "update", "s", "--yes")
    assert rc != 0 and "could not check" in out and box.head() == box.c[2], out   # RED before: back to the pin c1


def test_an_explicit_dev_update_of_a_gone_branch_is_refused(box, capsys, git):
    """G2-STABLELANER3 B2: main deleted upstream, `--source dev` named: the development branch is an unavailable
    selector; nothing moves (never the pin in its place)."""
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0             # c3; the pin is c1
    box.cli("source-check", "s")
    box.side(box.c[0], "keep")
    _delete_main(box, git, "keep")
    rc, out = _run(box, capsys, "update", "s", "--source", "dev", "--yes")
    assert rc != 0 and "unavailable" in out and "'main' gone" in out and box.head() == box.c[2], out
    #                                                   RED before: FELL BACK to the pin c1, no back warning


def test_a_gone_branch_already_at_its_pin_names_no_move(box, capsys, git):
    """G2-STABLELANER3 B5: main deleted upstream, the checkout already at the pin: kept, and the line promises no
    move to it."""
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0             # c3
    box.manifest.write_text(box.manifest.read_text().replace(box.c[0], box.c[2]))   # the pin is c3
    box.cli("source-check", "s")
    box.side(box.c[0], "keep")
    _delete_main(box, git, "keep")
    rc, out = _run(box, capsys, "update", "s", "--yes")
    assert rc == 0 and f"upstream branch 'main' gone; kept {box.c[2][:9]}; it is the pin (Known working)" in out \
        and "moves it to the pin" not in out and box.head() == box.c[2], out    # RED before: "moves it to the pin"


def test_one_operation_fetches_a_remote_branch_once_for_its_stable_target_and_its_history(tmp_path, monkeypatch):
    """G2-RELP1c N: the stable lookup of one operation reads the same cached mirror fetch as its history lookups."""
    from lhpc.core import stable_lane
    calls = []
    monkeypatch.setattr(stable_lane, "fetch_history",
                        lambda run, remote, branch, paths, **kw: (calls.append((remote, branch)), (None, "offline"))[1])
    get = stable_lane.resolver(lambda *a, **k: pytest.fail("no other command"), Paths(runtime_root=tmp_path))
    assert get(GH, "main").why == "offline"
    assert get.history(GH, "main") == (None, "offline")
    assert calls == [(GH, "main")]                     # RED before: fetched twice


def test_an_update_of_everything_installs_no_app(box, capsys):
    assert box.cli("update", "--yes") == 0, capsys.readouterr().out
    assert not box.dest.exists()
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0
    tip = box.advance()
    assert box.cli("update", "--yes") == 0 and box.head() == tip         # an installed one still moves


# --- the lane Manual: the user's own pins (`[pins]` in local.toml) ---

def _pin(box, sha, cid="app"):
    (box.rt / "config" / "local.toml").write_text(f'[pins]\n{cid} = "{sha}"\n')


@pytest.fixture
def pull(box, git):
    """A commit that only a pull request of the upstream holds, on no branch and no tag."""
    sha = box.side(box.c[0], "topic")
    git(box.work, "push", "-q", "origin", f"{sha}:refs/pull/1/head", ":refs/heads/topic")
    return sha


@pytest.mark.parametrize("command", ["install", "auto-install"])
@pytest.mark.parametrize("which", ["older", "pull request"])
def test_manual_installs_the_users_pin_and_never_the_newest_release(box, pull, capsys, command, which):
    box.release = "v2.8.0.7239fe8"
    want = pull if which == "pull request" else box.c[1]
    _pin(box, want)
    target = ["s"] if command == "install" else []
    assert box.cli(command, *target, "--source", "manual", "--yes") == 0, capsys.readouterr().out
    assert (box.head(), box.selector()) == (want, "manual")
    assert box.api_calls == []
    if command == "auto-install":                            # its own record of the run stays readable
        assert box.svc().auto_install_status()["state"] == "completed"


def test_manual_without_a_pin_installs_known_working(box, capsys):
    assert box.cli("install", "s", "--source", "manual", "--yes") == 0
    assert (box.head(), box.selector()) == (box.c[0], "manual")
    assert f"Known working {box.c[0][:9]} (no pin set)" in capsys.readouterr().out


def test_a_pin_that_is_gone_upstream_installs_nothing(box, capsys):
    _pin(box, "1" * 40)                                      # saved while the commit was there
    assert box.cli("install", "s", "--source", "manual", "--yes") != 0
    assert not box.dest.exists() and "fetch 111111111111" in "".join(
        p.read_text() for p in (box.rt / "logs").glob("adopt-app*"))


def test_latest_stable_asks_for_no_commit_that_its_clone_does_not_hold(box, git, monkeypatch):
    """Upstream takes the release's tag and commit back while the clone runs: the source stays, as before the lane Manual."""
    git(box.work, "push", "-q", "origin", f"{box.c[0]}:refs/tags/old")
    box.release = "v2.8.0.7239fe8"
    assert box.cli("install", "s", "--source", "pinned", "--yes") == 0
    git(box.rt.parent / "up.git", "config", "uploadpack.allowAnySHA1InWant", "true")       # GitHub still answers for it
    real = Installer._clone

    def clone(*a, **k):
        git(box.work, "push", "-qf", "origin", ":refs/tags/v2.8.0.7239fe8", f"{box.c[0]}:refs/heads/main")
        return real(*a, **k)
    monkeypatch.setattr(Installer, "_clone", clone)          # the moment between the look and the clone
    assert box.cli("update", "s", "--source", "stable", "--yes") != 0 and (box.head(), box.selector()) == (box.c[0], "pinned")


def test_a_pin_that_the_clone_already_holds_is_not_fetched_again(box):
    _pin(box, box.c[1])
    assert box.cli("install", "s", "--source", "manual", "--yes") == 0
    assert not [c for c in box.git_calls if "fetch" in c]


def test_a_lane_that_is_none_names_no_commit(box):
    """A forgotten lane word must not end as "the newest release"."""
    svc = box.svc()
    (sha, _), why = svc._frozen_ref(svc.stack("s").main_component, "nightly")
    assert sha is None and "nightly" in why and box.api_calls == []


def _reads(box, capsys, web, words, pill, profile="installed-unvalidated"):
    """The check, `lhpc status`, `status --versions`, the info card and the update's plan name the source with `words`,
    the pill with its verdict."""
    assert _check_detail(box, capsys)[0] == words
    assert _status_src(box, capsys) == words
    assert words in _versions_line(box, capsys)
    assert _info_card(box, web) == f"{words} / {profile}"
    assert _install_pill(box, web) == pill
    capsys.readouterr()
    box.cli("update", "s")
    assert f"app: {words} —" in capsys.readouterr().out


def test_a_source_at_the_users_pin_reads_as_pinned(box, capsys, web):
    _pin(box, box.c[1])                              # neither the pin of LHPC nor the branch tip
    assert box.cli("install", "s", "--source", "manual", "--yes") == 0
    _reads(box, capsys, web, "as pinned", "current")


def test_status_versions_names_the_pin_that_the_lane_goes_to(box, capsys):
    """On Manual the user's own pin, which has no tag of LHPC's; on Known working, and on Manual without one, LHPC's."""
    box.manifest.write_text(box.manifest.read_text().replace('pin_commit = ', 'pin_tag = "v2.7.0"\npin_commit = '))
    lhpcs, own = f"pin={box.c[0][:12]} tag=v2.7.0", f"pin={box.c[1][:12]} tag=-"
    assert box.cli("install", "s", "--source", "pinned", "--yes") == 0
    _pin(box, box.c[1])
    assert lhpcs in _versions_line(box, capsys)      # the pin is saved, the source still on Known working
    assert box.cli("update", "s", "--source", "manual", "--yes") == 0
    assert own in _versions_line(box, capsys)
    (box.rt / "config" / "local.toml").write_text("")
    assert lhpcs in _versions_line(box, capsys)


@pytest.mark.parametrize("to", ["newer", "older", "pull request"])
def test_another_pin_reads_pin_changed_also_back_to_an_older_commit(box, pull, capsys, web, to):
    _pin(box, box.c[1])
    assert box.cli("install", "s", "--source", "manual", "--yes") == 0
    assert _check_detail(box, capsys)[0] == "as pinned"
    _pin(box, {"newer": box.c[2], "older": box.c[0], "pull request": pull}[to])
    assert _status_src(box, capsys) == "unchecked"   # never the verdict on the pin before
    _reads(box, capsys, web, "pin changed", "update available", "candidate-available")


def test_a_cleared_pin_reads_update_available_until_the_source_is_at_known_working(box, capsys, web):
    _pin(box, box.c[1])
    assert box.cli("install", "s", "--source", "manual", "--yes") == 0
    assert _check_detail(box, capsys)[0] == "as pinned"
    (box.rt / "config" / "local.toml").write_text("")
    assert _status_src(box, capsys) == "unchecked"
    _reads(box, capsys, web, "update available", "update available", "candidate-available")


def test_the_same_pin_at_another_address_reads_address_changed(box, capsys, web):
    _pin(box, box.c[1])
    assert box.cli("install", "s", "--source", "manual", "--yes") == 0
    assert _check_detail(box, capsys)[0] == "as pinned"
    local = box.rt / "config" / "local.toml"
    local.write_text(f'[remotes]\napp = "{GH}/"\n[pins]\napp = "{box.c[1]}"\n')
    assert _check_detail(box, capsys)[0] == "as pinned"       # the same address, written another way
    local.write_text(f'[remotes]\napp = "https://github.com/me/app.git"\n[pins]\napp = "{box.c[1]}"\n')
    assert _status_src(box, capsys) == "unchecked"
    _reads(box, capsys, web, "address changed", "update available", "candidate-available")


def test_manual_without_a_pin_reads_like_known_working(box, capsys, git, make_repo, monkeypatch, web):
    assert box.cli("install", "s", "--source", "manual", "--yes") == 0
    _reads(box, capsys, web, "current", "current")
    _lhpc_upstream(box, git, make_repo, monkeypatch, box.c[1])
    assert _status_src(box, capsys) == "unchecked"
    _reads(box, capsys, web, "update LHPC first", "update LHPC first")


def test_the_next_lhpc_says_nothing_about_a_source_at_the_users_pin(box, capsys, git, make_repo, monkeypatch):
    _pin(box, box.c[0])
    assert box.cli("install", "s", "--source", "manual", "--yes") == 0
    _lhpc_upstream(box, git, make_repo, monkeypatch, box.c[1])
    assert _check_detail(box, capsys)[0] == "as pinned"
    assert box.status() == su.UP_TO_DATE


# --- Update and Auto-install go to the user's pin ---

ELSEWHERE = f'[remotes]\napp = "{OTHER}"\n'          # the user's own address, with the same commits behind it


def _local(box, text):
    (box.rt / "config" / "local.toml").write_text(text)


def _manual(box, sha):
    """The app installed on the lane Manual at `sha`."""
    _pin(box, sha)
    assert box.cli("install", "s", "--source", "manual", "--yes") == 0 and box.head() == sha


def _origin(box, git):
    """The address of the checkout and the one in its record."""
    return git(box.dest, "remote", "get-url", "origin"), source_registry.read_record(Paths(runtime_root=box.rt), REL).remote


@pytest.mark.parametrize("to", ["other branch", "pull request", "older"])
def test_a_plain_update_goes_to_the_users_pin(box, pull, capsys, to):
    _manual(box, box.c[1])
    want = {"other branch": box.side(box.c[0]), "pull request": pull, "older": box.c[0]}[to]
    _pin(box, want)
    rc, out = _run(box, capsys, "update", "s", "--yes")
    assert rc == 0 and (box.head(), box.selector()) == (want, "manual"), out
    assert f"from {box.c[1][:9]} to your pin {want[:9]}" in out and GH in out and "warning" not in out, out


def test_a_cleared_pin_goes_to_known_working_and_the_next_pin_is_followed_again(box):
    _manual(box, box.c[1])
    _local(box, "")
    assert box.cli("update", "s", "--yes") == 0 and (box.head(), box.selector()) == (box.c[0], "manual")
    _pin(box, box.c[2])
    assert box.cli("update", "s", "--yes") == 0 and box.head() == box.c[2]


def test_back_to_known_working_from_a_pull_request_warns_of_nothing(box, pull, capsys):
    _manual(box, pull)
    rc, out = _run(box, capsys, "update", "s", "--source", "pinned", "--yes")
    assert rc == 0 and (box.head(), box.selector()) == (box.c[0], "pinned"), out
    assert "warning" not in out and "  app: this update fetches the pinned version" in out, out


@pytest.mark.parametrize("command, ok", [("verify-tag", True), ("verify-commit", False)], ids=["the tag is signed", "the commit is signed"])
@pytest.mark.parametrize("start", ["manual at the pin", "pinned at the pin", "pinned below it"])
def test_known_working_asks_for_the_signature_of_the_pins_tag(box, monkeypatch, start, command, ok):
    """An annotated `pin_tag` on the pin carries the signature, also when nothing is fetched as the source is there already."""
    below = box.manifest.read_text()
    at_pin = below.replace('readiness = "process"\n', 'readiness = "process"\nkeep_at_pin = true\n').replace(
        f'pin_commit = "{box.c[0]}"\n', f'pin_commit = "{box.c[1]}"\npin_tag = "v2.8.0.7239fe8"\n')
    box.manifest.write_text(at_pin if start == "pinned at the pin" else below)
    if start == "manual at the pin":
        _manual(box, box.c[1])
    else:
        assert box.cli("install", "s", "--yes") == 0
    before = (box.head(), box.selector())
    box.manifest.write_text(at_pin)
    signer, asked, git_run = "A" * 40, [], backends.RealCommandRunner.run
    _local(box, f'[provenance]\ntrusted_signers = ["{signer}"]\n')

    def run(self, argv, timeout, cwd=None, env=None):
        if argv[0] != "git" or len(argv) < 4 or argv[3] not in ("verify-tag", "verify-commit"):
            return git_run(self, argv, timeout, cwd=cwd, env=env)
        asked.append(argv[3])
        return CommandResult(0, "", f"[GNUPG:] VALIDSIG {signer}\n") if argv[3] == command else CommandResult(1, "", "error: no signature found")
    monkeypatch.setattr(backends.RealCommandRunner, "run", run)
    assert (box.cli("update", "s", "--source", "pinned", "--yes") == 0) is ok
    assert (box.head(), box.selector()) == ((box.c[1], "pinned") if ok else before) and set(asked) == {"verify-tag"}


def test_a_checkout_that_stands_at_your_own_pin_goes_to_manual_without_a_fetch(box):
    """The commit is not Known working's: the check gets the one that the lane planned."""
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0
    _pin(box, box.c[2])
    box.git_calls.clear()
    assert box.cli("update", "s", "--source", "manual", "--yes") == 0
    assert (box.head(), box.selector()) == (box.c[2], "manual") and not [c for c in box.git_calls if "clone" in c]


@pytest.mark.parametrize("to", ["the same pin", "another pin"])
def test_manual_names_the_commit_made_on_the_box_before_it_replaces_it(box, git, pull, capsys, to):
    _manual(box, pull)                               # on no branch: only the commit on top of it is the user's
    mine = _local_commit(box, git)
    want = pull if to == "the same pin" else box.c[1]
    _pin(box, want)
    rc, out = _run(box, capsys, "update", "s", "--source", "manual")
    [line] = {ln for ln in out.splitlines() if "warning" in ln}
    assert f"{mine[:7]}" in line and "1 commit" in line and pull[:7] not in line, out
    assert "nothing is fetched" not in out, out
    assert box.head() == mine
    assert box.cli("update", "s", "--source", "manual", "--yes") == 0 and box.head() == want


def test_manual_moves_nothing_while_the_history_of_an_own_commit_cannot_be_read(box, git, capsys):
    _manual(box, box.c[1])
    mine = _local_commit(box, git)
    box.fail_fetch = True
    rc, out = _run(box, capsys, "update", "s", "--source", "manual", "--yes")
    assert rc != 0 and box.head() == mine and "could not check the installed commit's history" in out, out


def test_manual_says_that_the_checkout_was_moved_to_another_published_commit(box, git, capsys):
    _manual(box, box.c[1])
    git(box.dest, "checkout", "-q", box.c[2])
    out = _run(box, capsys, "update", "s", "--source", "manual")[1]
    assert f"HEAD {box.c[2][:9]}, installed {box.c[1][:9]}" in out, out


@pytest.mark.parametrize("lane", ["pinned", "manual"])
def test_an_own_address_is_taken_from_an_installed_app(box, git, capsys, lane):
    if lane == "manual":
        _manual(box, box.c[0])
    else:
        assert box.cli("install", "s", "--source", "pinned", "--yes") == 0
    _local(box, ELSEWHERE + f'[pins]\napp = "{box.c[0]}"\n')
    assert _check_detail(box, capsys)[0] == ("address changed" if lane == "manual" else "current")
    rc, out = _run(box, capsys, "update", "s", "--source", "manual", "--yes")
    assert rc == 0 and f"fetched from {OTHER}" in out, out
    assert _origin(box, git) == (OTHER, OTHER) and box.head() == box.c[0]
    assert _status_src(box, capsys) == "unchecked"               # never "address changed", the verdict before the update
    box.git_calls.clear()
    rc, out = _run(box, capsys, "update", "s", "--yes")          # and the next one has nothing to fetch
    assert rc == 0 and "nothing is fetched" in out and not [c for c in box.git_calls if "clone" in c], out


@pytest.mark.parametrize("named, at", [("pinned", 0), ("dev", 1)])
def test_an_own_address_is_taken_also_by_an_update_that_warns(box, git, capsys, named, at):
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0
    _rewind(box, git, box.c[1])                      # the installed commit is on no branch any more
    _local(box, ELSEWHERE)
    rc, out = _run(box, capsys, "update", "s", "--source", named, "--yes")
    assert rc == 0 and "warning" in out and box.head() == box.c[at] and _origin(box, git) == (OTHER, OTHER), out


@pytest.mark.parametrize("what", ["edited file", "own commit", "foreign origin"])
def test_an_own_address_moves_no_checkout_that_holds_more_than_the_record(box, git, what):
    _manual(box, box.c[1])
    if what == "edited file":
        (box.dest / "f").write_text("mine\n")
    elif what == "own commit":
        _local_commit(box, git)
    else:
        git(box.dest, "remote", "set-url", "origin", "https://example.invalid/other/app")
    before, origin = box.head(), git(box.dest, "remote", "get-url", "origin")
    _local(box, ELSEWHERE + f'[pins]\napp = "{box.c[2]}"\n')
    assert box.cli("update", "s", "--source", "manual", "--yes") != 0
    assert (box.head(), git(box.dest, "remote", "get-url", "origin")) == (before, origin)
    assert what != "edited file" or (box.dest / "f").read_text() == "mine\n"


def test_back_at_lhpcs_address_an_own_commit_is_named_and_goes_only_on_the_yes(box, git, capsys):
    _local(box, ELSEWHERE + f'[pins]\napp = "{box.c[1]}"\n')
    assert box.cli("install", "s", "--source", "manual", "--yes") == 0
    mine = _local_commit(box, git)
    _pin(box, box.c[2])                                                   # no address of the user's any more
    _rc, out = _run(box, capsys, "update", "s")
    assert f"deletes 1 commit(s) only this checkout has, not recoverable by LHPC: {mine[:7]}" in out and box.head() == mine, out
    assert box.cli("update", "s", "--yes") == 0 and box.head() == box.c[2] and _origin(box, git)[0] == GH


def test_the_plan_of_every_lane_names_the_address_in_effect(box, capsys):
    assert box.cli("install", "s", "--source", "dev", "--yes") == 0
    _local(box, ELSEWHERE)
    assert f"fetches the dev version from {OTHER}" in _run(box, capsys, "update", "s")[1]


def test_a_change_of_the_lane_alone_fetches_nothing_and_is_followed_by_the_next_pin(box, capsys):
    assert box.cli("install", "s", "--source", "pinned", "--yes") == 0
    box.git_calls.clear()
    rc, out = _run(box, capsys, "update", "s", "--source", "manual", "--yes")
    assert rc == 0 and f"at Known working {box.c[0][:9]} (no pin set) from {GH}, nothing is fetched" in out, out
    assert not [c for c in box.git_calls if "clone" in c or "fetch" in c]
    assert box.selector() == "manual"
    _pin(box, box.c[1])
    assert box.cli("update", "s", "--yes") == 0 and box.head() == box.c[1]


def test_a_new_lhpc_leaves_a_source_at_the_users_pin(box):
    _manual(box, box.c[1])
    before = source_registry.read_record(Paths(runtime_root=box.rt), REL)
    box.manifest.write_text(box.manifest.read_text().replace(f'pin_commit = "{box.c[0]}"', f'pin_commit = "{box.c[2]}"'))
    assert box.cli("update", "--yes") == 0 and box.head() == box.c[1]
    assert source_registry.read_record(Paths(runtime_root=box.rt), REL) == before


def test_a_plain_update_keeps_each_parts_lane_beside_a_part_on_manual(box):
    box.use(GH, lib=True)
    assert box.cli("install", "s", "--source", "manual", "--yes") == 0
    assert box.cli("update", "lib", "--source", "dev", "--yes") == 0
    _pin(box, box.c[1])                              # the pin of the repository that both parts come from
    assert box.cli("update", "--yes") == 0
    assert (box.head(), box.selector()) == (box.c[1], "manual")
    assert (box.head(LIB), box.selector(LIB)) == (box.c[2], "dev")


@pytest.mark.parametrize("before", ["no own commit", "one that the plan warned of"])
@pytest.mark.parametrize("lane", ["pinned", "manual"])
def test_a_commit_made_while_the_question_is_open_stays(box, git, capsys, monkeypatch, lane, before):
    assert box.cli("install", "s", "--source", "pinned", "--yes") == 0
    _pin(box, box.c[1])
    if before != "no own commit":
        git(box.dest, "commit", "-q", "--allow-empty", "-m", "earlier")
    monkeypatch.setattr(cli, "_confirm", lambda prompt: _local_commit(box, git))
    rc, out = _run(box, capsys, "update", "s", "--source", lane)
    assert rc != 0 and (box.dest / "local.txt").exists() and f"HEAD is now {box.head()[:9]}" in out, out


@pytest.mark.parametrize("command", ["install", "update", "update beside the binary"])
@pytest.mark.parametrize("at", [1, 2])
def test_a_pin_saved_while_the_plan_is_read_is_not_confirmed_unseen(bin_box, capsys, monkeypatch, command, at):
    """The other window saves after the `at`-th time that the plan reads a target: refused, and nothing on the box is changed."""
    box, verb, cid = bin_box, command.split()[0], "br" if "binary" in command else "app"
    if cid == "br":
        box.on_binary()
    elif verb == "update":
        assert box.cli("install", "s", "--source", "pinned", "--yes") == 0
    box.pins(**{cid: 1})
    before, real, reads = box.now(), manual_pin.target, []

    def target(*a):
        reads.append(real(*a))
        if len(reads) == at:
            box.pins(**{cid: 2})
        return reads[-1]

    def answer(prompt):
        assert len(reads) >= at and box.svc().config().pins == {cid: box.c[2]}         # saved while the plan was read
        return True
    monkeypatch.setattr(manual_pin, "target", target)
    monkeypatch.setattr(cli, "_confirm", answer)
    rc, out = _run(box, capsys, verb, "s", "--source", "manual")
    assert rc != 0 and "nothing was changed" in out and box.now() == before, out


CHANGES = {"pin": lambda box: _pin(box, box.c[2]),
           "address": lambda box: _local(box, ELSEWHERE + f'[pins]\napp = "{box.c[1]}"\n'),
           "nothing": lambda box: None}


@pytest.mark.parametrize("command", ["install", "update", "update as installed"])
@pytest.mark.parametrize("what", CHANGES)
def test_what_changed_between_the_plan_and_the_yes_is_not_installed(box, git, capsys, monkeypatch, command, what):
    verb, *named = command.split()
    if verb == "update":
        _manual(box, box.c[0])
    _pin(box, box.c[1])
    monkeypatch.setattr(cli, "_confirm", lambda prompt: CHANGES[what](box) or True)
    rc, out = _run(box, capsys, verb, "s", *([] if named else ["--source", "manual"]))
    if what == "nothing":
        assert rc == 0 and box.head() == box.c[1], out
        return
    assert rc != 0 and "nothing was changed" in out, out
    assert box.head() == box.c[0] if verb == "update" else not box.dest.exists()
    plan, now = out.split("nothing was changed", 1)              # both plans: the one of the question and the one of now
    assert f"your pin {box.c[1][:9]}" in plan and OTHER not in plan and box.c[2][:9] not in plan, plan
    assert (OTHER if what == "address" else f"your pin {box.c[2][:9]}") in now, now


def _action(client, csrf, **data):
    return client.post("/action", data={"_csrf": csrf(client), "target": "s", **data}, follow_redirects=True)


def test_the_web_update_shows_the_plan_again_when_the_pin_changed_meanwhile(box, web, csrf):
    _manual(box, box.c[0])
    _pin(box, box.c[1])
    client = web(system=RealSystem(), manifest=box.manifest, paths=Paths(runtime_root=box.rt))
    opened = _press(client)
    assert f"your pin {box.c[1][:9]}" in opened.text
    _pin(box, box.c[2])
    again = htmlq.parse(_action(client, csrf, **_sent(opened)).get_data(as_text=True))
    assert box.head() == box.c[0] and "nothing was changed" in again.text and f"your pin {box.c[2][:9]}" in again.text
    _action(client, csrf, **_sent(again))
    assert box.head() == box.c[2]


def test_the_web_install_starts_on_manual_only_with_the_pins_its_page_showed(box, web, csrf, monkeypatch):
    from lhpc.core.lifecycle import Lifecycle
    started = []
    monkeypatch.setattr(Lifecycle, "spawn_job", lambda self, name, argv, cwd, env=None: (started.append(argv), (None, None))[1])
    _pin(box, box.c[1])
    client = web(system=RealSystem(), manifest=box.manifest, paths=Paths(runtime_root=box.rt))
    shown = _press(client, "install", lane="manual")
    assert started == [] and f"your pin {box.c[1][:9]} from {GH}" in shown.text
    _pin(box, box.c[2])
    again = htmlq.parse(_action(client, csrf, **_sent(shown)).get_data(as_text=True))
    assert started == [] and f"your pin {box.c[2][:9]} from {GH}" in again.text
    _action(client, csrf, **_sent(again))
    [argv] = started
    assert argv[argv.index("--source") + 1] == "manual" and argv[argv.index("--expect-pins") + 1] == _sent(again)["pins"]
    _action(client, csrf, **_sent(_press(client, "install", lane="pinned")))
    assert started[-1][started[-1].index("--source") + 1] == "pinned" and "--expect-pins" not in started[-1]


@pytest.mark.parametrize("what", ["pin", "nothing"])
def test_the_job_of_a_web_install_compares_the_pins_itself(box, capsys, monkeypatch, what):
    import os

    from lhpc.core import jobresult, jobs, procident
    _pin(box, box.c[1])
    svc = box.svc()
    pins = svc.install("s", source="manual").data["pins"]
    CHANGES[what](box)
    aid, log = "c" * 32, "install-s.log"
    assert jobs.write_job_marker(svc._paths, log, os.getpid(), "s", "install",
                                 ident=procident.proc_identity(os.getpid()), attempt_id=aid)
    assert jobresult.reserve(svc._paths, log, aid, "install", "s", "s", [])
    rc, out = _run(box, capsys, "install", "s", "--yes", "--source", "manual", "--expect-pins", pins,
                   "--web-result", log, "--attempt-id", aid)
    assert (rc == 0) is (what == "nothing") is box.dest.exists() and ("nothing was changed" in out) is (what == "pin"), out


@pytest.mark.parametrize("before, to", [("manual", "older"), ("manual", "pull request"), ("dev", "older")])
def test_auto_install_on_manual_goes_to_the_pin_back_and_sideways_too(box, pull, capsys, before, to):
    if before == "manual":
        _manual(box, box.c[1])
    else:
        assert box.cli("install", "s", "--source", "dev", "--yes") == 0
    want = pull if to == "pull request" else box.c[0]
    _pin(box, want)
    assert box.cli("auto-install", "--source", "manual", "--yes") == 0, capsys.readouterr().out
    assert (box.head(), box.selector()) == (want, "manual")


def test_auto_install_records_the_lane_manual_also_when_nothing_is_fetched(box):
    assert box.cli("install", "s", "--source", "pinned", "--yes") == 0
    assert box.cli("auto-install", "--source", "manual", "--yes") == 0
    assert (box.head(), box.selector()) == (box.c[0], "manual")


@pytest.mark.parametrize("first, then", [("pinned", "manual"), ("manual", "pinned")])
def test_auto_install_takes_the_lane_and_a_new_address_also_at_the_same_commit(box, git, first, then):
    assert box.cli("install", "s", "--source", first, "--yes") == 0
    _local(box, ELSEWHERE)
    assert box.cli("auto-install", "--source", then, "--yes") == 0
    assert (box.head(), box.selector()) == (box.c[0], then) and _origin(box, git) == (OTHER, OTHER)


@pytest.mark.parametrize("what, rc, why", [
    ("edited file", 1, "modified locally"), ("own commit", 1, "identity drift"),
    ("no pin, on Development", 0, f"[kept] {REL}"), ("Known working chosen", 0, f"[kept] {REL}")])
def test_auto_install_leaves_what_the_user_did_not_pin(box, git, capsys, what, rc, why):
    if what == "no pin, on Development":
        assert box.cli("install", "s", "--source", "dev", "--yes") == 0
    else:
        _manual(box, box.c[2])
        _pin(box, box.c[1])
    if what == "edited file":
        (box.dest / "f").write_text("mine\n")
    elif what == "own commit":
        _local_commit(box, git)
    before = box.head(), box.selector()
    got, out = _run(box, capsys, "auto-install", "--source", "pinned" if what == "Known working chosen" else "manual", "--yes")
    assert got == rc and why in out and (box.head(), box.selector()) == before, out
    assert what != "edited file" or (box.dest / "f").read_text() == "mine\n"


# --- the number of Sideband's program goes with its source ---

NUMBER, NEWER, GONE = "2.3.1", "2.3.2rc1", "2.2.9"          # its manifest names 2.3.0


@pytest.fixture
def sideband(box, monkeypatch):
    """The app is Sideband: its source, and a program that its build takes from PyPI. `asked`: the versions looked up;
    `built`: the ones that pip was given; `fails`: pip ends with an error; `number()`: the recorded build's."""
    source = "[stack.component.source]"
    box.manifest.write_text(box.manifest.read_text().replace('id = "app"', 'id = "sideband"').replace('main = "app"', 'main = "sideband"').replace(
        source, 'build_marker = ".venv/.done"\nbin = ".venv/bin/python"\n'
        'build_inputs = [{ name = "sbapp", value = "2.3.0", command = "pip", token = "sbapp=={value}" }]\n'
        f'build_steps = [{{ argv = [".venv/bin/pip", "install", "sbapp==2.3.0"] }}]\n{source}'))
    box.asked, box.built, box.fails = [], [], False
    run, stream = backends.RealCommandRunner.run, backends.RealCommandRunner.run_streaming

    def ask(self, argv, *a, **kw):
        if "pypi.org" not in argv[-1]:
            return run(self, argv, *a, **kw)
        box.asked.append(argv[-1].split("/")[-2])
        return CommandResult(0, "\n404" if box.asked[-1] == GONE else '{"info": {"version": "%s"}, "urls": [{}]}\n200' % box.asked[-1], "")

    def pip(self, argv, *a, **kw):
        if "sbapp" not in argv[-1]:
            return stream(self, argv, *a, **kw)
        box.built.append(argv[-1].partition("==")[2])
        if box.fails:
            return CommandResult(1, "", "no")
        (box.dest / ".venv/bin").mkdir(parents=True, exist_ok=True)
        (box.dest / ".venv/bin/python").touch()
        return CommandResult(0, "", "")
    monkeypatch.setattr(backends.RealCommandRunner, "run", ask)
    monkeypatch.setattr(backends.RealCommandRunner, "run_streaming", pip)

    def number():
        assert box.svc().unbuilt_components("s") == []
        return (box.dest / ".venv/bin/.lhpc-build-inputs").read_text().split()[2]
    box.number = number
    return box


def _to_manual(box, number):
    _pin(box, number, "sideband")
    assert box.cli("update", "s", "--source", "manual", "--yes") == 0 and box.number() == number


@pytest.mark.parametrize("command", ["update", "auto-install"])
def test_the_number_of_sidebands_program_goes_with_its_source(sideband, capsys, command):
    box = sideband
    verb = [command, *(["s"] if command == "update" else [])]
    assert box.cli("install", "s", "--source", "pinned", "--yes") == 0 and box.cli("build", "s", "--yes") == 0
    assert box.number() == "2.3.0"
    box.git_calls.clear()
    for number in (NUMBER, NEWER, ""):                                       # an own one, another one, a cleared field
        _pin(box, number, "sideband")
        assert box.cli(*verb, "--source", "manual", "--yes") == 0, capsys.readouterr().out
        assert (box.number(), box.selector(), box.head()) == (number or "2.3.0", "manual", box.c[0])
    assert box.asked == [NUMBER, NEWER] and not [c for c in box.git_calls if "clone" in c]
    _to_manual(box, NUMBER)
    assert box.cli(*verb, "--source", "pinned", "--yes") == 0
    assert (box.number(), box.selector()) == ("2.3.0", "pinned")
    assert version_pin.in_effect(Paths(runtime_root=box.rt)) == {}


def test_a_first_install_on_manual_brings_sidebands_number(sideband, capsys):
    _pin(sideband, NUMBER, "sideband")
    rc, out = _run(sideband, capsys, "install", "s", "--source", "manual", "--yes")
    assert rc == 0 and f"its program: version {NUMBER} (your pin)" in out and sideband.cli("build", "s", "--yes") == 0
    assert (sideband.number(), sideband.selector()) == (NUMBER, "manual")


def test_an_install_that_moves_no_source_leaves_sidebands_number(sideband):
    assert sideband.cli("install", "s", "--source", "pinned", "--yes") == 0
    _to_manual(sideband, NUMBER)
    _pin(sideband, NEWER, "sideband")
    sideband.cli("install", "s", "--source", "manual", "--yes")
    assert sideband.number() == NUMBER


def test_a_sideband_release_that_is_gone_since_the_save_moves_nothing(sideband, capsys):
    assert sideband.cli("install", "s", "--source", "dev", "--yes") == 0
    _to_manual(sideband, NUMBER)
    _pin(sideband, GONE, "sideband")
    rc, out = _run(sideband, capsys, "update", "s", "--yes")
    assert rc != 0 and f"PyPI has no version {GONE}" in out and "nothing changed" in out, out
    assert (sideband.number(), sideband.selector(), sideband.built) == (NUMBER, "manual", [NUMBER])
    asked = len(sideband.asked)
    assert sideband.cli("update", "s", "--source", "pinned", "--yes") == 0                  # which asks for no pin
    assert sideband.number() == "2.3.0" and len(sideband.asked) == asked


def test_a_build_of_sideband_that_fails_is_done_by_the_next_update(sideband):
    assert sideband.cli("install", "s", "--source", "pinned", "--yes") == 0
    _to_manual(sideband, NUMBER)
    _pin(sideband, NEWER, "sideband")
    sideband.fails = True
    assert sideband.cli("update", "s", "--yes") != 0 and sideband.svc().unbuilt_components("s") == ["sideband"]
    sideband.fails = False
    assert sideband.cli("update", "s", "--yes") == 0 and sideband.number() == NEWER


def test_a_check_for_updates_compares_sidebands_number_too(sideband, capsys):
    assert sideband.cli("install", "s", "--source", "pinned", "--yes") == 0
    _to_manual(sideband, NUMBER)
    assert _check_detail(sideband, capsys, "sideband")[0] == "as pinned"
    _pin(sideband, NEWER, "sideband")
    assert _status_src(sideband, capsys, "sideband") == "unchecked"          # the verdict was the old number's
    assert _check_detail(sideband, capsys, "sideband")[0] == "pin changed"
    assert sideband.cli("update", "s", "--yes") == 0
    assert _status_src(sideband, capsys, "sideband") == "unchecked"          # never "pin changed", the verdict before it
    _pin(sideband, "", "sideband")
    assert _check_detail(sideband, capsys, "sideband")[0] == "update available"
    assert sideband.cli("update", "s", "--yes") == 0 and _check_detail(sideband, capsys, "sideband")[0] == "current"
    known = sideband.number()
    _pin(sideband, known, "sideband")                                        # the same number, the user's from now on
    assert _check_detail(sideband, capsys, "sideband")[0] == "pin changed"
    assert sideband.cli("update", "s", "--yes") == 0 and sideband.number() == known
    assert version_pin.in_effect(sideband.svc()._paths)["sideband"]["version"] == known
    assert _check_detail(sideband, capsys, "sideband")[0] == "as pinned"


@pytest.mark.parametrize("changed", [True, False])
def test_sidebands_number_is_part_of_what_the_user_confirms(sideband, capsys, monkeypatch, changed):
    assert sideband.cli("install", "s", "--source", "pinned", "--yes") == 0
    _to_manual(sideband, NUMBER)
    _pin(sideband, NEWER, "sideband")
    monkeypatch.setattr(cli, "_confirm", lambda prompt: _pin(sideband, "2.3.3" if changed else NEWER, "sideband") or True)
    rc, out = _run(sideband, capsys, "update", "s")
    assert f"its program: version {NEWER} (your pin)" in out, out
    assert (rc, sideband.number()) == ((1, NUMBER) if changed else (0, NEWER)), out
    assert ("nothing was changed" in out and "version 2.3.3 (your pin)" in out) is changed, out


def test_a_sideband_source_that_cannot_be_moved_keeps_its_number(sideband, capsys):
    assert sideband.cli("install", "s", "--source", "pinned", "--yes") == 0
    _to_manual(sideband, NUMBER)
    _pin(sideband, NEWER, "sideband")
    (sideband.dest / "f").write_text("mine\n")
    rc, out = _run(sideband, capsys, "update", "s", "--yes")
    assert rc != 0 and "local modifications" in out, out
    assert (sideband.number(), sideband.asked[-1]) == (NUMBER, NEWER) and (sideband.dest / "f").read_text() == "mine\n"


def test_sidebands_number_follows_a_source_whose_old_version_could_not_be_put_away(sideband, monkeypatch):
    from lhpc.core.install import Installer
    assert sideband.cli("install", "s", "--source", "pinned", "--yes") == 0
    _to_manual(sideband, NUMBER)
    _pin(sideband, NEWER, "sideband")
    real = Installer.adopt_source

    def active_but_failed(self, *a, **kw):
        act = real(self, *a, **kw)
        act.status, act.detail = "failed", "prior-in-use: the new source is active, its archived prior is kept"
        return act
    monkeypatch.setattr(Installer, "adopt_source", active_but_failed)
    assert sideband.cli("update", "s", "--yes") != 0 and sideband.cli("build", "s", "--yes") == 0
    assert sideband.number() == NEWER


def test_a_number_of_sideband_that_cannot_be_recorded_is_installed_by_the_next_update(sideband, capsys, monkeypatch):
    from lhpc.core import runtime_fs
    assert sideband.cli("install", "s", "--source", "pinned", "--yes") == 0
    _to_manual(sideband, NUMBER)
    _pin(sideband, NEWER, "sideband")
    write = runtime_fs.atomic_write

    def full(paths, path, *a, **k):
        if path.name == "version-pins.json":
            raise OSError(28, "No space left on device")
        return write(paths, path, *a, **k)
    with monkeypatch.context() as disk:
        disk.setattr(runtime_fs, "atomic_write", full)
        rc, out = _run(sideband, capsys, "update", "s", "--yes")
    assert rc != 0 and "its version number was not recorded (state/version-pins.json: [Errno 28] No space left on device)" in out, out
    assert sideband.number() == NUMBER
    assert sideband.cli("update", "s", "--yes") == 0 and sideband.number() == NEWER


@pytest.mark.parametrize("lane", ["dev", "stable"])
def test_auto_install_takes_sideband_from_another_lane_to_its_number(sideband, capsys, lane):
    assert sideband.cli("install", "s", "--source", lane, "--yes") == 0 and sideband.cli("build", "s", "--yes") == 0
    _pin(sideband, NUMBER, "sideband")
    assert sideband.cli("auto-install", "--source", "manual", "--yes") == 0, capsys.readouterr().out
    assert (sideband.number(), sideband.selector(), sideband.head()) == (NUMBER, "manual", sideband.c[0])


# --- the MeshCom firmware: a pin of its own, built by the QEMU node ---

@pytest.fixture
def meshcom(box, monkeypatch):
    """The app is MeshCom's QEMU node, whose build fetches the firmware, the stack's second source. `built`: the commits
    that it was built with."""
    box.use(GH, lib=True)
    text = box.manifest.read_text().replace('id = "s"', 'id = "meshcom"').replace('main = "app"', 'main = "meshcom-qemu"')
    text = text.replace('id = "app"', 'id = "meshcom-qemu"').replace('id = "lib"', 'id = "meshcom-firmware"')
    source = "[stack.component.source]"
    text = text.replace(source, 'build_marker = ".work/.done"\nbin = ".work/bin"\nbuild_steps = [{ argv = ["scripts/setup.sh", "--src", '
                        f'"{OTHER}", "--ref", "{{pin:{LIB}}}", "{{asset}}/scripts/rns-wheel.sh"] }}]\n{source}', 1)
    head, tail = text.rsplit(f'remote = "{GH}"', 1)                           # the firmware's repository is another one
    box.manifest.write_text(f'{head}remote = "{OTHER}"{tail}')
    box.built, stream = [], backends.RealCommandRunner.run_streaming

    def setup(self, argv, *a, **kw):
        if not argv[0].endswith("setup.sh"):
            return stream(self, argv, *a, **kw)
        box.built.append(argv[argv.index("--ref") + 1])
        (box.dest / ".work").mkdir(exist_ok=True)
        (box.dest / ".work/bin").touch()
        return CommandResult(0, "", "")
    monkeypatch.setattr(backends.RealCommandRunner, "run_streaming", setup)
    return box


def test_an_update_builds_the_node_again_for_another_firmware_pin_alone(meshcom, capsys):
    box = meshcom
    assert box.cli("install", "meshcom", "--source", "pinned", "--yes") == 0 and box.cli("build", "meshcom", "--yes") == 0
    _pin(box, box.c[1], "meshcom-firmware")
    assert box.cli("update", "meshcom", "--yes") == 0 and set(box.built) == {box.c[0]}            # Known working stays it

    def update(*lane):
        """The commits that this update built the node with."""
        box.built.clear()
        assert box.cli("update", "meshcom", *lane, "--yes") == 0, capsys.readouterr().out
        assert box.svc().unbuilt_components("meshcom") == []
        return box.built
    assert update("--source", "manual") == [box.c[1]] and (box.head(), box.head(LIB)) == (box.c[0], box.c[1])
    assert update() == []                                                                         # nothing changed
    _pin(box, box.c[2], "meshcom-firmware")
    assert update() == [box.c[2]] and box.head() == box.c[0]
    _pin(box, "", "meshcom-firmware")
    assert update() == [box.c[0]]
    _pin(box, box.c[2], "meshcom-firmware")
    assert update() == [box.c[2]] and update("--source", "pinned") == [box.c[0]]


# --- the lane Manual on an app with a published binary: `app` is in the binary, `br` is a part beside it ---

BR = "src/br"
BR_HOME = "https://github.com/up/br"                # a second address of the same upstream: a pin of its own
READY = "no part in the binary has a pin"


@pytest.fixture
def bin_box(box, git, monkeypatch, binary_receipt, stub_pipeline):
    """`box` with a published binary of the app. `on_binary()`: the app installed from it, the bridge on
    Known working. `pins(app=n, br=n)` saves pins;
    `now()` is (on the binary, commit and lane of the app's checkout, commit and lane of the bridge)."""
    config = box.rt.parent / "gitconfig"
    config.write_text(config.read_text().replace(f"insteadOf = {GH}\n", f"insteadOf = {GH}\n\tinsteadOf = {BR_HOME}\n"))
    source = '[stack.component.source]\npath = "{}"\nremote = "{}"\nbranch = "main"\npin_commit = "{}"\n'
    head = '[[stack.component]]\nid = "{0}"\nname = "{0}"\nkind = "service"\nrun_argv = ["true"]\nreadiness = "process"\n'
    build = 'build_steps = [ { argv = ["touch", "built"] } ]\nbuild_marker = "built"\nartifacts = ["built"]\n'

    def manifest(pin=box.c[0], needs=""):
        box.manifest.write_text(
            '[[stack]]\nid = "s"\nname = "s"\nmain = "app"\n[stack.binary]\nindex_url = "https://example.invalid/i.json"\n'
            'covers = ["app"]\nclone_required = []\npublish_roots = ["build/s"]\nproof_paths = ["build/s/bin"]\n'
            + head.format("app") + build + 'backend_depends = { daemon = ["br"] }\n' + needs
            + '[[stack.component.param]]\nname = "backend"\nkind = "enum"\nchoices = ["daemon"]\ndefault = "daemon"\n'
            + source.format(REL, GH, box.c[0]) + head.format("br") + build + source.format(BR, BR_HOME, pin))
    manifest()
    monkeypatch.setattr(ControllerService, "binary_target", lambda self: "amd64-trixie")
    stub_pipeline(box.svc())
    box.write_manifest = manifest

    def receipt(**over):
        from lhpc.core import binary_receipt as brx
        assert brx.write_receipt(box.svc()._paths, dataclasses.replace(binary_receipt(box.svc(), "s", sha="a" * 64), **over))
    box.receipt = receipt

    def on_binary():
        receipt()
        assert box.cli("install", "s", "--source", "binary", "--yes") == 0 and box.now() == (True, None, (box.c[0], "pinned"))

    def pins(**at):
        lines = "".join(f'{cid} = "{box.c[n]}"\n' for cid, n in at.items())
        (box.rt / "config" / "local.toml").write_text("[pins]\n" + lines)

    def now():
        parts = [(box.head(rel), box.selector(rel)) if (box.rt / rel / ".git").exists() else None for rel in (REL, BR)]
        return (box.svc().on_binary_channel("s"), *parts)
    box.on_binary, box.pins, box.now = on_binary, pins, now
    return box


ON_MANUAL = {"install": ("install", "s", "--source", "manual", "--yes"), "update": ("update", "s", "--source", "manual", "--yes"),
             "auto-install": ("auto-install", "--source", "manual", "--yes")}


@pytest.mark.parametrize("command", ON_MANUAL)
@pytest.mark.parametrize("pins, want", [
    ({}, (True, None, (0, "pinned"))), ({"br": 1}, (True, None, (1, "manual"))),
    ({"app": 1}, (False, (1, "manual"), (0, "manual"))), ({"app": 1, "br": 2}, (False, (1, "manual"), (2, "manual")))],
    ids=["no pin", "beside the binary", "in the binary", "both"])
def test_manual_leaves_the_binary_only_for_a_pin_of_a_part_in_it(bin_box, capsys, command, pins, want):
    box = bin_box
    box.on_binary()
    box.pins(**pins)
    built = box.rt / (BR if want[0] else REL) / "built"
    built.unlink(missing_ok=True)                     # a part that is not built is built, also when nothing moves
    rc, out = _run(box, capsys, *ON_MANUAL[command])
    assert rc == 0 and box.now() == tuple((box.c[p[0]], p[1]) if isinstance(p, tuple) else p for p in want), out
    assert (READY in out) is want[0], out
    if command != "install":                          # an install leaves the build to its own command
        assert built.exists(), out


def test_manual_keeps_an_app_that_was_built_from_source_built(bin_box, capsys):
    box = bin_box
    assert box.cli("install", "s", "--source", "pinned", "--yes") == 0
    box.pins(br=1)
    assert not (box.rt / REL / "built").exists()
    rc, out = _run(box, capsys, "update", "s", "--source", "manual", "--yes")
    assert rc == 0 and box.now() == (False, (box.c[0], "manual"), (box.c[1], "manual")), out
    assert (box.rt / REL / "built").exists(), out     # only its lane changed: a part that is not built is still built


@pytest.mark.parametrize("command", ["install", "update"])
@pytest.mark.parametrize("pins, shown", [({}, "adopt br (pinned"), ({"br": 1}, "adopt br (your pin"), ({"app": 1}, "app: your pin")],
                         ids=["no pin", "beside the binary", "in the binary"])
def test_manual_on_an_app_that_is_not_installed(bin_box, capsys, command, pins, shown):
    box = bin_box
    box.pins(**pins)
    rc, out = _run(box, capsys, command, "s", "--source", "manual")
    assert rc == 0 and (shown if "app" not in pins or command == "install" else f"your pin {box.c[1][:9]}") in out, out
    assert ("sha256-verified" in out and READY in out) is ("app" not in pins), out
    assert "lhpc install s --source binary" not in out and "lhpc install s --yes" not in out, out      # it would lose the pin


@pytest.mark.parametrize("command", ON_MANUAL)
def test_a_cleared_pin_beside_the_binary_goes_back_to_known_working(bin_box, capsys, command):
    box = bin_box
    box.on_binary()
    box.pins(br=1)
    assert box.cli("update", "s", "--source", "manual", "--yes") == 0
    box.pins()
    rc, out = _run(box, capsys, *ON_MANUAL[command])
    assert rc == 0 and box.now() == (True, None, (box.c[0], "pinned")), out


@pytest.mark.parametrize("command, at", [
    (("update", "s", "--yes"), 2), (("update", "--yes"), 2), (("install", "s", "--yes"), 2), (("auto-install", "--yes"), 2),
    (("update", "s", "--source", "binary", "--yes"), 0), (("install", "s", "--source", "binary", "--yes"), 0),
    (("auto-install", "--source", "binary", "--yes"), 0)],
    ids=lambda v: " ".join(v) if isinstance(v, tuple) else "")
def test_only_binary_by_name_takes_the_part_beside_it_from_its_pin(bin_box, capsys, command, at):
    box = bin_box
    box.on_binary()
    box.pins(br=1)
    assert box.cli("update", "s", "--source", "manual", "--yes") == 0 and box.now()[2] == (box.c[1], "manual")
    box.pins(br=2)
    rc, out = _run(box, capsys, *command)
    assert rc == 0 and box.now() == (True, None, (box.c[at], "manual" if at else "pinned")), out
    assert (box.rt / BR / "built").exists()


@pytest.mark.parametrize("command", [("install", "s", "--yes"), ("auto-install", "--yes"), ("update", "s", "--yes"), ("update", "--yes")],
                         ids=" ".join)
@pytest.mark.parametrize("shared", [False, True], ids=["", "with a part in the same folder"])
def test_binary_by_name_after_manual_stays_although_the_pin_is_still_saved(bin_box, capsys, command, shared):
    box = bin_box
    if shared:                                               # as MeshCom's GPS relay, in the folder of the QEMU node
        box.manifest.write_text(
            box.manifest.read_text() + '[[stack.component]]\nid = "relay"\nname = "relay"\nkind = "service"\noptional = true\n'
            'run_argv = ["true"]\nreadiness = "process"\n[stack.component.source]\n'
            f'path = "{REL}"\nremote = "{GH}"\nbranch = "main"\npin_commit = "{box.c[0]}"\n')
    box.pins(app=1)
    assert box.cli("install", "s", "--source", "manual", "--yes") == 0
    kept = source_registry.read_record(Paths(runtime_root=box.rt), REL)          # the checkout stays, its record says manual
    box.receipt(registry_baseline={REL: kept.txn_id})
    assert box.cli("install", "s", "--source", "binary", "--yes") == 0 and box.now()[0]
    rc, out = _run(box, capsys, *command)
    assert rc == 0 and box.now()[0], out


def test_status_versions_names_lhpcs_pin_beside_a_binary_also_after_manual(bin_box, capsys):
    """The user's pin is still saved and the checkout's record still says Manual: the binary follows neither."""
    box = bin_box
    box.pins(app=1)
    assert box.cli("install", "s", "--source", "manual", "--yes") == 0
    assert f"pin={box.c[1][:12]} " in _versions_line(box, capsys)
    box.receipt(registry_baseline={REL: source_registry.read_record(Paths(runtime_root=box.rt), REL).txn_id})
    assert box.cli("install", "s", "--source", "binary", "--yes") == 0
    line = _versions_line(box, capsys)
    assert "built_from=" in line and line.endswith(f"pin={box.c[0][:12]}"), line


@pytest.mark.parametrize("command", ["update", "auto-install"])
def test_the_lane_of_the_part_beside_the_binary_is_recorded_also_at_the_same_commit(bin_box, capsys, command):
    box = bin_box
    box.on_binary()
    target = ("s",) if command == "update" else ()
    for lane, then in (("manual", (1, "manual")), ("binary", (0, "pinned"))):
        box.pins(br=0)
        assert box.cli("update", "s", "--source", "manual" if lane == "binary" else "binary", "--yes") == 0
        box.git_calls.clear()
        rc, out = _run(box, capsys, command, *target, "--source", lane, "--yes")
        assert rc == 0 and box.now()[2] == (box.c[0], then[1]) and "Nothing to do" not in out, out
        assert not [c for c in box.git_calls if "clone" in c] and "nothing is fetched" in out, out
        box.pins(br=1)                               # followed only by a part that is on Manual
        assert box.cli(command, *target, "--yes") == 0 and box.now()[2] == (box.c[then[0]], then[1])


@pytest.mark.parametrize("command, retry", [
    ("install s --source manual", "lhpc install s --source manual --yes"), ("update s --source manual", "lhpc install s --source manual --yes"),
    ("update s", "lhpc update s --yes"), ("install s --source binary", "lhpc install s --source binary --yes")])
def test_a_binary_install_that_is_blocked_names_a_retry_on_the_same_lane(bin_box, capsys, monkeypatch, command, retry):
    from lhpc.core import reslock
    box = bin_box
    box.on_binary()
    box.pins(br=1)
    assert box.cli("update", "s", "--source", "manual", "--yes") == 0
    box.pins(br=2)

    def busy(self, *a, **k):
        raise reslock.ResourceBusy("config", {"operation": "save", "target": "s", "pid": 1})
    monkeypatch.setattr(ControllerService, "_config_stable", busy)
    rc, out = _run(box, capsys, *command.split(), "--yes")
    assert rc != 0 and out.split("Next:")[-1].split() == retry.split(), out


def test_a_binary_that_misses_system_packages_names_a_retry_on_the_same_lane(bin_box, capsys, monkeypatch):
    from lhpc.core import binary_install
    bin_box.pins(br=1)
    monkeypatch.setattr(binary_install, "missing_runtime_deps", lambda entry, installed: ["libulfius2.7"])
    rc, out = _run(bin_box, capsys, "install", "s", "--source", "manual", "--yes")
    assert rc != 0 and "libulfius2.7" in out and out.rstrip().endswith("lhpc install s --source manual --yes"), out


def test_auto_install_leaves_the_binary_when_its_switch_to_manual_is_refused(bin_box, capsys):
    box = bin_box
    assert box.cli("install", "s", "--source", "pinned", "--yes") == 0          # the checkout that the binary keeps
    kept = source_registry.read_record(Paths(runtime_root=box.rt), REL)
    box.receipt(registry_baseline={REL: kept.txn_id})
    (box.dest / "f").write_text("mine\n")
    box.pins(app=1)
    before = box.now()
    rc, out = _run(box, capsys, "auto-install", "--source", "manual", "--yes")
    assert rc == 1 and before[0] and box.now() == before and (box.dest / "f").read_text() == "mine\n", out
    assert "==== s: build" not in out, out


@pytest.mark.parametrize("target, pins, want", [
    ("app", {"br": 1}, (True, None, (1, "manual"))), ("app", {"app": 1}, (False, (1, "manual"), (0, "manual"))),
    ("br", {"app": 1, "br": 2}, (True, None, (2, "manual"))), ("br", {"br": 1}, (True, None, (1, "manual")))],
    ids=["in it, no pin", "in it", "beside it", "beside it alone"])
def test_manual_for_one_part_of_an_app_on_its_binary(bin_box, capsys, target, pins, want):
    box = bin_box
    box.on_binary()
    box.pins(**pins)
    rc, out = _run(box, capsys, "update", target, "--source", "manual", "--yes")
    assert rc == 0 and box.now() == tuple((box.c[p[0]], p[1]) if isinstance(p, tuple) else p for p in want), out
    assert (READY in out) is (target == "app" and want[0]), out          # a part beside it moves alone


@pytest.mark.parametrize("command", ["install", "update", "update as installed"])
@pytest.mark.parametrize("what", [{"br": 2}, {"br": 1, "app": 1}, {"br": 1}], ids=["pin beside it", "pin in it", "nothing"])
def test_a_pin_changed_before_the_yes_leaves_the_binary_and_the_part_beside_it(bin_box, capsys, monkeypatch, command, what):
    box, (verb, *named) = bin_box, command.split()
    box.on_binary()
    box.pins(br=0)
    assert box.cli("update", "s", "--source", "manual", "--yes") == 0
    box.pins(br=1)
    before, taken = box.now(), []
    real = ControllerService._binary_install
    monkeypatch.setattr(ControllerService, "_binary_install", lambda self, sid, apply=False, **kw: (
        taken.append(apply), real(self, sid, apply, **kw))[1])
    monkeypatch.setattr(cli, "_confirm", lambda prompt: box.pins(**what) or True)
    rc, out = _run(box, capsys, verb, "s", *([] if named else ["--source", "manual"]))
    if what == {"br": 1} or (named and "app" in what):         # as installed: the pin of a part in the binary is not asked
        assert rc == 0 and box.now() == (True, None, (box.c[1], "manual")), out
        return
    assert rc != 0 and "nothing was changed" in out and box.now() == before and True not in taken, out


@pytest.mark.parametrize("target, missing, want", [
    ("br", False, (True, None, (2, "manual"))), ("br", True, (True, None, (2, "manual"))),
    ("app", False, (False, (1, "manual"), (2, "manual")))], ids=["beside the binary", "not installed", "in the binary"])
def test_install_takes_one_part_to_manual_as_update_does(bin_box, capsys, target, missing, want):
    box = bin_box
    box.on_binary()
    if missing:
        assert box.cli("uninstall", "br", "--yes") == 0 and box.now()[2] is None
    box.pins(app=1, br=2)
    before = box.now()
    assert box.cli("install", target, "--source", "manual", "--check") == 0 and box.now() == before
    rc, out = _run(box, capsys, "install", target, "--source", "manual", "--yes")
    assert rc == 0 and box.now() == tuple((box.c[p[0]], p[1]) if isinstance(p, tuple) else p for p in want), out


@pytest.mark.parametrize("argv", [("br",), ("br", "--source", "dev"), ("nobody", "--source", "manual")], ids=" ".join)
def test_install_takes_a_part_only_on_manual_and_only_a_known_one(bin_box, capsys, argv):
    box = bin_box
    box.pins(br=2)
    rc, out = _run(box, capsys, "install", *argv, "--yes")
    assert rc != 0 and box.now() == (False, None, None) and ("is a component of the 's' stack" if argv[0] == "br" else "Unknown stack") in out, out


def test_install_of_a_part_keeps_a_commit_made_while_the_question_is_open(box, git, capsys, monkeypatch):
    assert box.cli("install", "s", "--source", "pinned", "--yes") == 0
    _pin(box, box.c[1])
    mine = []
    monkeypatch.setattr(cli, "_confirm", lambda prompt: mine.append(_local_commit(box, git)) or True)
    rc, out = _run(box, capsys, "install", "app", "--source", "manual")
    assert rc != 0 and [box.head()] == mine, out


def test_a_cleared_pin_in_the_binary_before_the_yes_changes_nothing(bin_box, capsys, monkeypatch):
    box = bin_box
    box.on_binary()
    box.pins(app=1)
    before = box.now()
    monkeypatch.setattr(cli, "_confirm", lambda prompt: box.pins() or True)
    rc, out = _run(box, capsys, "install", "s", "--source", "manual")
    assert rc != 0 and "nothing was changed" in out and box.now() == before, out


def test_an_address_saved_while_the_binary_is_installed_is_not_used_for_the_part_beside_it(bin_box, git, monkeypatch):
    box = bin_box
    box.on_binary()
    box.pins(br=1)
    real = ControllerService._binary_install

    def install(self, sid, apply=False, **kw):
        res = real(self, sid, apply, **kw)
        if apply:
            _local(box, f'[remotes]\nbr = "{OTHER}"\n[pins]\nbr = "{box.c[2]}"\n')
        return res
    monkeypatch.setattr(ControllerService, "_binary_install", install)
    assert box.cli("update", "s", "--source", "manual", "--yes") == 0 and box.now()[2] == (box.c[1], "manual")
    assert git(box.rt / BR, "remote", "get-url", "origin") == BR_HOME


def test_manual_without_a_pin_does_not_build_an_app_whose_binary_is_damaged(bin_box, capsys):
    from lhpc.core import binary_receipt as brx
    box = bin_box
    assert box.cli("install", "s", "--source", "pinned", "--yes") == 0          # the checkout that a binary may keep
    box.receipt()
    brx.receipt_path(Paths(runtime_root=box.rt), "s").write_text("{")
    before = box.now()
    rc, out = _run(box, capsys, "install", "s", "--source", "manual", "--yes")
    assert rc != 0 and "receipt" in out and box.now() == before, out


def test_manual_asks_for_the_build_packages_only_when_it_builds(bin_box, capsys):
    box = bin_box
    box.on_binary()
    box.write_manifest(needs='[[stack.component.require]]\ncmd = "no-such-compiler"\ninstall = "sudo apt install compiler"\n')
    assert _run(box, capsys, "install", "s", "--source", "manual", "--yes")[0] == 0
    box.pins(app=1)
    rc, out = _run(box, capsys, "install", "s", "--source", "manual", "--yes")
    assert rc != 0 and "sudo apt install compiler" in out and box.now()[0], out


@pytest.mark.parametrize("lane, address", [("manual", GH), ("manual", OTHER), ("pinned", OTHER)])
def test_a_switch_from_the_binary_takes_a_kept_checkout_to_the_lane_and_the_address(bin_box, git, lane, address):
    """At the same commit too: the checkout that the binary kept says Known working and the address of then."""
    box = bin_box
    assert box.cli("install", "s", "--source", "pinned", "--yes") == 0
    kept = source_registry.read_record(Paths(runtime_root=box.rt), REL)
    box.receipt(registry_baseline={REL: kept.txn_id})
    assert box.now()[0]
    _local(box, f'[remotes]\napp = "{address}"\n[pins]\napp = "{box.c[0]}"\n')
    assert box.cli("install", "s", "--source", lane, "--yes") == 0
    assert box.now()[:2] == (False, (box.c[0], lane)) and _origin(box, git) == (address, address)


def test_the_web_takes_an_app_from_its_binary_to_manual_as_an_install_job(bin_box, web, csrf, monkeypatch):
    from lhpc.core.lifecycle import Lifecycle
    box, started = bin_box, []
    box.on_binary()
    box.pins(app=1)
    monkeypatch.setattr(Lifecycle, "spawn_job", lambda self, name, argv, cwd, env=None: (started.append(argv), (None, None))[1])
    client = web(system=RealSystem(), manifest=box.manifest, paths=Paths(runtime_root=box.rt))
    for target in ("s", "app"):
        # the main part has no row of its own on the page
        shown = _press(client, lane="manual") if target == "s" else htmlq.parse(
            _action(client, csrf, op="update", target=target, source="manual").get_data(as_text=True))
        assert f"your pin {box.c[1][:9]}" in shown.text and "retire the binary install" in shown.text
        started.clear()
        _action(client, csrf, **_sent(shown))
        [argv] = started
        assert [argv[argv.index(o) + 1] for o in ("install", "--source", "--expect-pins")] == ["s", "manual", _sent(shown)["pins"]]
        assert _sent(shown)["pins"]
    box.pins()                                       # without a pin it stays on its binary, and what goes beside it is confirmed
    started.clear()
    shown = htmlq.parse(_action(client, csrf, op="install", source="manual").get_data(as_text=True))
    _action(client, csrf, **_sent(shown))
    [argv] = started
    assert [argv[argv.index(o) + 1] for o in ("install", "--source", "--expect-pins")] == ["s", "manual", _sent(shown)["pins"]]
    assert _sent(shown)["pins"]


def test_the_web_moves_a_part_in_the_binary_to_no_other_lane(bin_box, web, csrf):
    box = bin_box
    box.on_binary()
    before = box.now()
    client = web(system=RealSystem(), manifest=box.manifest, paths=Paths(runtime_root=box.rt))
    for sent in ({}, {"confirmed": "yes"}):
        page = _action(client, csrf, op="update", target="app", source="dev", **sent).get_data(as_text=True)
        assert "is part of the binary of" in page and box.now() == before


def test_a_web_update_that_leaves_the_list_alone_keeps_the_pin_beside_the_binary(bin_box, web, csrf):
    box = bin_box
    box.on_binary()
    client = web(system=RealSystem(), manifest=box.manifest, paths=Paths(runtime_root=box.rt))
    assert _button(client)[1]["value"] == "binary"                  # the bridge on Known working
    box.pins(br=1)
    assert box.cli("update", "s", "--source", "manual", "--yes") == 0
    box.pins(br=2)
    assert " ".join(_button(client)[1].text.split()) == "As installed (Binary (prebuilt), Manual)"
    shown = _press(client)
    assert _sent(shown)["source"] == "" and f"your pin {box.c[2][:9]}" in shown.text
    _action(client, csrf, **_sent(shown))
    assert box.now() == (True, None, (box.c[2], "manual"))


@pytest.mark.parametrize("why", ["the bridge", "a system package"])
def test_a_binary_chosen_by_name_that_fails_names_a_retry_on_binary(bin_box, capsys, monkeypatch, why):
    """The bridge is still recorded on Manual: a bare install would start there and leave the binary for a pin in it."""
    from lhpc.core import binary_install
    box, upstream = bin_box, bin_box.work.parent / "up.git"
    box.on_binary()
    box.pins(br=1)
    assert box.cli("update", "s", "--source", "manual", "--yes") == 0
    box.pins(br=1, app=1)
    with monkeypatch.context() as m:
        if why == "the bridge":
            upstream.rename(upstream.with_name("away"))
        else:
            box.receipt(version="0")
            m.setattr(binary_install, "missing_runtime_deps", lambda entry, installed: ["libulfius2.7"])
        rc, out = _run(box, capsys, "install", "s", "--source", "binary", "--yes")
    if why == "the bridge":
        upstream.with_name("away").rename(upstream)
    retry = out.rstrip().splitlines()[-1].split()
    assert rc != 0 and retry == "lhpc install s --source binary --yes".split(), out
    assert box.cli(*retry[1:]) == 0 and box.now() == (True, None, (box.c[0], "pinned"))


def test_manual_without_a_pin_beside_the_binary_goes_to_no_other_address_than_the_confirmed_one(bin_box, capsys, monkeypatch):
    box = bin_box
    box.on_binary()
    box.pins(br=1)
    assert box.cli("update", "s", "--source", "manual", "--yes") == 0
    box.pins()
    before, local = box.now(), box.rt / "config" / "local.toml"
    monkeypatch.setattr(cli, "_confirm", lambda prompt: local.write_text('[remotes]\nbr = "https://github.com/me/bridge"\n') or True)
    rc, out = _run(box, capsys, "update", "s", "--source", "manual")
    assert rc != 0 and "nothing was changed" in out and box.now() == before, out


def test_an_address_that_only_the_installer_reads_is_not_the_confirmed_one(bin_box, capsys, monkeypatch):
    """Saved in between: the plan's own reading still has the confirmed address."""
    box, real, armed = bin_box, ControllerService._installer, []
    box.on_binary()
    box.pins(br=1)

    def installer(self):
        inst = real(self)
        if armed:
            inst.config = dataclasses.replace(inst.config, remotes={"br": "https://github.com/me/bridge"})
        return inst
    monkeypatch.setattr(ControllerService, "_installer", installer)
    monkeypatch.setattr(cli, "_confirm", lambda prompt: armed.append(1) or True)
    before = box.now()
    rc, out = _run(box, capsys, "update", "s", "--source", "manual")
    assert rc != 0 and "nothing was changed" in out and box.now() == before, out


@pytest.mark.parametrize("pins", [{}, {"br": 1}, {"app": 1}], ids=["no pin", "beside the binary", "in the binary"])
def test_auto_install_on_manual_runs_the_host_test_only_of_an_app_that_it_builds(bin_box, pins):
    box = bin_box
    box.manifest.write_text(box.manifest.read_text().replace("build_steps =", 'test_argv = ["touch", "tested"]\nbuild_steps ='))
    box.on_binary()
    box.pins(**pins)
    assert box.svc().auto_install(apply=True, source="manual", tests=True, emit=lambda line: None).ok
    [row] = box.svc().auto_install_status()["stacks"]
    assert box.now()[0] is ("app" not in pins) and (box.rt / REL / "tested").exists() is ("app" in pins)
    assert (row["tests"]["ran"], row["tests"]["ok"]) == ((True, True) if "app" in pins else (False, None)), row
    assert "app" in pins or "binary install" in row["tests"]["detail"]


@pytest.mark.parametrize("command", ["install", "update"])
def test_the_part_beside_the_binary_put_on_manual_before_the_yes_is_not_taken_back_unseen(bin_box, capsys, monkeypatch, command):
    box, applied = bin_box, []
    assert box.cli("install", "s", "--source", "pinned", "--yes") == 0
    monkeypatch.setattr(ControllerService, "_binary_install", lambda self, stack_id, apply=False, **kw: (
        applied.append(apply), ActionResult(True, "binary", data={"changes": 1}))[1])
    box.pins(br=1)
    monkeypatch.setattr(cli, "_confirm", lambda prompt: box.cli("update", "br", "--source", "manual", "--yes") == 0)
    rc, out = _run(box, capsys, command, "s", "--source", "binary")
    assert rc != 0 and "nothing was changed" in out and applied == [False], out
    assert box.now()[2] == (box.c[1], "manual")
    monkeypatch.setattr(cli, "_confirm", lambda prompt: True)
    rc, out = _run(box, capsys, command, "s", "--source", "binary")
    assert rc == 0 and f"update br (pinned {box.c[0][:9]})" in out and box.now()[2] == (box.c[0], "pinned"), out


@pytest.mark.parametrize("command", ["install", "update"])
def test_manual_without_a_pin_does_not_take_back_a_part_put_on_manual_before_the_yes(bin_box, capsys, monkeypatch, command):
    box = bin_box
    box.on_binary()
    box.write_manifest(pin=box.c[2])                  # the bridge has a move to confirm

    def meanwhile(prompt):
        box.pins(br=1)
        moved = box.cli("update", "br", "--source", "manual", "--yes") == 0
        box.pins()
        return moved
    monkeypatch.setattr(cli, "_confirm", meanwhile)
    rc, out = _run(box, capsys, command, "s", "--source", "manual")
    assert rc != 0 and "nothing was changed" in out and box.now() == (True, None, (box.c[1], "manual")), out
    monkeypatch.setattr(cli, "_confirm", lambda prompt: True)
    rc, out = _run(box, capsys, command, "s", "--source", "manual")
    assert rc == 0 and box.now() == (True, None, (box.c[2], "pinned")), out


def test_an_install_from_sources_does_not_take_back_a_part_put_on_manual_before_the_yes(bin_box, capsys, monkeypatch):
    box = bin_box
    box.on_binary()
    box.pins(br=1)
    monkeypatch.setattr(cli, "_confirm", lambda prompt: box.cli("update", "br", "--source", "manual", "--yes") == 0)
    rc, out = _run(box, capsys, "install", "s", "--source", "pinned")
    assert rc != 0 and "nothing was changed" in out and box.now() == (True, None, (box.c[1], "manual")), out
    monkeypatch.setattr(cli, "_confirm", lambda prompt: True)
    rc, out = _run(box, capsys, "install", "s", "--source", "pinned")
    assert rc == 0 and box.now() == (False, (box.c[0], "pinned"), (box.c[0], "pinned")), out


@pytest.mark.parametrize("target", ["s", "br"])
@pytest.mark.parametrize("lane, known, pin", [("dev", 0, 1), ("pinned", 1, 0)])
def test_an_update_from_sources_does_not_take_back_a_part_put_on_manual_before_the_yes(
        bin_box, capsys, monkeypatch, lane, known, pin, target):
    box = bin_box
    box.write_manifest(pin=box.c[known])
    assert box.cli("install", "s", "--source", "pinned", "--yes") == 0
    box.pins(br=pin)
    monkeypatch.setattr(cli, "_confirm", lambda prompt: box.cli("update", "br", "--source", "manual", "--yes") == 0)
    rc, out = _run(box, capsys, "update", target, "--source", lane)
    assert rc != 0 and "after the plan you confirmed" in out and box.now()[2] == (box.c[pin], "manual"), out


def test_an_install_that_leaves_the_bridge_where_it_is_does_not_ask_for_its_lane(bin_box, capsys, monkeypatch):
    box = bin_box
    assert box.cli("install", "s", "--source", "pinned", "--yes") == 0
    shutil.rmtree(box.rt / REL)
    box.pins(br=1)
    monkeypatch.setattr(cli, "_confirm", lambda prompt: box.cli("update", "br", "--source", "manual", "--yes") or True)
    rc, out = _run(box, capsys, "install", "s", "--source", "pinned")
    assert rc == 0 and box.now() == (False, (box.c[0], "pinned"), (box.c[1], "manual")), out


# --- on Known working and Latest stable an update leaves a source at that version where it is (`keep_at_pin`) ---

@pytest.fixture
def staying(bin_box):
    """The app has `keep_at_pin`, its bridge has not; `page` is a download without a source, `note` has nothing to build.
    `known(app=n, br=n, page=n)`: LHPC's versions, `bridge=False`: an app without one; `start(lane)`: installed and built there;
    `update(*argv)`: (the parts whose source it fetched, the parts that it built)."""
    box = bin_box
    home = {"app": box.rt / REL, "br": box.rt / BR}
    results = {"app": home["app"] / "built", "br": home["br"] / "built", "page": box.rt / "page"}

    def known(app=0, br=0, page=1, bridge=True):
        box.write_manifest(pin=box.c[br])
        text, marker, pin = box.manifest.read_text(), 'build_marker = "built"\n', f'remote = "{GH}"\nbranch = "main"\npin_commit = "{{}}"\n'
        if not bridge:
            text = text.partition('[[stack.component]]\nid = "br"')[0].replace('backend_depends = { daemon = ["br"] }\n', "")
        box.manifest.write_text(text.replace(marker, marker + "keep_at_pin = true\n", 1).replace(pin.format(box.c[0]), pin.format(box.c[app]))
                                + '[[stack.component]]\nid = "page"\nname = "page"\nkind = "library"\ntx_capable = false\noptional = true\n'
                                f'bin = "page"\nbuild_steps = [ {{ argv = ["{{runtime}}/fetch", "{page}"] }} ]\n'
                                '[[stack.component]]\nid = "note"\nname = "note"\nkind = "library"\ntx_capable = false\noptional = true\n')

    def start(lane):
        assert box.cli("install", "s", "--source", lane, "--yes") == 0 and box.cli("build", "s", "--yes") == 0
        assert box.svc().unbuilt_components("s") == []

    def update(*argv):
        for path in results.values():
            if path.exists():
                os.utime(path, (1, 1))
        for path in home.values():
            if path.exists():
                (path / ".git/seen").touch()
        assert box.cli("update", *(argv or ("s",)), "--yes") == 0
        assert box.svc().unbuilt_components("s") == []
        return ({cid for cid, path in home.items() if path.exists() and not (path / ".git/seen").exists()},
                {cid for cid, path in results.items() if path.exists() and path.stat().st_mtime != 1})
    known()
    (box.rt / "fetch").write_text('#!/bin/sh\necho "$1" > "$(dirname "$0")/page"\n')
    (box.rt / "fetch").chmod(0o755)
    box.known, box.start, box.update, box.results = known, start, update, results
    return box


ALL = ({"app", "br"}, {"app", "br", "page"})
IN_PLACE = ({"br"}, {"app", "br", "page"})
BRIDGE = ({"br"}, {"br", "page"})                                  # the page is fetched at each update, as by a build of the app


def _plan(box, capsys, *argv):
    """The dry run's line of each part."""
    rc, out = _run(box, capsys, "update", *(argv or ("s",)))
    assert rc == 0, out
    return {cid: ln for ln in out.splitlines() for cid in ("app", "br") if ln.startswith(f"  {cid}: ")}


@pytest.mark.parametrize("lane", ["pinned", "stable"])
def test_an_update_leaves_the_app_at_its_version_where_it_is(staying, capsys, lane):
    box = staying
    box.start(lane)
    plan = _plan(box, capsys)
    assert "nothing is fetched" in plan["app"] and "this update fetches" in plan["br"], plan
    (box.dest / "mine.txt").write_text("a file that upstream does not have\n")
    assert [box.update(), box.update(), box.update("s", "--source", lane)] == [BRIDGE] * 3
    assert (box.dest / "mine.txt").exists() and box.selector() == lane


def test_an_app_that_goes_to_another_lane_at_the_same_commit_stays(staying, capsys):
    """Manual, Latest stable and Known working at one commit: only the lane in the record follows."""
    box = staying
    box.start("pinned")
    assert box.update("s", "--source", "manual") == (set(), set())
    assert box.update("s", "--source", "pinned") == (set(), {"page"}) and box.selector() == "pinned"
    assert "nothing is fetched" in _plan(box, capsys, "s", "--source", "stable")["app"]
    assert box.update("s", "--source", "stable") == BRIDGE and (box.head(), box.selector()) == (box.c[0], "stable")
    assert "nothing is fetched" in _plan(box, capsys, "s", "--source", "pinned")["app"]
    assert box.update("s", "--source", "pinned") == BRIDGE and box.selector() == "pinned"


def test_on_development_an_update_fetches_the_app_each_time(staying):
    staying.start("dev")
    assert staying.update() == ALL


def test_an_app_at_its_pin_stays_when_development_does_not_answer(staying, monkeypatch):
    """The update falls back to Known working, where the app stands: a fresh source might not build any more, nor this one again."""
    box, adopt = staying, Installer.adopt_source
    box.start("dev")
    box.known(app=box.c.index(box.head()))
    monkeypatch.setattr(Installer, "adopt_source", lambda self, comp, **kw: PlanAction("adopt", "", "x", status="failed", detail="no answer")
                        if kw["source"] == "dev" else adopt(self, comp, **kw))
    assert box.update() == BRIDGE and box.selector() == "pinned"


def test_a_bridge_that_moves_is_built_beside_the_app_that_stays(staying):
    box = staying
    box.start("pinned")
    box.known(br=1)
    assert box.update() == BRIDGE and box.head(BR) == box.c[1]


@pytest.mark.parametrize("beside, want", [("a bridge", BRIDGE), ("a bridge, no page yet", BRIDGE), ("a bridge on Manual", (set(), {"page"})),
                                          ("no bridge", (set(), {"page"}))],
                         ids=["a bridge", "no page yet", "a bridge on Manual", "no bridge"])
def test_a_new_page_comes_with_an_update_that_leaves_the_app(staying, beside, want):
    """LHPC names a new version of the page. The file that is there does not show it: every part reads built."""
    box, bridge = staying, beside != "no bridge"
    box.known(bridge=bridge)
    box.start("pinned")
    if beside == "a bridge on Manual":
        assert box.cli("update", "br", "--source", "manual", "--yes") == 0
    box.known(page=2, bridge=bridge)
    if beside == "a bridge, no page yet":
        box.results["page"].unlink()
    assert box.update() == want and box.results["page"].read_text() == "2\n"


@pytest.mark.parametrize("left", ["no marker", "built.rev", "built"])
def test_an_app_at_its_pin_without_a_finished_build_is_built_where_it_is(staying, capsys, left):
    """Its marker is gone, or Ctrl-C broke a build off: before the build's record, or between that and its marker."""
    box = staying
    box.start("pinned")
    (box.dest / "libs").write_text("what an earlier build fetched\n")
    if left == "no marker":
        box.results["app"].unlink()
    else:
        with durable_writes(box.rt) as log:
            assert box.cli("build", "app", "--yes") == 0
        run_interrupted(box.rt, lambda: box.cli("build", "app", "--yes"), fail_at=log.index(("atomic_write", f"{REL}/{left}")),
                        exc=KeyboardInterrupt)
    assert box.svc().unbuilt_components("s") == ["app"] and "nothing is fetched" in _plan(box, capsys)["app"]
    assert box.update() == IN_PLACE and (box.dest / "libs").exists()


MOVES = {"a new pin": lambda box: box.known(app=1), "a new release": lambda box: box.push_tag("v2.9.0", box.c[1]),
         "another address": lambda box: _local(box, f'[remotes]\napp = "{BR_HOME}"\n')}
MOVED = [("pinned", "a new pin"), ("pinned", "another address"), ("stable", "a new release"), ("stable", "another address")]


@pytest.mark.parametrize("lane, change", MOVED)
def test_an_app_that_is_not_at_its_version_is_fetched_and_built(staying, capsys, lane, change):
    box = staying
    box.start(lane)
    MOVES[change](box)
    at, source = (box.c[0], BR_HOME) if change == "another address" else (box.c[1], GH)
    plan = _plan(box, capsys)["app"]
    assert at[:9] in plan.partition(" to ")[2] and plan.endswith(f", fetched from {source}"), plan
    assert box.update() == ALL and box.head() == at


@pytest.mark.parametrize("lane, change", [*MOVED, ("pinned", ""), ("stable", "")])
def test_an_app_that_the_plan_leaves_is_not_replaced_by_what_changed_before_the_yes(staying, web, csrf, monkeypatch, lane, change):
    """Its build may be one that cannot be made again: the plan is shown once more, and the next yes is for that one."""
    box = staying
    box.start(lane)
    monkeypatch.setattr(ControllerService, "spawn_web_job", lambda self, op, target, *a, **k: (f"build-{target}.log", "admitted", ""))
    console = lambda: web(system=RealSystem(), manifest=box.manifest, paths=Paths(runtime_root=box.rt))  # noqa: E731
    app = lambda doc: next(pre.text for pre in doc.find("pre", class_="next") if pre.text.startswith("app: ")).partition(" br: ")[0]  # noqa: E731
    shown = _press(console())
    assert "nothing is fetched" in app(shown)
    if change:
        MOVES[change](box)
    (box.rt / BR / ".git/seen").touch()
    client = console()                                             # LHPC starts it again when it updates itself
    yes = {k: v for k, v in _sent(shown).items() if k != "_csrf"}
    after = htmlq.parse(_action(client, csrf, **yes).get_data(as_text=True))
    assert box.results["app"].exists() and box.head() == box.c[0]
    assert ("nothing was changed" in after.text) == (box.rt / BR / ".git/seen").exists() == bool(change)
    if change:
        assert ", fetched from " in app(after)
        _action(client, csrf, **_sent(after))
        assert not box.results["app"].exists()


def _ahead(box, git):
    box.push_tag("v2.7.1", box.c[1])
    box.start("stable")
    box.drop_tags("v2.7.1")


def _ahead_by_hand(box, git):
    box.start("stable")
    box.push_tag("v2.7.1", box.c[1])
    git(box.dest, "fetch", "-q", str(box.work), "main")
    git(box.dest, "checkout", "-q", "--detach", box.c[2])


def _update_app(box, *argv, remotes=""):
    """Another update before the yes, with these `[remotes]`; they are gone again after it."""
    _local(box, remotes)
    assert box.cli("update", "app", *argv, "--yes") == 0
    _local(box, "")


BETWEEN = {"another release": (lambda box, git: (box.start("stable"), box.push_tag("v2.7.1", box.c[1])),
                               lambda box, git: box.push_tag("v2.9.0", box.c[2])),
           "a first newer release": (_ahead, lambda box, git: box.push_tag("v2.9.0", box.c[2])),
           "its checkout, back at the recorded commit": (_ahead_by_hand, lambda box, git: git(box.dest, "checkout", "-q", "--detach", box.c[0])),
           "an update to another lane": (lambda box, git: (box.known(app=1), box.start("pinned")),
                                         lambda box, git: _update_app(box, "--source", "stable")),
           "an update from another address": (lambda box, git: box.start("pinned"),
                                              lambda box, git: _update_app(box, remotes=f'[remotes]\napp = "{BR_HOME}"\n'))}


@pytest.mark.parametrize("change", BETWEEN)
def test_a_yes_on_the_terminal_holds_only_for_the_app_that_its_plan_showed(staying, git, capsys, monkeypatch, change):
    """The plan names a release to fetch, keeps an app that is ahead of the release, or leaves one at its version."""
    box, seen = staying, [staying.rt / rel / ".git/seen" for rel in (REL, BR)]
    before, move = BETWEEN[change]
    before(box, git)
    monkeypatch.setattr(cli, "_confirm", lambda prompt: (move(box, git), [path.touch() for path in seen]))
    rc, out = _run(box, capsys, "update", "s", *(["--source", "pinned"] if "lane" in change else []))
    assert rc != 0 and "nothing was changed" in out and all(path.exists() for path in seen), out


def test_an_app_that_goes_from_manual_to_a_new_pin_is_built_whole(staying):
    """Its bridge is at its own pin already: only its lane changes."""
    box = staying
    box.start("pinned")
    assert box.update("s", "--source", "manual") == (set(), set())
    box.known(app=1)
    assert box.update("s", "--source", "pinned") == ({"app"}, {"app", "br", "page"}) and box.head() == box.c[1]


@pytest.mark.parametrize("why", ["on Manual", "ahead of its pin", "not named"])
def test_an_app_that_stays_for_another_reason_is_built_when_its_bridge_moves(staying, why):
    box = staying
    box.known(app=int(why != "not named"))
    box.start("pinned")
    if why == "on Manual":
        assert box.update("s", "--source", "manual") == (set(), set())
    box.known(app=int(why == "on Manual"), br=1)
    head = box.head()
    assert box.update("br" if why == "not named" else "s") == IN_PLACE and box.head() == head


def _own_origin(box, git):
    git(box.dest, "remote", "set-url", "origin", OTHER)


def _own_signers(box, git):
    _local(box, f'[provenance]\ntrusted_signers = ["{"A" * 40}"]\n')


def _own_edit(box, git):
    (box.dest / "f").write_text("mine\n")


@pytest.mark.parametrize("change, says", [(_own_origin, "ownership/identity not proven"), (_own_signers, "provenance blocked"),
                                          (_own_edit, "local modifications")], ids=["origin", "signers", "edit"])
def test_an_app_at_its_pin_that_fails_a_check_of_its_source_is_refused(staying, git, capsys, change, says):
    box = staying
    box.start("pinned")
    change(box, git)
    rc, out = _run(box, capsys, "update", "s", "--yes")
    assert rc != 0 and any(ln.startswith("  [failed] app: ") and says in ln for ln in out.splitlines()), out


@pytest.mark.parametrize("built, jobs", [(True, ["br", "page"]), (False, ["s"])], ids=["the app stays built", "the app is not built"])
def test_the_console_starts_a_job_for_each_part_that_an_update_leaves(staying, web, monkeypatch, built, jobs):
    box, started = staying, []
    box.start("pinned")
    if not built:
        box.results["app"].unlink()
    monkeypatch.setattr(ControllerService, "spawn_web_job", lambda self, op, target, *a, **k: (started.append((op, target)) or f"build-{target}.log", "admitted", ""))
    client = web(system=RealSystem(), manifest=box.manifest, paths=Paths(runtime_root=box.rt))
    client.post("/action", data=_sent(_press(client)))
    assert started == [("build", target) for target in jobs]


def test_a_box_that_leaves_its_binary_builds_the_app(staying):
    """The app's source is there, built before the binary came."""
    box = staying
    box.start("pinned")
    box.receipt()
    box.pins(app=0, br=1)
    assert box.svc().on_binary_channel("s")
    assert box.update("s", "--source", "manual") == ALL and not box.svc().on_binary_channel("s")


def test_beside_a_binary_an_update_builds_the_bridge_alone(staying):
    box = staying
    box.on_binary()
    box.known(br=1)
    (box.rt / BR / ".git/seen").touch()
    assert box.cli("update", "s", "--yes") == 0
    assert box.now() == (True, None, (box.c[1], "pinned")) and not (box.rt / BR / ".git/seen").exists() and box.results["br"].exists()
