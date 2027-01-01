"""Graywolf, the Meshtastic web client and the Meshtastic command line tool on the lane Manual, through `lhpc update <part> --source <lane> --yes`.

The fetch scripts and pip are replaced by what they leave on the box, the answers of GitHub and PyPI by recorded ones; the
build around them is the real one."""
import dataclasses
import json
import os
import re
import shutil
import threading

import pytest
from htmlq import parse

from lhpc.adapters.cli import main as cli_main
from lhpc.core import (
    binary_install,
    jobresult,
    jobs,
    manual_pin,
    procident,
    runtime_fs,
    stackupdates,
    version_pin,
    web_client,
)
from lhpc.core import binary_receipt as binary_receipt_mod
from lhpc.core.assets import asset_path
from lhpc.core.install import PlanAction
from lhpc.core.lifecycle import Lifecycle
from lhpc.core.paths import Paths
from lhpc.core.probes import backends
from lhpc.core.probes.backends import CommandResult, RealSystem
from lhpc.core.service_base import ActionResult
from lhpc.core.services import ControllerService

SHA = "c" * 64
OWN, OTHER, GONE = "9.1.1", "9.2.0", "9.9.9"        # versions no manifest names
PARTS = ["graywolf", "meshtastic-web", "meshtastic-cli"]
VENV = "build/tools/meshtastic-cli/.venv"


@pytest.fixture
def box(tmp_path, monkeypatch, capsys, binary_receipt):
    (tmp_path / "config").mkdir()
    monkeypatch.setattr(ControllerService, "binary_target", lambda self: "aarch64-trixie")

    class Box:
        def __init__(self):
            self.fetched, self.fails, self.asked = [], False, []
            self.asking = self.in_the_middle = lambda: None             # called while a number is looked up, while a part is fetched
            self.svc = ControllerService(system=RealSystem(), paths=Paths(runtime_root=tmp_path))

        def pin(self, part, number):
            res = self.svc.save_config_bundle(self.svc.stack_of(part), pins={part: number})
            assert res.ok, res.details

        def update(self, part, *lane, command="update", options=()):
            self.fetched.clear()
            capsys.readouterr()
            rc = cli_main.main([command, part, *(("--source", *lane) if lane else ()), "--yes", *options])
            self.said = capsys.readouterr().out
            return rc == 0

        def update_all(self, lane):
            capsys.readouterr()
            rc = cli_main.main(["update", "--source", lane, "--yes"])
            self.said = capsys.readouterr().out
            return rc == 0

        def known(self, part):
            carrier = "meshtastic" if part == "meshtastic-cli" else part
            return version_pin.known_working(version_pin.manifest_part(self.svc, carrier), part)

        def installed(self, part):
            if part == "graywolf":
                return self.svc.fetched_version_state(part)["installed"]
            if part == "meshtastic-cli":
                return version_pin.tool_version(self.svc._paths)
            return web_client.read_provenance(self.svc._paths).get("web_version", "")

        def built(self, part):
            if part == "meshtastic-cli":                       # its app stays the same intact, built binary install
                return (self.svc.binary_receipt_state("meshtastic")[0] == "valid"
                        and "meshtastic" not in self.svc.unbuilt_components("meshtastic"))
            return self.svc.is_built(self.svc.stack(self.svc.stack_of(part)).component(part))

        def lane(self, part):
            if part != "meshtastic-web":
                return self.svc.stack_lane(part)
            return web_client.selector(web_client.read_provenance(self.svc._paths))
    b = Box()
    binary_receipt(b.svc, "meshtastic", commits=dict.fromkeys(b.svc.binary_spec("meshtastic").covers, "a" * 40))
    monkeypatch.setattr(cli_main, "ControllerService", lambda *a, **k: b.svc)

    def run(self, argv, timeout, cwd=None, env=None):
        if argv[0] == "dpkg":
            return CommandResult(0, "arm64\n", "")
        if argv[0] == "bash":                                  # an update to the newest Graywolf release
            return fetch(argv, env)
        if argv[0] != "curl":
            return CommandResult(1, "", "")
        b.asked.append(argv[-1])
        b.asking()
        number = next((n for n in (OWN, OTHER) if f"/v{n}" in argv[-1] or argv[-1].endswith(f"/meshtastic/{n}/json")), "")
        if "ghcr.io" in argv[-1]:                              # one answer for the registry's three: index, image, history
            number = number or ("any" if "/sha256:" in argv[-1] else "")
            layer = {"digest": f"sha256:{SHA}"}
            body = json.dumps({"manifests": [{**layer, "platform": {"os": "linux", "architecture": "arm64"}}], "config": layer,
                               "layers": [layer], "history": [{"created_by": "ADD ./apps/web/dist . # buildkit"}]})
        elif "pypi.org" in argv[-1]:
            body = '{"info": {"version": "%s"}, "urls": [{}]}' % argv[-1].split("/")[-2]
        else:
            body = f"{SHA}  graywolf_{number}_arm64.deb\n"
        return CommandResult(0, f"{body}\n200" if number else "\n404", "")

    def pip(argv):
        venv = tmp_path / VENV
        if argv[1:3] == ["-m", "venv"]:
            (venv / "bin").mkdir(parents=True)
            return CommandResult(0, "", "")
        b.fetched.append(tuple(argv[-2:]))
        b.in_the_middle()
        if b.fails:
            return CommandResult(1, "", "could not find a version")
        address, commit = argv[-2].partition("git+")[2].rpartition("@")[::2]
        record = venv / "lib/python3.13/site-packages" / f"meshtastic-{'2.7.11' if commit else argv[-2].partition('==')[2]}.dist-info"
        record.mkdir(parents=True)
        if commit:                                             # upstream's number stays that of the last release
            (record / "direct_url.json").write_text(json.dumps({"url": address, "vcs_info": {"vcs": "git", "commit_id": commit}}))
        (venv / "bin/meshtastic").write_text("#!/bin/sh\necho ok\n")
        (venv / "bin/meshtastic").chmod(0o755)
        return CommandResult(0, "", "")

    def fetch(argv, env):
        if VENV in " ".join(argv):
            return pip(argv)
        b.fetched.append((*argv[3:], (env or {}).get("GRAYWOLF_BASE_URL")) if "graywolf" in argv[1] else tuple(argv[3:]))
        b.in_the_middle()
        if b.fails:
            return CommandResult(1, "", "curl: (6) could not resolve host")
        dest = tmp_path / argv[2]
        shutil.rmtree(dest, ignore_errors=True)
        dest.mkdir(parents=True)
        if "graywolf" in argv[1]:
            (dest / ".lhpc-graywolf-version").write_text(f"{argv[3]} arm64\n")
        else:
            (dest / "index.html").write_text(f"client {argv[3]}")
            (dest.parent / "web.provenance").write_text(f"web_version={argv[3]}\nweb_sha256={argv[4]}\nsource=lhpc-manifest\n")
        return CommandResult(0, "", "")
    monkeypatch.setattr(backends.RealCommandRunner, "run", run)
    monkeypatch.setattr(backends.RealCommandRunner, "run_streaming",
                        lambda self, argv, timeout, log_fh, env=None, **kw: fetch(argv, env))
    return b


@pytest.mark.parametrize("part", PARTS)
def test_the_lane_manual_installs_the_pin_and_known_working_without_one(box, part):
    assert box.update(part, "binary")
    known = box.installed(part)
    assert known == box.known(part) and box.lane(part) == "binary"
    box.pin(part, OWN)
    assert box.update(part) and box.installed(part) == known                  # saved, but the lane was not chosen
    assert box.update(part, "manual"), box.said
    assert (box.installed(part), box.lane(part), box.built(part)) == (OWN, "manual", True)
    [crypto] = [a for c in box.svc.stack("meshtastic").components for s in c.build_steps for a in s["argv"]
                if a.startswith("pycryptodomex==")]
    assert box.fetched == [{"graywolf": (OWN, "--from-upstream", ""), "meshtastic-web": (OWN, SHA),
                            "meshtastic-cli": (f"meshtastic=={OWN}", crypto)}[part]]
    assert f"{OWN} (your pin)" in box.said
    box.pin(part, OTHER)
    assert box.update(part) and (box.installed(part), box.lane(part)) == (OTHER, "manual")        # a plain update: the pin
    box.pin(part, "")
    assert box.update(part) and (box.installed(part), box.lane(part), box.built(part)) == (known, "manual", True)
    assert f"{known} (no pin set: Known working)" in box.said
    box.pin(part, OWN)
    assert box.update(part, "manual") and box.update(part, "binary")
    plan = box.said.partition("Next:")[0]
    assert known in plan and OWN not in plan
    assert (box.installed(part), box.lane(part), box.built(part)) == (known, "binary", True)
    assert version_pin.in_effect(box.svc._paths) == {}


