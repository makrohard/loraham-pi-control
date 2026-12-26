"""The user's own pins (`[pins]` in config/local.toml): what a save accepts, looks up and stores.

Through `save_config_bundle`, the save behind the page and the command, and through `lhpc pin`. The repositories are local
bare ones behind git's `insteadOf` rewrite (the remote policy admits https:// only); nothing reaches the network."""
import tomllib

import pytest

from lhpc.adapters.cli import main as cli
from lhpc.core import config, manual_pin, service_params
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import RealCommandRunner, RealSystem
from lhpc.core.services import ControllerService

HOME = "https://github.com/up/app"
FORK = "https://github.com/me/app"
AWAY = "https://github.com/up/gone"               # no repository behind it
OLD = "0" * 40


@pytest.fixture
def box(tmp_path, git, make_repo):
    """Stack s: `app` and `tool` in one folder of HOME; stack t: `chat` in its own folder of HOME, and `lib` elsewhere.
    HOME has main, a branch `side` and a commit that only a pull request holds; FORK has main and one commit more."""
    work = tmp_path / "up"
    main = make_repo(work, {"f": "1\n"})
    git(work, "branch", "-M", "main")

    def commit(name):
        git(work, "checkout", "-q", "-b", name, main)
        (work / "g").write_text(name)
        git(work, "add", "g")
        git(work, "commit", "-qm", name)
        return git(work, "rev-parse", "HEAD")
    side, pull, fork = commit("side"), commit("pull"), commit("fork")
    git(work, "tag", "-a", "-m", "v1", "v1", main)
    for name, refs in (("home", ["main", "side", "v1", "pull:refs/pull/1/head"]), ("fork", ["main", "fork"])):
        git(tmp_path, "init", "-q", "--bare", str(tmp_path / f"{name}.git"))
        git(work, "push", "-q", str(tmp_path / f"{name}.git"), *refs)
    cfg = tmp_path / "gitconfig"
    cfg.write_text("".join(f'[url "file://{tmp_path}/{name}.git"]\n\tinsteadOf = {url}\n\tinsteadOf = {url}.git\n'
                           for name, url in (("home", HOME), ("fork", FORK), ("gone", AWAY)))
                   + '[protocol "file"]\n\tallow = always\n')

    def comp(cid, path, remote, kind="service"):
        return (f'[[stack.component]]\nid = "{cid}"\nname = "{cid}"\nkind = "{kind}"\ntx_capable = false\n'
                + ('run_argv = ["true"]\nreadiness = "process"\n' if kind == "service" else "")
                + f'[stack.component.source]\npath = "{path}"\nremote = "{remote}"\nbranch = "main"\npin_commit = "{main}"\n')
    (tmp_path / "m.toml").write_text(
        '[[stack]]\nid = "s"\nname = "s"\nmain = "app"\n' + comp("app", "src/app", HOME) + comp("tool", "src/app", HOME, "library")
        + '[[stack]]\nid = "t"\nname = "t"\nmain = "chat"\n' + comp("chat", "src/chat", HOME + ".git")
        + comp("lib", "src/lib", AWAY, "library"))
    (tmp_path / "rt" / "config").mkdir(parents=True)

    class Runner(RealCommandRunner):
        def run(self, argv, timeout, cwd=None, env=None):
            if "fetch" in argv:
                b.asked.append(argv[-2:])
                with config.config_lock(b.paths, timeout=0):      # raises when the save holds it: a lookup never does
                    b.meanwhile()
            return super().run(argv, timeout, cwd=cwd, env={
                **(env or {}), "GIT_CONFIG_GLOBAL": str(cfg), "GIT_CONFIG_SYSTEM": "/dev/null"})

    class Box:
        asked: list = []
        paths = Paths(runtime_root=tmp_path / "rt")
        local = tmp_path / "rt" / "config" / "local.toml"
        system = RealSystem()
        system.runner = Runner()
        svc = ControllerService(manifest_path=tmp_path / "m.toml", system=system, paths=paths)

        def meanwhile(self):
            """Another window, while a pin is looked up."""

        def save(self, stack="s", **submitted):
            return self.svc.save_config_bundle(stack, **submitted)

        def pins(self):
            return tomllib.loads(self.local.read_text()).get("pins", {}) if self.local.exists() else {}
    b = Box()
    b.asked = []
    b.main, b.side, b.pull, b.fork, b.tag = main, side, pull, fork, git(work, "rev-parse", "v1")
    return b


def test_a_pin_counts_for_every_part_of_its_repository_and_a_blank_clears_it(box):
    box.local.write_text('keep = 1\n[remotes]\nlib = "https://github.com/x/y"\n')
    saved = box.save(pins={"app": box.side.upper()})
    assert saved.ok, saved.details
    assert box.pins() == {"app": box.side, "tool": box.side, "chat": box.side}      # one folder, and another stack's
    assert any("chat, tool" in line for line in saved.details)                      # the parts it was not entered for
    kept = tomllib.loads(box.local.read_text())
    assert kept["keep"] == 1 and kept["remotes"] == {"lib": "https://github.com/x/y"}
    assert box.save("t", pins={"chat": ""}).ok and box.pins() == {}


