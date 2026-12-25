"""The Manual Pin of the four parts that LHPC downloads as a release: a version number, looked up before it is saved.

Through `save_config_bundle` on the packaged manifest; the answers of GitHub and PyPI are recorded ones."""
import json
import tomllib

import pytest

from lhpc.core import manual_pin, version_pin, web_client
from lhpc.core.paths import Paths
from lhpc.core.probes import backends
from lhpc.core.probes.backends import CommandResult, RealSystem
from lhpc.core.services import ControllerService

SHA = "709a5c89eafee7251325193d712fab8bd6b48001"
DEB = "https://github.com/chrissnell/graywolf/releases/download/v{}/checksums.txt"
WEB = "https://api.github.com/repos/meshtastic/web/releases/tags/v{}"
PYPI = "https://pypi.org/pypi/{}/{}/json"


def _web(*digests):
    return json.dumps({"assets": [{"name": "build.tar", "digest": d} for d in digests]})


ANSWERS = {
    DEB.format("0.14.12"): ("200", f"{'a' * 64}  graywolf_0.14.12_amd64.deb\r\n{'b' * 64} *graywolf_0.14.12_arm64.deb\n"),
    DEB.format("0.9.0"): ("200", f"{'a' * 64}  graywolf_0.9.0_armhf.deb\n"),
    WEB.format("2.8.2"): ("200", _web("sha256:" + "c" * 64)),
    WEB.format("2.6.4"): ("200", _web(None)),              # GitHub states a digest since mid-2025 only
    WEB.format("2.6.5"): ("200", _web()),                  # a release without the archive
    WEB.format("2.8.1"): ("403", '{"message": "rate limit"}'),
    WEB.format("2.8.0"): ("200", "<html>"),
    PYPI.format("meshtastic", "2.7.10"): ("200", '{"urls": [{"filename": "x.whl"}]}'),
    PYPI.format("sbapp", "2.3.1"): ("200", '{"urls": [{"filename": "x.whl"}]}'),
    PYPI.format("sbapp", "2.3.0"): ("200", '{"urls": []}'),
}
RIGHT = [("graywolf", "graywolf", "0.14.12"), ("meshtastic", "meshtastic-web", "2.8.2"),
         ("meshtastic", "meshtastic-cli", "2.7.10"), ("reticulum", "sideband", "2.3.1")]