def _web_job(box, part, replaced=False):
    """The options of the console's install job of `part`, as its child process gets them."""
    aid, log, paths = "c" * 32, f"install-{part}.log", box.svc._paths
    assert jobs.write_job_marker(paths, log, os.getpid(), part, "install", ident=procident.proc_identity(os.getpid()), attempt_id=aid)
    assert jobresult.reserve(paths, log, aid, "install", part, part, [])

    def another_job():
        box.asking = lambda: None                                              # once: a lookup may ask more than once
        assert jobresult.terminalize(paths, log, aid, "failed") and jobresult.reserve(paths, log, "d" * 32, "install", part, part, [])
    box.asking = another_job if replaced else box.asking                      # after the child passed its first gate
    return ("--web-result", log, "--attempt-id", aid)


@pytest.mark.parametrize("web", [False, True])
@pytest.mark.parametrize("part", PARTS)
def test_an_install_on_manual_does_what_the_update_does(box, part, web):
    assert box.update(part, "binary")
    box.pin(part, OWN)
    box.fetched.clear()
    assert box.svc.install(part, source="manual").ok and box.fetched == []                    # its plan
    if web:                                                                     # confirmed for other pins than the ones of now
        assert not box.update(part, "manual", command="install", options=(*_web_job(box, part), "--expect-pins", "0" * 64))
        assert box.fetched == [] and version_pin.in_effect(box.svc._paths) == {}
    job = _web_job(box, part) if web else ()
    assert box.update(part, "manual", command="install", options=job), box.said
    assert (box.installed(part), box.lane(part), box.built(part)) == (OWN, "manual", True)
    if web:
        result = jobresult.read_one(box.svc._paths, f"install-{part}.log")
        assert (result["state"], result["admitted"]) == ("done", True)


@pytest.mark.parametrize("part", PARTS)
def test_an_install_job_that_was_replaced_before_it_started_changes_nothing(box, part):
    assert box.update(part, "binary")
    known = box.installed(part)
    box.pin(part, OWN)
    assert not box.update(part, "manual", command="install", options=_web_job(box, part, replaced=True))
    assert "superseded" in box.said and box.fetched == []
    assert (box.installed(part), box.lane(part), box.built(part)) == (known, "binary", True)
    assert version_pin.in_effect(box.svc._paths) == {}


@pytest.mark.parametrize("fails", ["gone", "download"])
@pytest.mark.parametrize("part", PARTS)
@pytest.mark.parametrize("lane, back", [("manual", "binary"), ("binary", "manual")])
def test_a_failed_update_leaves_the_part_its_lane_and_its_number(box, part, lane, back, fails):
    if back == "manual":
        box.pin(part, OWN)
    assert box.update(part, back)
    before = box.installed(part), box.lane(part), version_pin.in_effect(box.svc._paths)
    if lane == "manual":
        box.svc._paths.under("config", "local.toml").write_text(f'[pins]\n{part} = "{GONE if fails == "gone" else OTHER}"\n')
    box.fails = True
    assert not box.update(part, lane)
    assert (box.installed(part), box.lane(part), version_pin.in_effect(box.svc._paths)) == before
    if lane == "manual" and fails == "gone":
        assert f"has no version {GONE}" in box.said and box.fetched == []
    # The web client's one marker goes before its fetch: the page stays where it is served, the part reads as not built.
    assert box.built(part) == (part != "meshtastic-web" or (lane, fails) == ("manual", "gone"))


def _newest(box, number):
    path = box.svc._paths.under("state", "graywolf-upstream.json")
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({"latest": number, "checked_at": 1, "error": ""}))


@pytest.mark.parametrize("newest", [OWN, OTHER])
def test_graywolf_leaves_manual_for_the_latest_release_only_when_it_is_installed(box, newest):
    box.pin("graywolf", OWN)
    assert box.update("graywolf", "manual")
    _newest(box, newest)
    box.fails = True
    assert not box.update("graywolf", "stable")
    assert (box.installed("graywolf"), box.lane("graywolf"), box.built("graywolf")) == (OWN, "manual", True)
    box.fails = False
    assert box.update("graywolf", "stable"), box.said
    assert (box.installed("graywolf"), box.lane("graywolf"), box.built("graywolf")) == (newest, "binary", True)


def test_the_console_builds_graywolf_at_the_number_that_was_put_in_effect(box):
    box.pin("graywolf", OWN)
    res = box.svc.update("graywolf", apply=True, source="manual", build=False)
    assert res.ok and res.data["needs_build"] == ["graywolf"] and box.fetched == []
    box.pin("graywolf", OTHER)                                                # saved while the build waits
    assert box.svc.build("graywolf", apply=True).ok and box.installed("graywolf") == OWN


def test_a_rebuild_keeps_the_web_client_at_the_number_in_effect(box):
    box.pin("meshtastic-web", OWN)
    assert box.update("meshtastic-web", "manual")
    box.pin("meshtastic-web", OTHER)
    box.asked.clear()
    assert box.svc.build("meshtastic-web", apply=True).ok and box.asked == []
    assert (box.installed("meshtastic-web"), box.lane("meshtastic-web")) == (OWN, "manual")


@pytest.mark.parametrize("part", PARTS)
def test_a_check_for_updates_on_manual_compares_with_the_pin(box, part):
    box.pin(part, OWN)
    assert box.update(part, "manual")
    assert stackupdates.fetched_releases(box.svc)[part] == stackupdates.UP_TO_DATE
    box.pin(part, OTHER)
    assert stackupdates.fetched_releases(box.svc)[part] == stackupdates.BEHIND
    box.pin(part, "")                              # Known working is older here: an update moves back to it
    assert stackupdates.fetched_releases(box.svc)[part] == stackupdates.BEHIND


def _package_line(web, box):
    """Graywolf's row in the console: (its words, the fields of each form that offers an Update)."""
    doc = parse(web(service_factory=lambda: box.svc).get("/stacks?open=graywolf").get_data(as_text=True))
    row = doc.by_id("stackrow-graywolf")
    fields = [{i["name"]: i["value"] or "" for i in doc.within(f).find("input") if i["name"]}
              | {"source": o["value"] for o in doc.within(f).find("option") if o.has_attr("selected")}
              for f in doc.within(row).find("form") if any(b.text == "Update" for b in doc.within(f).find("button"))]
    return " ".join(doc.within(row).text.split()), fields


def test_graywolfs_row_offers_the_update_to_the_pin_and_no_newer_release_on_manual(box, web, csrf):
    known = box.known("graywolf")
    box.pin("graywolf", OWN)
    assert box.update("graywolf", "manual")
    _newest(box, "9.9.0")
    words, updates = _package_line(web, box)
    assert f"deb {OWN}" in words and "update →" not in words and "upstream 9.9.0" not in words
    assert [f["source"] for f in updates] == ["manual"]                         # the list beside Update starts on its lane
    page = web(service_factory=lambda: box.svc)

    def hint():
        doc = parse(page.get("/stacks?open=graywolf").get_data(as_text=True))
        [mark] = doc.within(doc.by_id("stackrow-graywolf")).find("span", class_="ver-yellow")
        return mark["title"]
    box.pin("graywolf", OTHER)
    assert f"update → {OTHER}" in _package_line(web, box)[0] and "your pin" in hint()
    box.pin("graywolf", "")
    assert "Known working" in hint()
    words, updates = _package_line(web, box)
    assert f"update → {known}" in words
    assert [(f["op"], f["target"]) for f in updates] == [("update", "graywolf")]
    plan = page.post("/action", data={**updates[0], "_csrf": csrf(page)}).get_data(as_text=True)
    assert f"{known} (no pin set: Known working)" in plan
    assert box.update("graywolf", "binary")
    assert "upstream 9.9.0" in _package_line(web, box)[0]


def test_the_web_client_row_shows_the_pin_of_its_line(box):
    known = box.known("meshtastic-web")
    assert web_client.view(box.svc)["options"][-1] == {"line": "manual", "label": f"manual (no pin set: {known})", "disabled": ""}
    box.pin("meshtastic-web", OWN)
    assert box.update("meshtastic-web", "manual")
    row = web_client.view(box.svc)
    assert (row["line"], row["state"], row["options"][-1]["label"]) == ("manual", "current", f"manual {OWN} (your pin)")
    box.pin("meshtastic-web", OTHER)
    assert (web_client.view(box.svc)["state"], web_client.view(box.svc)["pin"]) == ("behind", OTHER)
    assert f"web client {OWN} (manual, behind; pin {OTHER})" in web_client.status(box.svc)