@pytest.mark.parametrize("which", ["side", "pull"])
def test_a_commit_of_any_branch_or_pull_request_can_be_pinned(box, which):
    assert box.save(pins={"app": getattr(box, which)}).ok and box.pins()["app"] == getattr(box, which)


@pytest.mark.parametrize("value, why", [
    ("main", "full commit sha (40 characters)"), ("v1", "full commit sha (40 characters)"),
    ("SHORT", "full commit sha (40 characters)"), (OLD, "has no commit 000000000"), ("TAG", "is no commit in")])
def test_what_is_no_commit_there_is_refused_and_nothing_is_saved(box, value, why):
    value = {"SHORT": box.side[:12], "TAG": box.tag}.get(value, value)
    refused = box.save(pins={"app": value})
    assert not refused.ok and any(why in line for line in refused.details), refused.details
    assert not box.local.exists()


def test_a_repository_that_does_not_answer_saves_nothing(box):
    refused = box.save("t", pins={"lib": box.main})
    assert not refused.ok and any(
        "lib: " in line and "check the address" in line and "try again later" in line for line in refused.details)
    assert not box.local.exists()


def test_a_hand_edited_address_that_is_not_allowed_is_never_asked(box, tmp_path):
    before = f'[remotes]\nlib = "file://{tmp_path}/home.git"\n'          # a repository that has the commit
    box.local.write_text(before)
    refused = box.save("t", pins={"lib": box.side})
    assert not refused.ok and any(line.startswith("lib: ") and "local.toml" in line for line in refused.details)
    assert box.asked == [] and box.local.read_text() == before


@pytest.mark.parametrize("save", [lambda box, url: box.save(remotes={"app": url}),
                                  lambda box, url: box.svc.save_component_remote("app", url)], ids=["bundle", "single"])
def test_an_address_that_changes_is_asked_for_the_saved_pin(box, save):
    assert box.save(pins={"app": box.fork}, remotes={"app": FORK}).ok
    kept = box.local.read_text()
    assert not save(box, "").ok and box.local.read_text() == kept          # cleared: HOME has no such commit
    assert box.save(pins={"app": box.side}, remotes={"app": ""}).ok
    before = box.local.read_text()
    refused = save(box, FORK)                                  # the fork has no such commit
    assert not refused.ok and any(f"{FORK} has no commit" in line for line in refused.details)
    assert box.local.read_text() == before
    assert box.save(remotes={"app": FORK}, pins={"app": box.fork}).ok and box.asked[-1] == [FORK, box.fork]


@pytest.mark.parametrize("value", [False, 0, None])
def test_a_value_that_is_no_text_clears_nothing(box, value):
    assert box.save(pins={"app": box.fork}, remotes={"app": FORK}).ok
    before = box.local.read_text()
    assert not box.save(pins={"app": value}).ok and not box.save(remotes={"app": value}).ok
    assert box.local.read_text() == before


@pytest.mark.parametrize("theirs", [f'[remotes]\napp = "{FORK}"\n', '[pins]\nlib = "{main}"\n'], ids=["address", "pin"])
def test_a_save_in_another_window_during_the_lookup_is_not_joined_unseen(box, theirs):
    theirs = theirs.replace("{main}", box.main)
    box.meanwhile = lambda: box.local.write_text(theirs)
    refused = box.save(pins={"app": box.side})                 # HOME has it, the other window's address does not
    assert not refused.ok and any("changed elsewhere meanwhile" in line for line in refused.details), refused.details
    assert box.local.read_text() == theirs
    box.meanwhile = lambda: None
    assert box.save(pins={"app": box.side}).ok is ("pins" in theirs)          # looked up at the address of now


def test_a_repository_has_one_address_from_the_next_save_of_any_of_its_parts(box):
    box.local.write_text(f'[remotes]\nchat = "{FORK}"\n')    # saved when each folder had its own
    assert box.svc._effective_remote(box.svc.stack("s").main_component) == HOME
    refused = box.save(pins={"app": box.side})                 # a pin alone: it must be in both
    assert not refused.ok and any(line.startswith("chat: ") and FORK in line for line in refused.details)
    saved = box.save(pins={"app": box.fork}, remotes={"app": FORK})
    assert saved.ok, saved.details
    assert tomllib.loads(box.local.read_text())["remotes"] == {"app": FORK, "tool": FORK, "chat": FORK}


def test_a_save_that_changes_neither_asks_nobody_and_a_lookup_leaves_nothing_behind(box):
    assert box.save(pins={"app": box.side}).ok
    assert box.asked == [[HOME, box.side]]                     # chat's address is the same one, with .git
    assert box.save(pins={"app": box.side}, remotes={"app": ""}).ok and len(box.asked) == 1
    assert not list(box.paths.under("state").glob("lhpc-pin-*"))


def test_two_pins_for_one_repository_and_another_stacks_part_are_refused(box):
    refused = box.save(pins={"app": box.main, "tool": box.side, "lib": box.main})
    assert not refused.ok and len(refused.details) == 2 and box.asked == []
    assert "'lib'" in refused.details[0] and "app, tool" in refused.details[1]
    assert not box.local.exists()