@pytest.fixture
def box(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir()

    class Box:
        local = tmp_path / "config" / "local.toml"
        svc = ControllerService(system=RealSystem(), paths=Paths(runtime_root=tmp_path))
        online = True

        def __init__(self):
            self.asked = []

        def save(self, stack, **pins):
            return self.svc.save_config_bundle(stack, pins={k.replace("_", "-"): v for k, v in pins.items()})

        def pins(self):
            return tomllib.loads(self.local.read_text()).get("pins", {}) if self.local.exists() else {}
    b = Box()

    def run(self, argv, timeout, cwd=None, env=None):
        if argv[0] == "dpkg":
            return CommandResult(0, "arm64\n", "")
        if argv[0] != "curl":                                  # the save asks whether the app runs: it does not
            return CommandResult(1, "", "")
        b.asked.append(argv[-1])
        if not b.online:
            return CommandResult(6, "", "could not resolve host")
        code, body = ANSWERS.get(argv[-1], ("404", ""))
        return CommandResult(0, f"{body}\n{code}", "")
    monkeypatch.setattr(backends.RealCommandRunner, "run", run)
    return b


@pytest.mark.parametrize("stack, part, number", RIGHT)
def test_a_version_that_exists_is_saved_and_a_blank_clears_it(box, stack, part, number):
    saved = box.save(stack, **{part: f" v{number} "})
    assert saved.ok, saved.details
    assert box.pins() == {part: number} and len(box.asked) == 1
    comp = box.svc.stack(stack).component(part)
    assert manual_pin.saved(box.svc.config(), box.svc.stacks(), comp) == number
    assert box.save(stack, **{part: number}).ok and len(box.asked) == 1       # unchanged: nobody is asked
    assert box.save(stack, **{part: ""}).ok and box.pins() == {} and len(box.asked) == 1


@pytest.mark.parametrize("stack, part, number", RIGHT)
@pytest.mark.parametrize("value, why", [
    (SHA, "please enter a version number"), ("latest", "please enter a version number"),
    ("2.8/../x", "please enter a version number"), ("77.1.1", "has no version 77.1.1")])
def test_what_is_no_version_there_is_refused_and_nothing_is_saved(box, stack, part, number, value, why):
    refused = box.save(stack, **{part: value})
    assert not refused.ok and any(why in line for line in refused.details), refused.details
    assert not box.local.exists()


@pytest.mark.parametrize("stack, part, number", RIGHT)
def test_no_answer_saves_nothing(box, stack, part, number):
    box.online = False
    refused = box.save(stack, **{part: number})
    assert not refused.ok and any("try again later" in line for line in refused.details), refused.details
    assert not box.local.exists()


@pytest.mark.parametrize("stack, part, number, why", [
    ("meshtastic", "meshtastic-web", "2.6.4", "states no checksum"),
    ("meshtastic", "meshtastic-web", "2.6.5", "states no checksum"),
    ("meshtastic", "meshtastic-web", "2.8.1", "HTTP 403"),
    ("meshtastic", "meshtastic-web", "2.8.0", "no usable answer"),
    ("graywolf", "graywolf", "0.9.0", "no package for this box"),
    ("reticulum", "sideband", "2.3.0", "nothing to download")])
def test_a_release_that_cannot_be_installed_with_its_check_is_refused(box, stack, part, number, why):
    refused = box.save(stack, **{part: number})
    assert not refused.ok and any(why in line for line in refused.details), refused.details
    assert not box.local.exists()


def test_a_number_edited_by_hand_that_is_none_counts_as_no_pin(box):
    box.local.write_text('[pins]\nsideband = "main"\n')
    comp = box.svc.stack("reticulum").component("sideband")
    assert manual_pin.saved(box.svc.config(), box.svc.stacks(), comp) == ""


def test_a_number_belongs_to_the_page_of_its_app(box):
    refused = box.save("graywolf", sideband="2.3.1")
    assert not refused.ok and any("sideband" in line for line in refused.details) and box.asked == []


# ---- the number in effect ----------------------------------------------------------------------

CARRIER = {"meshtastic-cli": "meshtastic"}


def _parts(svc, stack, part):
    """What a build of the part runs, records and is measured by."""
    comp = svc.stack(stack).component(CARRIER.get(part, part))
    return ([t for st in comp.build_steps for t in st["argv"]], dict(comp.build_inputs), comp.build_marker,
            " ".join(st.get("announce", "") for st in comp.build_steps))


@pytest.mark.parametrize("stack, part, number", RIGHT)
def test_the_number_in_effect_is_what_is_downloaded_and_recorded(box, stack, part, number):
    before = {st.id: st for st in box.svc.stacks()}
    assert box.save(stack, **{part: number}).ok
    assert {st.id: st for st in box.svc.stacks()} == before          # only saved: nothing changes
    assert version_pin.take(box.svc._system.runner.run, box.svc._paths, part, number) == ""
    argv, inputs, marker, announce = _parts(box.svc, stack, part)
    known = version_pin.known_working(before[stack].component(CARRIER.get(part, part)), part)
    assert known and known != number and known not in announce and "LHPC pin" not in announce
    assert number in announce or part == "sideband"                  # its line names no number
    want, recorded = {
        "graywolf": ([number, "--from-upstream"], marker.endswith(f".lhpc-built-{number}")),
        "meshtastic-web": ([number, "c" * 64], True),                # web.provenance records it, from the script's arguments
        # The record beside meshtasticd stays the manifest's: a binary install's receipt holds its hash.
        "meshtastic-cli": ([f"meshtastic=={number}", "pycryptodomex==3.24.2"], inputs.get("meshtastic-cli") == known),
        "sideband": ([f"sbapp=={number}"], inputs.get("sbapp") == number)}[part]
    at = argv.index(want[0])
    assert argv[at:at + len(want)] == want and recorded
    assert not any(t == known or t.endswith("==" + known) for t in argv)
    assert {k: st for k, st in before.items() if k != stack} == {st.id: st for st in box.svc.stacks() if st.id != stack}
    env = [st.get("env", {}) for st in box.svc.stack("graywolf").main_component.build_steps]
    assert env == ([{"GRAYWOLF_BASE_URL": ""}] if part == "graywolf" else [{}])      # no local copy with its own checksums
    version_pin.leave(box.svc._paths, part)                          # another lane: the manifest's number again
    assert {st.id: st for st in box.svc.stacks()} == before


def test_a_running_console_sees_the_number_that_a_terminal_put_in_effect(box, monkeypatch):
    terminal = ControllerService(system=RealSystem(), paths=box.svc._paths)
    for number in ("2.3.1", "2.3.1rc1"):
        box.svc.stacks()
        monkeypatch.setitem(ANSWERS, PYPI.format("sbapp", number), ("200", '{"urls": [{}]}'))
        assert version_pin.take(terminal._system.runner.run, terminal._paths, "sideband", number) == ""
        assert f"sbapp=={number}" in _parts(box.svc, "reticulum", "sideband")[0]


def test_known_working_stays_the_manifests_number_for_its_readers(box):
    page, graywolf = web_client.view(box.svc), box.svc.fetched_version_state("graywolf")
    plan = box.svc.update("meshtastic-web", source="binary").summary
    for part, number in (("meshtastic-web", "2.8.2"), ("graywolf", "0.14.12")):
        assert version_pin.take(box.svc._system.runner.run, box.svc._paths, part, number) == ""
    assert web_client.view(box.svc) == page and "2.8.2" not in page["pin"]
    assert box.svc.fetched_version_state("graywolf") == graywolf
    assert box.svc.update("meshtastic-web", source="binary").summary == plan


def test_a_release_that_is_gone_since_the_save_changes_nothing(box):
    run, paths = box.svc._system.runner.run, box.svc._paths
    assert version_pin.take(run, paths, "sideband", "2.3.1") == ""
    assert "has no version 2.2.9" in version_pin.take(run, paths, "sideband", "2.2.9")
    assert version_pin.in_effect(paths)["sideband"]["version"] == "2.3.1"


def test_a_part_that_leaves_the_lane_leaves_the_others_on_it(box):
    run, paths = box.svc._system.runner.run, box.svc._paths
    assert version_pin.take(run, paths, "sideband", "2.3.1") == "" == version_pin.take(run, paths, "graywolf", "0.14.12")
    version_pin.leave(paths, "graywolf")
    assert list(version_pin.in_effect(paths)) == ["sideband"]


def test_manual_without_a_pin_is_known_working_and_stays_on_the_lane(box):
    before = box.svc.stacks()
    assert version_pin.take(box.svc._system.runner.run, box.svc._paths, "graywolf", "") == "" and box.asked == []
    assert version_pin.in_effect(box.svc._paths) == {"graywolf": {"version": "", "sha256": ""}}
    assert box.svc.stacks() == before


@pytest.mark.parametrize("text", ["{", "[]", '{"sideband": {"version": "main", "sha256": ""}}', '{"sideband": "2.3.1"}'])
def test_a_record_that_cannot_be_read_is_known_working(box, text):
    before = box.svc.stacks()
    (box.svc._paths.under("state")).mkdir(exist_ok=True)
    box.svc._paths.under("state", "version-pins.json").write_text(text)
    assert box.svc.stacks() == before