def test_an_update_of_meshtastics_binary_brings_the_web_client_to_its_pin(box):
    box.pin("meshtastic-web", OWN)
    assert box.update("meshtastic-web", "manual")
    box.pin("meshtastic-web", OTHER)
    from lhpc.core.service_base import ActionResult
    assert web_client.after_daemon(box.svc, ActionResult(True, "installed")).ok
    assert (box.installed("meshtastic-web"), box.lane("meshtastic-web")) == (OTHER, "manual")
    box.fetched.clear()
    assert web_client.after_daemon(box.svc, ActionResult(True, "installed")).ok and box.fetched == []       # at its pin


@pytest.mark.parametrize("part", PARTS)
def test_a_cleaned_app_is_installed_again_on_its_usual_lane(box, part):
    box.pin(part, OWN)
    assert box.update(part, "manual")
    assert box.svc.clean(box.svc.stack_of(part), apply=True, purge=True).ok
    assert version_pin.in_effect(box.svc._paths) == {}
    assert box.svc.config().pins[part] == OWN                                 # the saved pin stays


def _full_disk(monkeypatch):
    """The record of the version numbers cannot be written."""
    write = runtime_fs.atomic_write

    def full(paths, path, *a, **k):
        if path.name == "version-pins.json":
            raise OSError(28, "No space left on device")
        return write(paths, path, *a, **k)
    monkeypatch.setattr(runtime_fs, "atomic_write", full)


@pytest.mark.parametrize("op, stack, part", [("clean", "graywolf", "graywolf"), ("uninstall", "meshtastic", "meshtastic-cli")])
def test_a_record_that_cannot_be_written_is_named_and_the_rest_is_removed(box, monkeypatch, op, stack, part):
    box.pin(part, OWN)
    assert box.update(part, "manual")
    if op == "uninstall":
        _owns_the_tool(box)
    _full_disk(monkeypatch)
    res = getattr(box.svc, op)(stack, apply=True, **({"purge": True} if op == "clean" else {}))
    assert not res.ok and "incomplete" in res.summary.lower()
    assert [d for d in res.details if "[fail]" in d] == ["  [fail] state/version-pins.json: [Errno 28] No space left on device"]
    assert box.installed(part) == ""


def _owns_the_tool(box):
    """The receipt of a real install of Meshtastic names the tool's folder."""
    receipt = box.svc.binary_receipt_state("meshtastic")[1]
    binary_receipt_mod.write_receipt(box.svc._paths, dataclasses.replace(receipt, owned_dirs=("build/tools/meshtastic-cli",)))


def _stopped_in_the_middle(box, tmp_path, monkeypatch):
    """A copy of the box as it stands while pip runs: what a power cut leaves."""
    copy = tmp_path.with_name(tmp_path.name + "-cut")
    box.in_the_middle = lambda: shutil.copytree(tmp_path, copy, symlinks=True)
    assert box.update("meshtastic-cli", "manual")
    shutil.rmtree(tmp_path)
    copy.rename(tmp_path)
    box.in_the_middle = lambda: None
    box.svc = ControllerService(system=RealSystem(), paths=Paths(runtime_root=tmp_path))


@pytest.mark.parametrize("fails", [True, False])
def test_an_update_of_the_tool_that_was_stopped_is_finished_or_undone_by_the_next_one(box, tmp_path, monkeypatch, fails):
    assert box.update("meshtastic-cli")
    known = box.installed("meshtastic-cli")
    box.pin("meshtastic-cli", OWN)
    _stopped_in_the_middle(box, tmp_path, monkeypatch)
    assert box.installed("meshtastic-cli") == ""
    assert version_pin.in_effect(box.svc._paths) == {}                          # not the number that was never installed
    box.fails = fails
    assert box.update("meshtastic-cli", "manual") is not fails, box.said
    assert box.installed("meshtastic-cli") == (known if fails else OWN) and box.built("meshtastic-cli")
    assert (box.lane("meshtastic-cli") == "manual") is not fails
    assert not (tmp_path / "state/binary/install.journal.json").exists()


def test_the_tool_at_a_commit_is_told_from_the_release_whose_number_it_has(box, monkeypatch):
    """Known working is a commit that calls itself 2.7.11. The user who pins 2.7.11 gets that release, and back."""
    monkeypatch.setattr(version_pin, "lookup", lambda run, cid, number: ("", ""))
    assert box.update("meshtastic-cli", "pinned")
    known = box.installed("meshtastic-cli")
    assert known == box.known("meshtastic-cli") and len(known) == 40
    box.pin("meshtastic-cli", "2.7.11")
    assert box.update("meshtastic-cli", "manual"), box.said
    assert box.fetched[0][0] == "meshtastic==2.7.11" and box.installed("meshtastic-cli") == "2.7.11"
    assert stackupdates.fetched_releases(box.svc, "meshtastic-cli") == {"meshtastic-cli": stackupdates.UP_TO_DATE}
    box.pin("meshtastic-cli", "")
    assert stackupdates.fetched_releases(box.svc, "meshtastic-cli") == {"meshtastic-cli": stackupdates.BEHIND}
    assert box.update("meshtastic-cli", "pinned") and box.installed("meshtastic-cli") == known


class _Cut(BaseException):
    """The power goes: no handler of the code under test runs."""


def test_an_update_that_was_cut_before_its_number_was_recorded_is_finished_by_the_same_command(box, monkeypatch):
    assert box.update("meshtastic-cli", "pinned")
    box.pin("meshtastic-cli", OWN)

    def cut(*a):
        raise _Cut
    with monkeypatch.context() as m, pytest.raises(_Cut):
        m.setattr(version_pin, "_write", cut)
        box.update("meshtastic-cli", "manual")
    assert box.installed("meshtastic-cli") == OWN and version_pin.in_effect(box.svc._paths) == {}
    assert box.update("meshtastic-cli", "manual"), box.said
    assert (box.installed("meshtastic-cli"), box.lane("meshtastic-cli"), box.built("meshtastic-cli")) == (OWN, "manual", True)


@pytest.mark.parametrize("lane", [("manual",), ()])
def test_a_stopped_update_of_the_tool_is_undone_also_without_network(box, tmp_path, monkeypatch, lane):
    assert box.update("meshtastic-cli")
    known = box.installed("meshtastic-cli")
    box.pin("meshtastic-cli", OWN)
    _stopped_in_the_middle(box, tmp_path, monkeypatch)
    run = backends.RealCommandRunner.run
    monkeypatch.setattr(backends.RealCommandRunner, "run", lambda self, argv, *a, **k: CommandResult(
        6, "", "no network") if argv[0] == "curl" else run(self, argv, *a, **k))
    box.fails = True
    assert not box.update("meshtastic-cli", *lane)
    assert box.installed("meshtastic-cli") == known and box.built("meshtastic-cli") and version_pin.in_effect(box.svc._paths) == {}


def _second(box):
    """A second console or terminal on the same box."""
    return ControllerService(system=RealSystem(), paths=Paths(runtime_root=box.svc._paths.runtime_root))


def test_an_update_that_is_refused_as_busy_leaves_the_number_of_the_running_one(box):
    box.pin("graywolf", OWN)
    ran, recorded = [], []

    def meanwhile():
        if not ran:
            ran.append(True)

            def other():
                res = _second(box).update("graywolf", apply=True, source="binary")
                recorded.extend([res.ok, version_pin.in_effect(box.svc._paths)])
            thread = threading.Thread(target=other)                             # it sees the record alone, as another process
            thread.start()
            thread.join()
    box.in_the_middle = meanwhile
    assert box.update("graywolf", "manual"), box.said
    assert recorded == [False, {}] and (box.installed("graywolf"), box.lane("graywolf")) == (OWN, "manual")


@pytest.mark.parametrize("part", PARTS)
def test_a_job_that_is_superseded_leaves_the_number_that_another_run_installed(box, part, monkeypatch):
    assert box.update(part, "binary")
    box.pin(part, OWN)
    build_at, others = version_pin.build_at, []

    def with_the_other_first(svc, cid, entry, build, *a):
        if others:
            return build_at(svc, cid, entry, build, *a)
        others.append(1)
        return build_at(svc, cid, entry, lambda: (_second(box).update(part, apply=True, source="manual"), build())[1], *a)
    monkeypatch.setattr(version_pin, "build_at", with_the_other_first)
    assert not box.svc.install(part, apply=True, source="manual", on_admit=lambda: False).ok
    assert (box.installed(part), box.lane(part)) == (OWN, "manual")