def test_a_hand_edited_value_that_is_no_full_sha_is_no_pin(box):
    box.local.write_text(f'[pins]\napp = "main"\ntool = "{box.side}"\nlib = "v1"\n')
    svc = box.svc
    pin = {c.id: manual_pin.pin_of(svc.config(), svc.stacks(), c) for st in svc.stacks() for c in st.components}
    assert pin == {"app": box.side, "tool": box.side, "chat": box.side, "lib": ""}


# ---- `lhpc pin` --------------------------------------------------------------------------------

@pytest.fixture
def pin(box, monkeypatch, capsys):
    """Runs `lhpc pin ...` on the box: (exit code, what it printed)."""
    monkeypatch.setattr(cli, "ControllerService", lambda: box.svc)

    def run(*args):
        capsys.readouterr()
        rc = cli.main(["pin", *args])
        return rc, capsys.readouterr().out
    return run


def test_the_terminal_sets_shows_and_clears_a_pin(box, pin):
    rc, out = pin("tool", box.side)
    assert rc == 0 and box.pins() == dict.fromkeys(("app", "tool", "chat"), box.side)
    assert "it counts for app, chat too" in out and out.endswith("Next:\n  lhpc install s --source manual\n")
    (box.paths.runtime_root / "src" / "app").mkdir(parents=True)
    assert "  lhpc update tool --source manual\n" in pin("tool", box.pull)[1]
    rc, out = pin()
    assert rc == 0 and "1 set, 1 empty" in out
    own, lib = out[out.index("app"):out.index("lib")], out[out.index("lib"):]
    assert all(part in own for part in ("app", "tool", "chat", box.pull, HOME)) and box.main not in own
    assert all(part in lib for part in ("Known working", box.main, AWAY)) and box.pull not in lib
    rc, out = pin("chat", "--clear")
    assert rc == 0 and box.pins() == {} and "cleared" in out and "Next:" not in out


@pytest.mark.parametrize("target, shown", [("s", ["app"]), ("t", ["app", "lib"]), ("chat", ["app"]), ("lib", ["lib"])])
def test_the_terminal_shows_the_repositories_of_a_stack_or_a_part(pin, target, shown):
    rc, out = pin(target)
    assert rc == 0 and [ln.split(",")[0].strip() for ln in out.splitlines()[1:] if not ln.startswith("   ")] == shown


def test_the_terminal_calls_no_moving_branch_known_working(box, pin, tmp_path):
    manifest = tmp_path / "m.toml"
    head, found, lib = manifest.read_text().rpartition('id = "lib"')
    manifest.write_text(head + found + lib.replace(f'pin_commit = "{box.main}"\n', ""))
    box.svc = ControllerService(manifest_path=manifest, system=box.system, paths=box.paths)
    assert "Known working" in pin("app")[1]
    for part, moving in (("lib", True), ("app", False)):
        for said in (pin(part), pin(part, "--clear")):
            assert said[0] == 0 and part in said[1] and ("default branch" in said[1]) is moving, said


def test_the_terminal_names_an_own_address(box, pin):
    box.local.write_text(f'[remotes]\nchat = "{FORK}"\n')    # saved when each folder had its own
    assert f"address: {HOME} for app, tool\n      address: {FORK} (your own) for chat\n" in pin("app")[1]
    assert box.save(remotes={"app": FORK}).ok
    assert f"address: {FORK} (your own)\n" in pin("app")[1]
    assert pin("s", box.fork)[0] == 0 and box.pins()["chat"] == box.fork        # one repository: the stack's name will do


@pytest.mark.parametrize("args, rc, why", [
    (("app", OLD), 1, "has no commit 000000000"), (("app", "main"), 1, "full commit sha"), (("lib", OLD), 1, "could not be asked"),
    (("t", OLD), 1, "name one of its parts"), (("nix", OLD), 1, "'nix' has no pin"), (("nix",), 1, "'nix' has no pin"),
    (("nix", "--clear"), 1, "'nix' has no pin"), (("app", ""), 2, "lhpc pin app --clear"), (("--clear",), 2, "usage"),
    (("app", OLD, "--clear"), 2, "usage")])
def test_the_terminal_refuses_what_the_page_refuses_and_saves_nothing(box, pin, args, rc, why):
    assert pin("app", box.side)[0] == 0
    before = box.pins()
    got, out = pin(*args)
    assert got == rc and why in out and out.startswith("ERR"), out
    assert box.pins() == before


@pytest.mark.parametrize("reason, words, other", [
    ("", "not saved", "not safely on disk"), (config.SAVED_NOT_SAFE, "not safely on disk", "not saved")])
def test_the_terminal_says_whether_a_save_that_failed_is_in_place(pin, monkeypatch, reason, words, other):
    def commit(*a, **kw):
        raise config.ConfigError("the disk is full", reason=reason)
    monkeypatch.setattr(service_params, "_commit_config", commit)
    rc, out = pin("tool", "--clear")
    assert rc == 1 and "'tool'" in out and words in out and other not in out and "the disk is full" in out
