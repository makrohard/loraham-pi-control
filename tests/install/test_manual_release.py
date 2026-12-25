"""Graywolf, the Meshtastic web client and the Meshtastic command line tool on the lane Manual, through `lhpc update <part> --source <lane> --yes`.

The fetch scripts and pip are replaced by what they leave on the box, the answers of GitHub and PyPI by recorded ones; the
build around them is the real one."""
import dataclasses
import json
import os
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
            self.asking = self.in_the_middle = lambda: None             # called while a number is looked up, while pip runs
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
        body = ('{"info": {"version": "%s"}, "urls": [{}]}' % argv[-1].split("/")[-2] if "pypi.org" in argv[-1] else json.dumps({"assets": [{"name": "build.tar", "digest": f"sha256:{SHA}"}]}) if "/meshtastic/web/" in argv[-1]
                else f"{SHA}  graywolf_{number}_arm64.deb\n")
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
        (venv / "lib/python3.13/site-packages" / f"meshtastic-{argv[-2].partition('==')[2]}.dist-info").mkdir(parents=True)
        (venv / "bin/meshtastic").write_text("#!/bin/sh\necho ok\n")
        (venv / "bin/meshtastic").chmod(0o755)
        return CommandResult(0, "", "")

    def fetch(argv, env):
        if VENV in " ".join(argv):
            return pip(argv)
        b.fetched.append((*argv[3:], (env or {}).get("GRAYWOLF_BASE_URL")) if "graywolf" in argv[1] else tuple(argv[3:]))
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
    assert [f[:1] if part == "meshtastic-cli" else f for f in box.fetched] == [{"graywolf": (OWN, "--from-upstream", ""), "meshtastic-web": (OWN, SHA),
                            "meshtastic-cli": (f"meshtastic=={OWN}",)}[part]]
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
        assert f"has no version {GONE}" in box.said and box.fetched == [] and box.built(part)
    if part != "meshtastic-web":
        assert box.built(part)                    # the web client's one marker goes with the first step of any build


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
              for f in doc.within(row).find("form") if any(b.text == "Update" for b in doc.within(f).find("button"))]
    return " ".join(doc.within(row).text.split()), fields


def test_graywolfs_row_offers_the_update_to_the_pin_and_no_newer_release_on_manual(box, web, csrf):
    known = box.known("graywolf")
    box.pin("graywolf", OWN)
    assert box.update("graywolf", "manual")
    _newest(box, "9.9.0")
    words, updates = _package_line(web, box)
    assert f"deb {OWN}" in words and "update →" not in words and "upstream 9.9.0" not in words and updates == []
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


@pytest.mark.parametrize("op, stack, part", [("clean", "graywolf", "graywolf"), ("uninstall", "meshtastic", "meshtastic-cli")])
def test_a_record_that_cannot_be_written_is_named_and_the_rest_is_removed(box, monkeypatch, op, stack, part):
    box.pin(part, OWN)
    assert box.update(part, "manual")
    if op == "uninstall":
        _owns_the_tool(box)
    write = runtime_fs.atomic_write

    def full(paths, path, *a, **k):
        if path.name == "version-pins.json":
            raise OSError(28, "No space left on device")
        return write(paths, path, *a, **k)
    monkeypatch.setattr(runtime_fs, "atomic_write", full)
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
    box.fails = fails
    assert box.update("meshtastic-cli") is not fails, box.said
    assert box.installed("meshtastic-cli") == (known if fails else OWN) and box.built("meshtastic-cli")
    assert not (tmp_path / "state/binary/install.journal.json").exists()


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


def _pins(box, web="", tool=""):
    (box.svc._paths.runtime_root / "config" / "local.toml").write_text(
        f'[pins]\nmeshtastic-web = "{web}"\nmeshtastic-cli = "{tool}"\n')


def _state(box):
    return [(box.installed(p), box.lane(p), box.built(p)) for p in BOTH]


def test_meshtastic_on_manual_brings_its_parts_to_their_numbers(box):
    known = [box.known(p) for p in BOTH]
    assert box.update(BOTH[0], "binary") and box.update(BOTH[1], "pinned")
    assert _follow(box, "manual") == [f"  {p}: at {k} (no pin set: Known working), nothing is downloaded" for p, k in zip(BOTH, known, strict=True)]
    assert box.fetched == [] and _state(box) == [(k, "manual", True) for k in known]
    _pins(box, web=OWN, tool=OTHER)                                             # followed from now on, also without a lane
    assert _follow(box, "") == [f"  {p}: from {k} to {n} (your pin)" for p, k, n in zip(BOTH, known, (OWN, OTHER), strict=True)]
    assert _state(box) == [(OWN, "manual", True), (OTHER, "manual", True)]
    assert _follow(box, "") == _follow(box, "manual") == [] and box.fetched == []
    assert _follow(box, "binary") == [f"  {p}: from {n} to {k} (Known working)" for p, k, n in zip(BOTH, known, (OWN, OTHER), strict=True)]
    assert _state(box) == [(k, "binary", True) for k in known]
    assert _follow(box, "") == _follow(box, "pinned") == []                     # not on Manual: as before this lane


@pytest.mark.parametrize("app", ["daemon", "graywolf", "reticulum"])
def test_another_app_brings_no_part(box, app):
    assert version_pin.app_moves(box.svc, app, "manual") == []


def test_parts_that_are_not_there_yet_are_built_at_their_numbers(box):
    _pins(box, web=OWN, tool=OTHER)
    assert _follow(box, "manual") == [f"  {p}: installs {n} (your pin)" for p, n in zip(BOTH, (OWN, OTHER), strict=True)] and box.fetched == []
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


def test_an_app_that_failed_brings_no_part(box):
    _pins(box, web=OWN)
    moves = version_pin.app_moves(box.svc, "meshtastic", "manual")
    res = version_pin.follow_app(box.svc, moves, ActionResult(False, "Meshtastic"))
    assert moves and not res.ok and version_pin.in_effect(box.svc._paths) == {}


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
        res = version_pin.follow_app(box.svc, [(BOTH[0], "manual")], ActionResult(True, "Meshtastic"))
    finally:
        go.set()
        other.join()
    assert not res.ok and res.next_commands == ["lhpc update meshtastic-web --source manual --yes"]
    assert _state(box)[0] == (box.known(BOTH[0]), "binary", True)


@pytest.mark.parametrize("part", PARTS)
def test_the_number_of_a_download_is_part_of_what_is_confirmed(box, part):
    def confirmed():
        return manual_pin.confirmation(box.svc.config(), box.svc.stacks(), [version_pin.manifest_part(box.svc, part)])
    box.pin(part, OWN)
    before = confirmed()
    assert before == confirmed()
    box.pin(part, OTHER)
    assert confirmed() != before