@pytest.mark.needs_nonroot
@pytest.mark.parametrize("part, lane", [("graywolf", "binary"), ("graywolf", "stable"), ("meshtastic-cli", "pinned")])
def test_the_way_back_from_manual_says_that_the_record_cannot_be_read(box, part, lane):
    box.pin(part, OWN)
    assert box.update(part, "manual")
    _newest(box, OTHER)
    record = box.svc._paths.under("state", "version-pins.json")
    record.chmod(0)
    assert not box.update(part, lane) and "Permission denied: 'version-pins.json'" in box.said
    record.chmod(0o600)
    assert box.update(part, lane) and box.lane(part) != "manual"


@pytest.mark.needs_nonroot
@pytest.mark.parametrize("stack, ok", [("graywolf", False), ("meshcom", True)])
def test_a_clean_says_that_the_record_cannot_be_read_when_it_can_name_a_part_of_it(box, stack, ok):
    box.pin("graywolf", OWN)
    assert box.update("graywolf", "manual")
    box.svc._paths.under("state", "version-pins.json").chmod(0)
    res = box.svc.clean(stack, apply=True, purge=True)
    assert res.ok is ok and any("[fail] state/version-pins.json" in d for d in res.details) is not ok


def test_a_record_that_cannot_be_read_keeps_the_numbers_of_the_other_parts(box, monkeypatch):
    assert box.update("meshtastic-web", "manual") and box.update("graywolf", "binary")
    box.pin("graywolf", OWN)
    record, read = box.svc._paths.under("state", "version-pins.json"), runtime_fs.read_text_regular
    before = record.read_text()

    def unreadable(paths, path, **kw):
        if path == record:
            raise PermissionError(13, "Permission denied")
        return read(paths, path, **kw)
    with monkeypatch.context() as m:
        m.setattr(runtime_fs, "read_text_regular", unreadable)
        assert not box.update("graywolf", "manual")
    assert "Permission denied" in box.said and record.read_text() == before
    assert box.update("graywolf", "manual") and set(version_pin.in_effect(box.svc._paths)) == {"graywolf", "meshtastic-web"}


@pytest.mark.parametrize("part", PARTS)
def test_a_number_that_cannot_be_recorded_is_said(box, part, monkeypatch):
    assert box.update(part, "binary")
    box.pin(part, OWN)
    _full_disk(monkeypatch)
    assert not box.update(part, "manual")
    assert "installed, but its version number was not recorded" in box.said and "No space left on device" in box.said


def test_a_tool_that_could_not_be_put_back_is_said_to_be_gone_until_the_next_update(box, monkeypatch):
    assert box.update("meshtastic-cli")
    box.pin("meshtastic-cli", OWN)
    box.fails = True
    with monkeypatch.context() as broken:
        box.in_the_middle = lambda: broken.setattr(ControllerService, "binary_recover",
                                                   lambda self, **k: (False, "No space left on device"))
        assert not box.update("meshtastic-cli", "manual")
    assert box.installed("meshtastic-cli") == "" and "is not installed now" in box.said
    assert "could NOT be put back: No space left on device" in box.said
    box.fails, box.in_the_middle = False, lambda: None
    assert box.update("meshtastic-cli", "manual") and box.installed("meshtastic-cli") == OWN


def test_the_tool_of_a_built_meshtastic_is_updated_alone_too(box, monkeypatch):
    assert binary_receipt_mod.remove_receipt(box.svc._paths, "meshtastic")
    monkeypatch.setattr(ControllerService, "is_installed", lambda self, sid: sid == "meshtastic")
    box.pin("meshtastic-cli", OWN)
    assert box.update("meshtastic-cli", "manual"), box.said
    box.fails = True
    assert not box.update("meshtastic-cli", "binary")
    assert (box.installed("meshtastic-cli"), box.lane("meshtastic-cli")) == (OWN, "manual")
    assert box.svc.binary_receipt_state("meshtastic")[0] == "absent"
    assert binary_install.read_journal(box.svc._paths)[1] == "absent"


def test_the_tool_waits_while_meshtastic_runs_and_has_two_versions_only(box, monkeypatch):
    assert box.update("meshtastic-cli")
    monkeypatch.setattr(ControllerService, "_binary_running_components", lambda self, sid: ["meshtastic"])
    assert not box.update("meshtastic-cli") and "stop them first" in box.said and box.fetched == []
    for lane in ("dev", "stable"):
        assert not box.update("meshtastic-cli", lane) and "your own pin" in box.said


def test_the_tool_is_not_installed_without_meshtastic(box, monkeypatch):
    monkeypatch.setattr(ControllerService, "is_installed", lambda self, sid: False)
    assert not box.update("meshtastic-cli") and "lhpc install meshtastic --yes" in box.said and box.fetched == []


def test_the_tool_is_not_installed_after_a_first_install_of_meshtastic_that_was_stopped(box):
    binary_install.open_txn(box.svc._paths, "meshtastic", "ab" * 8)           # no earlier receipt: there was no Meshtastic
    assert not box.update("meshtastic-cli") and "lhpc install meshtastic --yes" in box.said and box.fetched == []
    assert binary_install.read_journal(box.svc._paths)[1] == "absent"


def test_an_uninstalled_app_takes_the_lane_of_its_tool_with_it(box):
    for part in PARTS:
        box.pin(part, OWN)
        assert box.update(part, "manual")
    _owns_the_tool(box)
    assert version_pin.forget_removed(box.svc, [])                              # the last step of every uninstall, here of another app
    assert box.lane("meshtastic-cli") == "manual"
    res = box.svc.uninstall("meshtastic", apply=True)
    assert res.ok, res.details
    assert box.installed("meshtastic-cli") == ""
    assert sorted(version_pin.in_effect(box.svc._paths)) == ["graywolf", "meshtastic-web"]     # both are still there


# --- the web client and the tool go with Meshtastic ---

BOTH = ["meshtastic-web", "meshtastic-cli"]


def _follow(box, lane, auto=False):
    """What an update of Meshtastic on `lane` does with its two parts: the lines of its plan, after it was carried out."""
    box.fetched.clear()
    moves = version_pin.app_moves(box.svc, "meshtastic", lane, auto)
    plan = version_pin.app_plan(box.svc, moves)
    res = version_pin.follow_app(box.svc, moves, ActionResult(True, "Meshtastic"))
    assert res.ok, res.details
    return plan


def _names(plan, numbers, whose):
    """The plan has one line for each of the two parts, with its number and whose number it is."""
    return len(plan) == len(BOTH) and all(p in ln and n in ln and whose in ln for ln, p, n in zip(plan, BOTH, numbers, strict=True))


def _pins(box, web="", tool=""):
    (box.svc._paths.runtime_root / "config" / "local.toml").write_text(
        f'[pins]\nmeshtastic-web = "{web}"\nmeshtastic-cli = "{tool}"\n')


def _lines(box):
    return [line.strip() for line in box.said.splitlines()]


def _state(box):
    return [(box.installed(p), box.lane(p), box.built(p)) for p in BOTH]


def test_meshtastic_on_manual_brings_its_parts_to_their_numbers(box):
    known = [box.known(p) for p in BOTH]
    assert box.update(BOTH[0], "binary") and box.update(BOTH[1], "pinned")
    assert _names(_follow(box, "manual"), known, "Known working") and box.fetched == []
    assert box.fetched == [] and _state(box) == [(k, "manual", True) for k in known]
    _pins(box, web=OWN, tool=OTHER)                                             # followed from now on, also without a lane
    assert _names(_follow(box, ""), (OWN, OTHER), "your pin")
    assert _state(box) == [(OWN, "manual", True), (OTHER, "manual", True)]
    assert _follow(box, "") == _follow(box, "manual") == [] and box.fetched == []
    assert _names(_follow(box, "binary"), known, "Known working")
    assert _state(box) == [(k, "binary", True) for k in known]
    assert _follow(box, "") == _follow(box, "pinned") == []                     # not on Manual: as before this lane


