"""Graywolf and the Meshtastic web client on the lane Manual, through `lhpc update <part> --source <lane> --yes`.

The fetch scripts are replaced by what they leave on the box, the answers of GitHub by recorded ones; the build around them
is the real one."""
import json
import shutil

import pytest

from lhpc.adapters.cli import main as cli_main
from lhpc.core import stackupdates, version_pin, web_client
from lhpc.core.paths import Paths
from lhpc.core.probes import backends
from lhpc.core.probes.backends import CommandResult, RealSystem
from lhpc.core.services import ControllerService

SHA = "c" * 64
OWN, OTHER, GONE = "9.1.1", "9.2.0", "9.9.9"        # versions no manifest names
PARTS = ["graywolf", "meshtastic-web"]


@pytest.fixture
def box(tmp_path, monkeypatch, capsys):
    (tmp_path / "config").mkdir()
    monkeypatch.setattr(ControllerService, "binary_target", lambda self: "aarch64-trixie")

    class Box:
        def __init__(self):
            self.fetched, self.fails, self.asked = [], False, []
            self.svc = ControllerService(system=RealSystem(), paths=Paths(runtime_root=tmp_path))

        def pin(self, part, number):
            res = self.svc.save_config_bundle(self.svc.stack_of(part), pins={part: number})
            assert res.ok, res.details

        def update(self, part, *lane):
            self.fetched.clear()
            capsys.readouterr()
            rc = cli_main.main(["update", part, *(("--source", *lane) if lane else ()), "--yes"])
            self.said = capsys.readouterr().out
            return rc == 0

        def known(self, part):
            return version_pin.known_working(version_pin.manifest_part(self.svc, part), part)

        def installed(self, part):
            if part == "graywolf":
                return self.svc.fetched_version_state(part)["installed"]
            return web_client.read_provenance(self.svc._paths).get("web_version", "")

        def built(self, part):
            return self.svc.is_built(self.svc.stack(self.svc.stack_of(part)).component(part))

        def lane(self, part):
            if part == "graywolf":
                return self.svc.stack_lane(part)
            return web_client.selector(web_client.read_provenance(self.svc._paths))
    b = Box()
    monkeypatch.setattr(cli_main, "ControllerService", lambda *a, **k: b.svc)

    def run(self, argv, timeout, cwd=None, env=None):
        if argv[0] == "dpkg":
            return CommandResult(0, "arm64\n", "")
        if argv[0] == "bash":                                  # an update to the newest Graywolf release
            return fetch(argv, env)
        if argv[0] != "curl":
            return CommandResult(1, "", "")
        b.asked.append(argv[-1])
        number = next((n for n in (OWN, OTHER) if f"/v{n}" in argv[-1]), "")
        body = (json.dumps({"assets": [{"name": "build.tar", "digest": f"sha256:{SHA}"}]}) if "/meshtastic/web/" in argv[-1]
                else f"{SHA}  graywolf_{number}_arm64.deb\n")
        return CommandResult(0, f"{body}\n200" if number else "\n404", "")

    def fetch(argv, env):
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
    assert box.fetched == [(OWN, "--from-upstream", "") if part == "graywolf" else (OWN, SHA)]
    assert f"{OWN} (your pin)" in box.said
    box.pin(part, OTHER)
    assert box.update(part) and (box.installed(part), box.lane(part)) == (OTHER, "manual")        # a plain update: the pin
    box.pin(part, "")
    assert box.update(part) and (box.installed(part), box.lane(part), box.built(part)) == (known, "manual", True)
    assert f"{known} (no pin set: Known working)" in box.said
    box.pin(part, OWN)
    assert box.update(part, "manual") and box.update(part, "binary")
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
    if part == "graywolf":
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


def test_an_update_of_meshtastics_binary_brings_the_web_client_to_its_pin(box, binary_receipt):
    commits = dict.fromkeys(box.svc.binary_spec("meshtastic").covers, "a" * 40)
    binary_receipt(box.svc, "meshtastic", commits=commits)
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