@pytest.mark.parametrize("damaged", ["", "{}", '{"vcs_info": {"commit_id": "2.7.11"}}'])
def test_a_tool_whose_commit_cannot_be_read_is_not_taken_for_the_release_of_its_number(box, monkeypatch, damaged):
    """Its app then installs the user's release, and does not say that it is there already."""
    monkeypatch.setattr(version_pin, "lookup", lambda run, cid, number: ("", SHA))
    assert box.update("meshtastic-web", "binary") and box.update("meshtastic-cli", "pinned")
    [record] = (box.svc._paths.runtime_root / VENV).glob("lib/python3*/site-packages/*/direct_url.json")
    record.write_text(damaged)
    _pins(box, tool="2.7.11")
    assert "nothing is downloaded" not in _follow(box, "manual")[1]
    assert box.fetched[0][0] == "meshtastic==2.7.11" and box.installed("meshtastic-cli") == "2.7.11"


def test_the_number_of_today_as_a_pin_becomes_the_users_without_a_download(box, monkeypatch):
    """Else it would leave with LHPC's own, when that moves on. The web client's, on a manifest that names a release of it: a
    commit is no version that a user can pin, and the tool of today is one."""
    monkeypatch.setattr(version_pin, "lookup", lambda run, cid, number: ("", SHA))
    web, known = BOTH[0], "8.1.1"
    copy = box.svc._paths.runtime_root / "manifest.toml"
    copy.write_text(re.sub(r'(?<=meshtastic-web-assets\.sh", "{runtime}/build/tools/meshtastic-web/web", ")[^"]+', known,
                           asset_path("manifest.example.toml").read_text()))
    box.svc = ControllerService(system=RealSystem(), paths=box.svc._paths, manifest_path=copy)
    assert box.known(web) == known
    assert box.update(web, "manual") and box.update(BOTH[1], "manual")
    for pin, origin in ((known, "your pin"), ("", "Known working")):
        _pins(box, web=pin)
        [line] = _follow(box, "")
        assert web in line and known in line and origin in line
        assert version_pin.in_effect(box.svc._paths)[web]["version"] == pin
        assert box.fetched == [] and _follow(box, "") == []


@pytest.mark.parametrize("part", PARTS)
def test_without_a_pin_a_part_is_behind_when_lhpcs_number_has_moved_on(box, part):
    assert box.update(part, "manual")
    assert version_pin.behind(box.svc, part, box.known(part)) is False
    assert version_pin.behind(box.svc, part, "0.0.1") is True                  # what an older LHPC installed


def test_the_number_of_today_as_graywolfs_pin_is_an_update(box):
    assert box.update("graywolf", "manual") and not box.svc.fetched_version_state("graywolf")["has_update"]
    box.svc._paths.under("config", "local.toml").write_text(f'[pins]\ngraywolf = "{box.known("graywolf")}"\n')
    assert box.svc.fetched_version_state("graywolf")["has_update"]


@pytest.mark.parametrize("app", ["daemon", "graywolf", "reticulum"])
def test_another_app_brings_no_part(box, app):
    assert version_pin.app_moves(box.svc, app, "manual") == []


def test_parts_that_are_not_there_yet_are_built_at_their_numbers(box):
    binary_receipt_mod.remove_receipt(box.svc._paths, "meshtastic")             # an app that is built
    box.svc.invalidate_snapshot()
    _pins(box, web=OWN, tool=OTHER)
    assert _names(_follow(box, "manual"), (OWN, OTHER), "your pin") and box.fetched == []
    assert _follow(box, "manual") == []                                         # their numbers are in effect already
    assert box.svc.build("meshtastic-web", apply=True).ok and box.installed(BOTH[0]) == OWN
    steps = [t for s in box.svc.stack("meshtastic").component("meshtastic").build_steps for t in s["argv"]]
    assert f"meshtastic=={OTHER}" in steps


@pytest.mark.parametrize("pin, lane, want", [("", "manual", "stable"), (OWN, "manual", "manual"), (OWN, "binary", "stable")])
def test_auto_install_leaves_a_web_client_from_latest_stable_without_a_pin(box, pin, lane, want):
    assert box.update(BOTH[0], "binary")
    path = box.svc._paths.under("build", "tools", "meshtastic-web", "web.provenance")
    path.write_text(path.read_text().replace("selector=binary", "selector=stable"))
    _pins(box, web=pin)
    _follow(box, lane, auto=True)
    assert web_client.selector(web_client.read_provenance(box.svc._paths)) == want
    assert box.installed(BOTH[0]) == (OWN if want == "manual" else box.known(BOTH[0]))


def test_auto_install_takes_no_part_from_the_users_number_on_its_own(box):
    assert box.update(BOTH[0], "binary") and box.update(BOTH[1], "pinned")
    _pins(box, tool=OWN)
    _follow(box, "manual", auto=True)
    before = _state(box)
    assert before == [(box.known(BOTH[0]), "manual", True), (OWN, "manual", True)]
    _follow(box, "pinned", auto=True)
    assert _state(box) == [(box.known(BOTH[0]), "binary", True), before[1]]     # at Known working only its lane changes


def test_the_same_number_from_latest_stable_is_another_build(box):
    assert box.update(BOTH[0], "binary")
    path = box.svc._paths.under("build", "tools", "meshtastic-web", "web.provenance")
    path.write_text(path.read_text().replace("selector=binary", "selector=stable"))
    assert "nothing" not in _follow(box, "manual")[0] and len(box.fetched) == 1


def test_a_part_that_fails_is_named_and_the_next_one_still_goes(box):
    assert box.update(BOTH[0], "binary") and box.update(BOTH[1], "pinned")
    _pins(box, web=GONE, tool=OWN)
    res = version_pin.follow_app(box.svc, version_pin.app_moves(box.svc, "meshtastic", "manual"), ActionResult(True, "Meshtastic"))
    assert not res.ok and any("[failed] meshtastic-web" in d and f"no version {GONE}" in d for d in res.details), res.details
    assert res.next_commands == ["lhpc update meshtastic-web --source manual --yes"]
    assert _state(box) == [(box.known(BOTH[0]), "binary", True), (OWN, "manual", True)]


def test_a_part_that_another_run_holds_is_named_with_its_retry(box):
    assert box.update(BOTH[0], "binary")
    held, go = threading.Event(), threading.Event()

    def hold():
        with web_client.lock(box.svc._paths):
            held.set()
            go.wait(60)
    other = threading.Thread(target=hold)
    other.start()
    try:
        assert held.wait(30)
        res = version_pin.follow_app(box.svc, [(BOTH[0], "manual", box.known(BOTH[0]))], ActionResult(True, "Meshtastic"))
    finally:
        go.set()
        other.join()
    assert not res.ok and res.next_commands == ["lhpc update meshtastic-web --source manual --yes"]
    assert _state(box)[0] == (box.known(BOTH[0]), "binary", True)


@pytest.mark.parametrize("command", ["update", "install"])
@pytest.mark.parametrize("part", PARTS)
def test_a_number_changed_before_the_yes_leaves_a_part_as_it_is(box, monkeypatch, capsys, part, command):
    assert box.update(part, "binary")
    box.pin(part, OWN)
    before = (box.installed(part), box.lane(part))
    monkeypatch.setattr(cli_main, "_confirm", lambda prompt: box.pin(part, OTHER) or True)
    box.fetched.clear()
    assert cli_main.main([command, part, "--source", "manual"]) != 0
    out = capsys.readouterr().out
    assert "changed after the plan you confirmed" in out and f"{part}: {OTHER} (your pin)" in out, out
    assert box.fetched == [] and (box.installed(part), box.lane(part)) == before
    monkeypatch.setattr(cli_main, "_confirm", lambda prompt: True)
    assert cli_main.main([command, part, "--source", "manual"]) == 0 and box.installed(part) == OTHER


@pytest.mark.parametrize("part", PARTS)
def test_a_number_changed_behind_the_consoles_plan_leaves_a_part_as_it_is(box, web, csrf, part):
    assert box.update(part, "binary")
    box.pin(part, OWN)
    before = box.installed(part)
    client = web(service_factory=lambda: box.svc)
    page = parse(client.post("/action", data={"_csrf": csrf(client), "op": "update", "target": part, "source": "manual"}).get_data(as_text=True))
    [form] = [f for f in map(page.within, page.find("form")) if f.find("input", name="confirmed")]
    sent = {i["name"]: i["value"] for i in form.find("input", type="hidden")} | {"source": "manual"}
    box.pin(part, OTHER)
    box.fetched.clear()
    answer = client.post("/action", data=sent, follow_redirects=True).get_data(as_text=True)
    assert "changed after the plan you confirmed" in answer
    assert box.fetched == [] and box.installed(part) == before and version_pin.in_effect(box.svc._paths) == {}


# --- the same through the commands of Meshtastic on its binary ---

@pytest.fixture
def app(box, monkeypatch):
    """`box` with Meshtastic on a binary that is current. `app.fails`: the apply of its install fails, `app.calls` counts the applies;
    `move(command, *lane)` runs the command and is the state of the two parts after it."""
    from lhpc.core import binary_extras

    class App:
        fails, calls = False, 0

        def move(self, command, *lane, options=()):
            assert box.update("meshtastic", *lane, command=command, options=options) != self.fails, box.said
            return _state(box)
    b = App()

    def binary(self, stack_id, apply=False, **kw):
        b.calls += apply
        fails = b.fails and apply
        return ActionResult(not fails, "binary refused" if fails else "Meshtastic is current", data={"changes": 0})
    monkeypatch.setattr(ControllerService, "_binary_install", binary)
    monkeypatch.setattr(binary_extras, "components", lambda svc, stack_id: ())      # the bridge: test_lanes.py
    assert box.update(BOTH[0], "binary") and box.update(BOTH[1], "pinned")
    return b


@pytest.mark.parametrize("command", ["install", "update"])
def test_the_app_on_its_binary_takes_its_parts_to_manual_and_back(box, app, command):
    known = [(box.known(p), "binary", True) for p in BOTH]
    assert app.move(command, "manual") == known and box.fetched == []           # no pin: the ready-made binary, as it is
    _pins(box, web=OWN, tool=OTHER)
    own = [(OWN, "manual", True), (OTHER, "manual", True)]
    assert app.move(command, "manual") == own
    assert all(f"{p}: from {box.known(p)} to {n} (your pin)" in box.said for p, n in zip(BOTH, (OWN, OTHER), strict=True))
    assert app.move("update") == own and box.fetched == []                      # as installed: at their pins already
    _pins(box, web=OTHER, tool=OTHER)
    assert app.move("update") == [(OTHER, "manual", True), own[1]] and len(box.fetched) == 1
    assert app.move(command, "binary") == known


def test_a_pin_of_one_part_takes_both_to_manual(box, app):
    _pins(box, tool=OWN)
    assert app.move("update", "manual") == [(box.known(BOTH[0]), "manual", True), (OWN, "manual", True)]


def test_a_web_client_that_is_missing_beside_the_binary_is_downloaded_once_at_its_number(box, app):
    shutil.rmtree(box.svc._paths.under("build", "tools", "meshtastic-web"))
    _pins(box, web=OWN)
    assert app.move("update", "manual")[0] == (OWN, "manual", True)
    assert box.fetched == [(OWN, SHA)]


def test_a_binary_that_is_refused_brings_no_part(box, app):
    _pins(box, web=OWN, tool=OWN)
    before, app.fails = _state(box), True
    assert app.move("update", "manual") == before and box.fetched == []
    assert version_pin.in_effect(box.svc._paths) == {}


@pytest.mark.parametrize("command", ["install", "update"])
def test_a_number_changed_before_the_yes_leaves_the_app_and_its_parts(box, app, command, monkeypatch, capsys):
    _pins(box, web=OWN)
    before = _state(box)
    monkeypatch.setattr(cli_main, "_confirm", lambda prompt: _pins(box, web=OTHER) or True)
    box.fetched.clear()
    assert cli_main.main([command, "meshtastic", "--source", "manual"]) != 0
    out = capsys.readouterr().out
    assert f"{BOTH[0]}: from {box.known(BOTH[0])} to {OTHER} (your pin)" in out, out
    assert _state(box) == before and box.fetched == [] and app.calls == 0


@pytest.mark.parametrize("command", ["install", "update"])
def test_a_part_put_on_manual_before_the_yes_is_not_taken_back_unseen(box, app, command, monkeypatch, capsys):
    _pins(box, web=OWN, tool=OWN)
    assert box.update(BOTH[0], "manual")
    monkeypatch.setattr(cli_main, "_confirm", lambda prompt: box.update(BOTH[1], "manual"))
    assert cli_main.main([command, "meshtastic", "--source", "binary"]) != 0
    assert f"{BOTH[1]}: from {OWN} to {box.known(BOTH[1])} (Known working)" in capsys.readouterr().out
    assert _state(box) == [(OWN, "manual", True)] * 2 and app.calls == 0
    monkeypatch.setattr(cli_main, "_confirm", lambda prompt: True)
    assert cli_main.main([command, "meshtastic", "--source", "binary"]) == 0
    assert _state(box) == [(box.known(p), "binary", True) for p in BOTH]


def test_the_console_shows_a_part_that_was_put_on_manual_behind_its_plan(box, app, web, csrf, monkeypatch):
    jobs_started = []
    monkeypatch.setattr(ControllerService, "spawn_web_job", lambda self, *a, **k: jobs_started.append(k["source"]) or ("x.log", "admitted", ""))
    _pins(box, web=OWN, tool=OWN)
    assert box.update(BOTH[0], "manual")
    client = web(service_factory=lambda: box.svc)

    def answer(sent):
        page = parse(client.post("/action", data=sent).get_data(as_text=True))
        [form] = [f for f in map(page.within, page.find("form")) if f.find("input", name="confirmed")] or [None]
        return form and {i["name"]: i["value"] for i in form.find("input", type="hidden")} | {"source": "binary"}
    sent = answer({"_csrf": csrf(client), "op": "install", "target": "meshtastic", "source": "binary"})
    assert box.update(BOTH[1], "manual")
    again = answer(sent)
    assert again and again["pins"] != sent["pins"] and jobs_started == []
    assert answer(again) is None and jobs_started == ["binary"]


def test_the_consoles_install_job_does_not_take_back_a_part_put_on_manual_before_it_ran(box, app, web, csrf, monkeypatch):
    jobs_started = []
    monkeypatch.setattr(Lifecycle, "spawn_job", lambda self, name, argv, cwd, env=None: (jobs_started.append(argv), (None, None))[1])
    _pins(box, web=OWN)
    client = web(service_factory=lambda: box.svc)
    client.post("/action", data={"_csrf": csrf(client), "op": "install", "target": "meshtastic", "source": "binary", "confirmed": "yes"})
    [argv] = jobs_started                                                       # up to its `--web-result`, `_web_job` has these
    options = argv[argv.index("--source"):argv.index("--web-result")]
    assert box.update(BOTH[0], "manual")
    assert not box.update("meshtastic", command="install", options=(*options, *_web_job(box, "meshtastic")))
    assert _state(box)[0] == (OWN, "manual", True) and app.calls == 0
    assert box.update("meshtastic", "binary") and _state(box)[0] == (box.known(BOTH[0]), "binary", True)


def test_a_part_that_fails_beside_the_binary_is_named_and_the_app_stays(box, app):
    _pins(box, web=GONE, tool=OWN)
    known = box.known(BOTH[0])
    assert not box.update("meshtastic", "manual")
    assert f"no version {GONE}" in box.said and "lhpc update meshtastic-web --source manual --yes" in _lines(box)
    assert _state(box) == [(known, "binary", True), (OWN, "manual", True)]
    res = box.svc.binary_install("meshtastic", apply=True, lane="manual")
    assert not res.ok and res.data["binary_extras_failed"]                      # Auto-install offers no build from source for it


def test_a_new_meshtasticd_is_paired_with_the_web_client_also_when_only_the_tool_goes(box, app, binary_receipt):
    _pins(box, tool=OWN)
    assert app.move("update", "manual")[1] == (OWN, "manual", True)
    _pins(box, tool=OTHER)
    binary_receipt(box.svc, "meshtastic", commits=dict.fromkeys(box.svc.binary_spec("meshtastic").covers, "b" * 40))
    assert app.move("update") == [(box.known(BOTH[0]), "manual", True), (OTHER, "manual", True)]
    assert web_client.read_provenance(box.svc._paths)["meshtasticd"] == "b" * 40


def _auto_install(box, app, lane, emit):
    return box.svc.auto_install(apply=True, tests=False, emit=emit, selection={
        st.id: {"install": st.id == app, "version": lane if st.id == app else "pinned", "tests": False, "tx": False}
        for st in box.svc.stacks()})


@pytest.mark.parametrize("before", ["binary", "manual"])
@pytest.mark.parametrize("lane", ["manual", "binary"])
def test_auto_install_brings_the_parts_of_the_binary_under_its_own_locks(box, app, lane, before):
    """To the user's numbers; with Binary chosen a part at the user's number stays there."""
    _pins(box, web=OWN, tool=OTHER)
    known, own, lines = _state(box), [(OWN, "manual", True), (OTHER, "manual", True)], []
    if before == "manual":
        app.move("update", "manual")
    app.calls = 0
    _auto_install(box, "meshtastic", lane, lines.append)
    assert any(ln.startswith("  [ok] meshtastic:") for ln in lines), lines      # it goes on to a start, which needs a radio
    assert app.calls == 1 and _state(box) == (own if "manual" in (lane, before) else known)


def test_auto_install_on_manual_leaves_a_number_whose_pin_was_cleared(box, app):
    _pins(box, web=OWN, tool=OWN)
    app.move("update", "manual")
    _pins(box)
    _auto_install(box, "meshtastic", "manual", lambda line: None)
    assert [s[0] for s in _state(box)] == [box.known(p) for p in BOTH]


def test_auto_install_on_manual_without_a_pin_leaves_the_parts_of_the_binary(box, app):
    before, lines = _state(box), []
    box.fetched.clear()
    _auto_install(box, "meshtastic", "manual", lines.append)
    assert any(ln.startswith("  [ok] meshtastic:") for ln in lines) and app.calls == 1, lines
    assert _state(box) == before and box.fetched == []


# --- and of a Meshtastic that is built from its sources ---

@pytest.fixture
def built(app, box, monkeypatch):
    """`app`, but Meshtastic is built. Its sources stay where they are: `sources` has what their install or update answered."""
    binary_receipt_mod.remove_receipt(box.svc._paths, "meshtastic")
    monkeypatch.setattr(ControllerService, "is_installed", lambda self, sid: sid == "meshtastic")
    monkeypatch.setattr(ControllerService, "is_built", lambda self, comp: True)
    monkeypatch.setattr(ControllerService, "install_dep_gate", lambda self, sid, **kw: {"warn": [], "block": []})

    def adopt(self, inst, comp, selector="pinned", resolved=None, **kw):
        app.calls += 1
        return PlanAction("adopt", comp.source.path, "", status="failed" if app.fails else "skipped")
    monkeypatch.setattr(ControllerService, "_adopt_dev_fallback", adopt)
    box.svc.invalidate_snapshot()
    return app


@pytest.mark.parametrize("command", ["install", "update"])
def test_a_built_app_takes_its_parts_to_manual_and_back(box, built, command):
    known = [box.known(p) for p in BOTH]
    _pins(box, web=OWN, tool=OTHER)
    own = [(OWN, "manual"), (OTHER, "manual")]
    assert [s[:2] for s in built.move(command, "manual")] == own
    assert all(f"{p}: from {k} to {n} (your pin)" in box.said for p, k, n in zip(BOTH, known, (OWN, OTHER), strict=True))
    built.move("update")
    assert box.fetched == []                                                    # as installed: at their pins already
    assert [s[0] for s in built.move(command, "pinned")] == known and version_pin.in_effect(box.svc._paths) == {}


@pytest.mark.parametrize("command", ["install", "update"])
def test_a_number_changed_before_the_yes_leaves_a_built_app_as_it_is(box, built, command, monkeypatch, capsys):
    _pins(box, web=OWN)
    before = _state(box)
    monkeypatch.setattr(cli_main, "_confirm", lambda prompt: _pins(box, web=OTHER) or True)
    box.fetched.clear()
    assert cli_main.main([command, "meshtastic", "--source", "manual"]) != 0
    out = capsys.readouterr().out
    assert "changed after the plan you confirmed" in out and f"to {OTHER} (your pin)" in out, out
    assert _state(box) == before and box.fetched == [] and built.calls == 0


@pytest.mark.parametrize("command", ["install", "update"])
def test_a_part_put_on_manual_before_the_yes_is_not_taken_back_unseen_by_a_built_app(box, built, command, monkeypatch):
    _pins(box, web=OWN, tool=OWN)
    assert box.update(BOTH[0], "manual")
    monkeypatch.setattr(cli_main, "_confirm", lambda prompt: box.svc.update(BOTH[1], source="manual", apply=True).ok)
    assert cli_main.main([command, "meshtastic", "--source", "pinned"]) != 0
    assert [s[:2] for s in _state(box)] == [(OWN, "manual")] * 2 and built.calls == 0


def test_the_way_back_from_manual_does_not_ask_for_the_pin_again(box, built, monkeypatch):
    _pins(box, web=OWN)
    assert built.move("update", "manual")[0][:2] == (OWN, "manual")
    monkeypatch.setattr(cli_main, "_confirm", lambda prompt: _pins(box, web=OTHER) or True)
    assert cli_main.main(["update", "meshtastic", "--source", "pinned"]) == 0
    assert _state(box)[0] == (box.known(BOTH[0]), "binary", True)


def test_a_built_app_whose_sources_fail_brings_no_part(box, built):
    _pins(box, web=OWN, tool=OWN)
    built.fails = True
    before = _state(box)
    assert built.move("update", "manual") == before and box.fetched == []


@pytest.mark.parametrize("there, lane, want", [(True, "manual", OWN), (False, "manual", ""), (True, "pinned", "")])
def test_an_update_of_everything_takes_the_parts_of_an_installed_app(box, built, monkeypatch, there, lane, want):
    monkeypatch.setattr(ControllerService, "is_installed", lambda self, sid: there and sid == "meshtastic")
    _pins(box, web=OWN)
    assert cli_main.main(["update", "--source", lane, "--yes"]) == 0
    assert _state(box)[0][0] == (want or box.known(BOTH[0]))


def test_an_update_of_everything_leaves_the_parts_beside_a_binary(box, app):
    _pins(box, web=OWN, tool=OWN)
    before = _state(box)
    assert box.update_all("manual") and "Update plan for 'all'" in box.said
    assert _state(box) == before


def test_an_app_that_is_not_there_gets_its_numbers_for_its_first_build(box, built):
    shutil.rmtree(box.svc._paths.under("build", "tools"))
    _pins(box, web=OWN, tool=OTHER)
    built.move("install", "manual")
    assert box.fetched == [] and {k: v["version"] for k, v in version_pin.in_effect(box.svc._paths).items()} == dict(zip(BOTH, (OWN, OTHER), strict=True))


def test_a_pin_saved_while_the_app_is_installed_waits_for_the_next_run(box, app, monkeypatch):
    _pins(box, web=OWN)
    real = ControllerService._binary_install

    def binary(self, stack_id, apply=False, **kw):
        if apply:
            _pins(box, web=OTHER)
        return real(self, stack_id, apply, **kw)
    monkeypatch.setattr(ControllerService, "_binary_install", binary)
    assert not box.update("meshtastic", "manual")
    assert "lhpc update meshtastic-web --source manual --yes" in _lines(box)
    assert _state(box)[0] == (box.known(BOTH[0]), "binary", True)


@pytest.mark.parametrize("part, there", [(BOTH[0], True), (BOTH[1], True), (BOTH[1], False)])
def test_a_pin_saved_when_the_part_has_its_turn_is_not_installed(box, app, monkeypatch, part, there):
    """After the comparison with the plan: while the installed version is read. `there`: else its build would bring it."""
    if not there:
        shutil.rmtree(box.svc._paths.under("build", "tools", "meshtastic-cli"))
    _pins(box, web=OWN, tool=OWN)
    moves, installed, reads = version_pin.app_moves(box.svc, "meshtastic", "manual"), version_pin.installed, []

    def late(svc, cid):
        if cid == part and not reads.append(cid) and len(reads) == 1:
            _pins(box, web=OTHER, tool=OTHER)
        return installed(svc, cid)
    monkeypatch.setattr(version_pin, "installed", late)
    before = version_pin.in_effect(box.svc._paths).get(part), installed(box.svc, part)
    res = version_pin.follow_app(box.svc, [m for m in moves if m[0] == part], ActionResult(True, "Meshtastic"))
    assert not res.ok and res.data["parts_failed"] == [part] and res.next_commands == [f"lhpc update {part} --source manual"]
    assert (version_pin.in_effect(box.svc._paths).get(part), installed(box.svc, part)) == before


# --- Auto-install's row of an app that it builds ---

def _row(box, app, lane):
    said = []
    why = manual_pin.auto_row(box.svc, app, lane, said.append)
    return why, said


def test_the_row_of_a_built_app_brings_its_parts_first(box, built):
    _pins(box, web=OWN, tool=GONE)
    why, said = _row(box, "meshtastic", "manual")
    assert "meshtastic-cli" in why and f"no version {GONE}" in why and any("[done] meshtastic-web" in ln for ln in said)
    assert _state(box)[0][:2] == (OWN, "manual")


def test_the_row_of_graywolf_builds_the_users_number(box):
    assert box.update("graywolf", "binary")
    _pins(box)
    assert _row(box, "graywolf", "manual")[0] == "" and box.lane("graywolf") == "manual"       # no pin: its lane, no download
    box.pin("graywolf", OWN)
    box.fetched.clear()
    assert _row(box, "graywolf", "manual")[0] == "" and box.fetched == []
    assert box.svc.build("graywolf", apply=True).ok and box.installed("graywolf") == OWN
    assert _row(box, "graywolf", "manual") == _row(box, "graywolf", "binary") == ("", [])      # never back on its own
    assert manual_pin.start_lane(box.svc, "graywolf") == "manual"
    _pins(box)                                                                  # the pin cleared: Known working's again
    assert _row(box, "graywolf", "manual")[0] == ""
    assert version_pin.in_effect(box.svc._paths)["graywolf"]["version"] == ""


@pytest.mark.parametrize("installed, moved", [(OTHER, False), ("0.0.1", True), ("", True)],
                         ids=["Latest stable", "behind LHPC's pin", "not there"])
def test_the_row_of_graywolf_without_a_pin_leaves_only_a_newer_release(box, installed, moved):
    assert box.update("graywolf", "binary")
    stamp = next((box.svc._paths.runtime_root / "build").rglob(".lhpc-graywolf-version"))
    stamp.write_text(f"{installed} arm64\n") if installed else shutil.rmtree(stamp.parent)
    _pins(box)
    assert _row(box, "graywolf", "manual")[0] == "" and ("graywolf" in version_pin.in_effect(box.svc._paths)) == moved
    box.pin("graywolf", OWN)
    assert any(OWN in ln for ln in _row(box, "graywolf", "manual")[1])


@pytest.mark.parametrize("auto", [None, object()], ids=["install", "Auto-install"])
def test_the_switch_to_a_build_in_auto_install_leaves_a_web_client_from_latest_stable(box, app, monkeypatch, auto):
    path = box.svc._paths.under("build", "tools", "meshtastic-web", "web.provenance")
    path.write_text(path.read_text().replace("selector=binary", "selector=stable"))
    binary_receipt_mod.remove_receipt(box.svc._paths, "meshtastic")
    monkeypatch.setattr(ControllerService, "default_channel", lambda self, sid: "pinned")
    monkeypatch.setattr(ControllerService, "_install_sources", lambda self, *a: ActionResult(True, "installed"))
    assert box.svc.install("meshtastic", apply=True, source="manual", auto_install_ctx=auto).ok
    assert box.lane(BOTH[0]) == ("stable" if auto else "manual")


def test_an_install_of_everything_plans_the_parts_of_an_app_that_is_not_there(box, built, monkeypatch):
    monkeypatch.setattr(ControllerService, "is_installed", lambda self, sid: False)
    _pins(box, web=OWN)
    assert any(f"{BOTH[0]}: from" in ln and OWN in ln for ln in box.svc.install(source="manual").details)


@pytest.mark.parametrize("number", [OWN, GONE])
def test_auto_install_builds_graywolf_at_the_users_number(box, monkeypatch, number):
    monkeypatch.setattr(ControllerService, "_auto_install_scope_edges", lambda self: ([], {}))     # without the daemon it needs
    assert box.update("graywolf", "binary")
    (box.svc._paths.runtime_root / "config" / "local.toml").write_text(f'[pins]\ngraywolf = "{number}"\n')
    lines = []
    res = _auto_install(box, "graywolf", "manual", lines.append)
    assert box.installed("graywolf") == (OWN if number == OWN else box.known("graywolf")), (res.summary, res.details, lines)
    if number == GONE:
        [row] = [r for r in box.svc.auto_install_status()["stacks"] if r["id"] == "graywolf"]
        assert row["status"] == "fail" and f"no version {GONE}" in row["detail"]


# --- a part that fails, and the app itself ---

@pytest.mark.parametrize("command", ["install", "update"])
def test_from_its_sources_to_the_binary_takes_no_part_back_unseen(box, built, command, monkeypatch, capsys):
    applied = []
    monkeypatch.setattr(ControllerService, "_binary_install", lambda self, stack_id, apply=False, **kw: (
        applied.append(apply), ActionResult(True, "binary", data={"changes": 1}))[1])
    _pins(box, web=OWN)
    monkeypatch.setattr(cli_main, "_confirm", lambda prompt: box.update(BOTH[0], "manual"))
    assert cli_main.main([command, "meshtastic", "--source", "binary"]) != 0
    assert f"{BOTH[0]}: from {OWN} to {box.known(BOTH[0])} (Known working)" in capsys.readouterr().out
    assert _state(box)[0][:2] == (OWN, "manual") and applied == [False]
    monkeypatch.setattr(cli_main, "_confirm", lambda prompt: True)
    assert cli_main.main([command, "meshtastic", "--source", "binary"]) == 0
    assert _state(box)[0][:2] == (box.known(BOTH[0]), "binary") and applied == [False, False, True]


@pytest.fixture
def web_fails(box, built, monkeypatch):
    """The sources of Meshtastic are updated and need a build; the web client's own version does not exist. `web_fails`: the
    apps that were built."""
    _pins(box, web=GONE)
    monkeypatch.setattr(ControllerService, "_update_sources", lambda self, *a, **k: ActionResult(
        True, "Update applied for 'meshtastic'.", data={"changes": 1, "needs_build": ["meshtastic"]}))
    monkeypatch.setattr(ControllerService, "_install_sources", lambda self, *a, **k: ActionResult(
        True, "Install: applied.", next_commands=["lhpc build meshtastic"], data={"changes": 1}))
    ran = []
    monkeypatch.setattr(ControllerService, "unbuilt_components", lambda self, sid, *a, **k: [] if ran else [sid])
    monkeypatch.setattr(ControllerService, "build", lambda self, sid, **k: ran.append(sid) or ActionResult(True, "built"))
    monkeypatch.setattr(ControllerService, "spawn_web_job",
                        lambda self, op, target="", **k: ran.append(target) or ("job.log", "started", ""))
    return ran


def test_the_console_builds_the_app_also_when_a_part_beside_it_failed(box, web_fails, web, csrf):
    client = web(service_factory=lambda: box.svc)
    client.post("/action", data={"_csrf": csrf(client), "op": "update", "target": "meshtastic", "source": "manual", "confirmed": "yes"})
    assert web_fails == ["meshtastic"]
    with client.session_transaction() as session:
        [(kind, text)] = session["_flashes"]
    assert kind == "warn" and "but meshtastic-web failed" in text and f"no version {GONE}" in text


def test_the_switch_from_the_binary_builds_the_app_also_when_a_part_beside_it_failed(box, web_fails, monkeypatch):
    from lhpc.core import binary_extras
    monkeypatch.setattr(binary_extras, "switches", lambda svc, target: True)
    monkeypatch.setattr(manual_pin, "channel", lambda svc, target, lane: lane)
    monkeypatch.setattr(ControllerService, "install_dep_gate", lambda self, sid, **kw: {"warn": [], "block": []})
    assert not box.update("meshtastic", "manual")
    assert web_fails == ["meshtastic"] and "but meshtastic-web failed" in box.said and f"no version {GONE}" in box.said
    assert "lhpc update meshtastic-web --source manual --yes" in _lines(box)


def test_each_part_that_failed_names_its_own_next_step(box):
    _pins(box, web=GONE, tool=GONE)
    moves = [(part, "manual", GONE) for part in BOTH]
    res = version_pin.follow_app(box.svc, moves, ActionResult(True, "Installed.", next_commands=["lhpc build meshtastic"]))
    assert not res.ok and "meshtastic-web and meshtastic-cli failed" in res.summary
    assert res.next_commands == [*(f"lhpc update {part} --source manual --yes" for part in BOTH), "lhpc build meshtastic"]
    first = ActionResult(False, "Update failed.", next_commands=["lhpc logs meshtastic"])
    res = version_pin.follow_app(box.svc, moves[:1], first)
    assert res.summary == first.summary and "lhpc logs meshtastic" in res.next_commands
    again = version_pin.follow_app(box.svc, moves[:1], ActionResult(True, "Installed.", next_commands=[f"lhpc update {BOTH[0]} --source manual --yes"]))
    assert again.next_commands == [f"lhpc update {BOTH[0]} --source manual --yes"]
