"""The Manual Pin of the four parts that LHPC downloads as a release: a version number, looked up before it is saved.

Through `save_config_bundle` on the packaged manifest; the answers of GitHub and PyPI are recorded ones."""
import hashlib
import json
import tomllib

import pytest

import settings_fixture
from lhpc.adapters.cli import main as cli
from lhpc.core import config, manual_pin, version_pin, web_client
from lhpc.core.paths import Paths
from lhpc.core.probes import backends
from lhpc.core.probes.backends import CommandResult, RealSystem
from lhpc.core.service_base import ActionResult
from lhpc.core.services import ControllerService

SHA = "0123456789" * 4
DEB = "https://github.com/chrissnell/graywolf/releases/download/v{}/checksums.txt"
WEB = "https://api.github.com/repos/meshtastic/web/releases/tags/v{}"
PYPI = "https://pypi.org/pypi/{}/{}/json"
REGISTRY = "https://ghcr.io/v2/meshtastic/web/{}"
CLIENT = "ADD ./apps/web/dist . # buildkit"


def _web(*digests):
    return json.dumps({"assets": [{"name": "build.tar", "digest": d} for d in digests]})


def _container(number, steps=((CLIENT, "c"),), arch="arm64", config="200", lost=0):
    """The registry's answers for one version: its index, the image of `arch` and the image's history. `steps`: (command, the
    letter of its layer's sha256, "" for a command without a layer); the history leaves out the first `lost`."""
    def digest(what):
        return "sha256:" + hashlib.sha256(f"{number} {what}".encode()).hexdigest()
    other = {"digest": digest("amd64"), "platform": {"os": "linux", "architecture": "amd64"}}
    index = {"manifests": [other, {"digest": digest(arch), "platform": {"os": "linux", "architecture": arch}}]}
    image = {"config": {"digest": digest("config")}, "layers": [{"digest": f"sha256:{c * 64}"} for _, c in steps if c]}
    history = {"history": [{"created_by": by, **({} if c else {"empty_layer": True})} for by, c in steps[lost:]]}
    return {REGISTRY.format(f"manifests/v{number}"): ("200", json.dumps(index)),
            REGISTRY.format(f"manifests/{digest(arch)}"): ("200", json.dumps(image)),
            REGISTRY.format(f"blobs/{digest('config')}"): (config, json.dumps(history))}


ANSWERS = {
    **_container("2.8.2", [("ADD alpine.tar.gz / # buildkit", "a"), ("CMD [\"sh\"]", ""), (CLIENT, "c"), ("EXPOSE 8080", ""),
                           ("COPY nginx.conf /etc/nginx/ # buildkit", "b")]),
    **_container("2.6.7", [("ADD ./packages/web/dist . # buildkit", "d")]),
    **_container("3.0.0", [("COPY ./site . # buildkit", "a")]),
    **_container("3.0.1", [(CLIENT, "a"), (CLIENT, "b")]),
    **_container("3.0.2", arch="riscv64"),
    **_container("3.0.3", config="404"),
    **_container("3.0.4", config="503"),
    **_container("3.0.5", [("ADD alpine.tar.gz / # buildkit", "a"), (CLIENT, "c")], lost=1),
    **{url: (code, body.replace(f'"sha256:{"a" * 64}"', "null"))              # a layer without its sha256
       for url, (code, body) in _container("3.0.6", [(CLIENT, "a")]).items()},
    REGISTRY.format("manifests/v2.8.1"): ("403", "denied"),
    REGISTRY.format("manifests/v2.8.0"): ("200", "<html>"),
    DEB.format("0.14.12"): ("200", f"{'a' * 64}  graywolf_0.14.12_amd64.deb\r\n{'b' * 64} *graywolf_0.14.12_arm64.deb\n"),
    DEB.format("0.9.1"): ("200", "unavailable  graywolf_0.9.1_arm64.deb\n"),
    DEB.format("0.9.0"): ("200", f"{'a' * 64}  graywolf_0.9.0_armhf.deb\n"),
    WEB.format("2.6.6"): ("200", _web("sha256:" + "e" * 64)),          # from before upstream's containers
    WEB.format("3.0.3"): ("200", _web("sha256:" + "e" * 64)),
    WEB.format("2.6.4"): ("200", _web(None)),              # GitHub states a digest since mid-2025 only
    WEB.format("2.6.5"): ("200", _web()),                  # a release without the archive
    WEB.format("2.6.3"): ("403", '{"message": "rate limit"}'),
    WEB.format("2.6.2"): ("200", "<html>"),
    PYPI.format("meshtastic", "2.7.10"): ("200", '{"info": {"version": "2.7.10"}, "urls": [{"filename": "x.whl"}]}'),
    PYPI.format("sbapp", "2.3.1"): ("200", '{"info": {"version": "2.3.1"}, "urls": [{"filename": "x.whl"}]}'),
    PYPI.format("sbapp", "2.3.0"): ("200", '{"info": {"version": "2.3.0"}, "urls": []}'),
}
RIGHT = [("graywolf", "graywolf", "0.14.12"), ("meshtastic", "meshtastic-web", "2.8.2"),
         ("meshtastic", "meshtastic-web", "2.6.6"), ("meshtastic", "meshtastic-cli", "2.7.10"),
         ("reticulum", "sideband", "2.3.1")]
ASKED = {"2.8.2": 3, "2.6.6": 2}                   # the web client: the registry's three answers, or its "no" and GitHub's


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
        if "ghcr.io" in argv[-1]:                              # as the registry does
            headers = " ".join(argv)
            if "Authorization: Bearer " not in headers:
                code = "401"
            elif not all(f"application/vnd.{f}" in headers for f in (
                    "oci.image.index.v1+json", "docker.distribution.manifest.list.v2+json",
                    "oci.image.manifest.v1+json", "docker.distribution.manifest.v2+json")):
                code = "404"
        return CommandResult(0, f"{body}\n{code}", "")
    monkeypatch.setattr(backends.RealCommandRunner, "run", run)
    return b


@pytest.mark.parametrize("stack, part, number", RIGHT)
def test_a_version_that_exists_is_saved_and_a_blank_clears_it(box, stack, part, number):
    saved = box.save(stack, **{part: f" v{number} "})
    assert saved.ok, saved.details
    asked = ASKED.get(number, 1)
    assert box.pins() == {part: number} and len(box.asked) == asked
    comp = box.svc.stack(stack).component(part)
    assert manual_pin.saved(box.svc.config(), box.svc.stacks(), comp) == number
    assert box.save(stack, **{part: number}).ok and len(box.asked) == asked       # unchanged: nobody is asked
    assert box.save(stack, **{part: ""}).ok and box.pins() == {} and len(box.asked) == asked


@pytest.mark.parametrize("number, letter", [("2.8.2", "c"), ("2.6.7", "d"), ("2.6.6", "e")])
def test_the_web_clients_checksum_is_that_of_the_layer_it_was_added_with(box, number, letter):
    """The layers are listed without their commands; the commands that made none are in the history only."""
    assert version_pin.lookup(box.svc._system.runner.run, "meshtastic-web", number) == ("", letter * 64)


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
    ("meshtastic", "meshtastic-web", "2.8.0", "ghcr.io/meshtastic/web gave no usable answer"),
    ("meshtastic", "meshtastic-web", "2.6.3", "HTTP 403"),
    ("meshtastic", "meshtastic-web", "2.6.2", "no usable answer"),
    ("meshtastic", "meshtastic-web", "3.0.0", "no usable answer"),
    ("meshtastic", "meshtastic-web", "3.0.1", "no usable answer"),
    ("meshtastic", "meshtastic-web", "3.0.2", "no usable answer"),
    ("meshtastic", "meshtastic-web", "3.0.5", "no usable answer"),
    ("meshtastic", "meshtastic-web", "3.0.6", "no usable answer"),
    ("meshtastic", "meshtastic-web", "3.0.3", "could not be asked"),      # never GitHub's incomplete archive instead
    ("meshtastic", "meshtastic-web", "3.0.4", "HTTP 503"),
    ("graywolf", "graywolf", "0.9.0", "no package for this box"),
    ("graywolf", "graywolf", "0.9.1", "no package for this box, or no checksum for it"),
    ("reticulum", "sideband", "2.3.0", "nothing to download")])
def test_a_release_that_cannot_be_installed_with_its_check_is_refused(box, stack, part, number, why):
    refused = box.save(stack, **{part: number})
    assert not refused.ok and any(why in line for line in refused.details), refused.details
    assert not box.local.exists()


def test_a_number_edited_by_hand_that_is_none_counts_as_no_pin(box):
    box.local.write_text('[pins]\nsideband = "main"\n')
    comp = box.svc.stack("reticulum").component("sideband")
    assert manual_pin.saved(box.svc.config(), box.svc.stacks(), comp) == ""


@pytest.mark.parametrize("text", ["v", " V "])
def test_a_v_alone_is_refused_and_the_saved_number_stays(box, text):
    assert box.save("reticulum", sideband="2.3.1").ok
    refused = box.save("reticulum", sideband=text)
    assert not refused.ok and any("please enter a version number" in line for line in refused.details)
    assert box.pins() == {"sideband": "2.3.1"}


@pytest.mark.parametrize("value", [False, 0, None])
def test_a_value_that_is_no_text_leaves_the_saved_number(box, value):
    assert box.save("reticulum", sideband="2.3.1").ok
    assert not box.save("reticulum", sideband=value).ok and box.pins() == {"sideband": "2.3.1"}


def test_a_number_belongs_to_the_page_of_its_app(box):
    refused = box.save("graywolf", sideband="2.3.1")
    assert not refused.ok and any("sideband" in line for line in refused.details) and box.asked == []


@pytest.mark.parametrize("stack, part, number", RIGHT)
def test_the_terminal_sets_shows_and_clears_a_number(box, monkeypatch, capsys, stack, part, number):
    monkeypatch.setattr(cli, "ControllerService", lambda: box.svc)
    assert cli.main(["pin", part, number]) == 0 and box.pins() == {part: number}
    assert f"  lhpc install {stack} --source manual\n" in capsys.readouterr().out       # the app brings its part
    monkeypatch.setattr(ControllerService, "is_installed", lambda self, sid: True)
    assert cli.main(["pin", part, number]) == 0
    where = stack if part == "sideband" else part                                # its source comes with the app
    assert f"  lhpc install {where} --source manual\n" in capsys.readouterr().out
    assert cli.main(["pin", part]) == 0 and f"pin:     version {number}\n" in capsys.readouterr().out
    assert cli.main(["pin", part, "77.1.1"]) == 1 and "has no version 77.1.1" in capsys.readouterr().out
    assert cli.main(["pin", part, "--clear"]) == 0 and box.pins() == {}
    capsys.readouterr()
    known = version_pin.wanted(box.svc, part)[0]
    kind = "commit" if part == "meshtastic-cli" else "version"
    assert cli.main(["pin", part]) == 0 and f"none (Known working: {kind} {known})\n" in capsys.readouterr().out


def test_the_terminal_names_the_part_that_builds_the_meshcom_firmware(box, monkeypatch, capsys):
    monkeypatch.setattr(cli, "ControllerService", lambda: box.svc)
    box.local.write_text(f'[pins]\nmeshcom-firmware = "{SHA}"\n')                # saved already: nobody is asked
    node = box.svc.stack("meshcom").component("meshcom-qemu").source.path
    box.svc._paths.resolve_source(node).mkdir(parents=True)
    assert cli.main(["pin", "meshcom-firmware", SHA]) == 0
    assert "  lhpc update meshcom-qemu --source manual\n" in capsys.readouterr().out


# ---- the number in effect ----------------------------------------------------------------------

CARRIER = {"meshtastic-cli": "meshtastic"}


def _on_manual(svc, part):
    """The part put on the lane Manual at its saved pin; what runs its build is not part of these tests."""
    return version_pin.install(svc, part, True, lambda: ActionResult(True, ""))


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
    assert _on_manual(box.svc, part).ok
    argv, inputs, marker, announce = _parts(box.svc, stack, part)
    known = version_pin.known_working(before[stack].component(CARRIER.get(part, part)), part)
    assert known and known != number and known not in announce and "LHPC pin" not in announce
    assert number in announce or part == "sideband"                  # its line names no number
    want, recorded = {
        "graywolf": ([number, "--from-upstream"], marker.endswith(f".lhpc-built-{number}")),
        "meshtastic-web": ([number, {"2.8.2": "c", "2.6.6": "e"}.get(number, "") * 64], True),                # web.provenance records it, from the script's arguments
        # The record beside meshtasticd stays the manifest's: a binary install's receipt holds its hash.
        "meshtastic-cli": ([f"meshtastic=={number}"], inputs.get("meshtastic-cli") == known),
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
        monkeypatch.setitem(ANSWERS, PYPI.format("sbapp", number), ("200", '{"info": {"version": "%s"}, "urls": [{}]}' % number))
        assert terminal.save_config_bundle("reticulum", pins={"sideband": number}).ok and _on_manual(terminal, "sideband").ok
        assert f"sbapp=={number}" in _parts(box.svc, "reticulum", "sideband")[0]


def test_known_working_stays_the_manifests_number_for_its_readers(box):
    page = web_client.view(box.svc)
    plan = box.svc.update("meshtastic-web", source="binary").summary
    assert box.save("meshtastic", meshtastic_web="2.8.2").ok and _on_manual(box.svc, "meshtastic-web").ok
    now = web_client.view(box.svc)
    assert now["options"][:3] == page["options"][:3] and now["pin"] == page["pin"] != "2.8.2"
    assert box.svc.update("meshtastic-web", source="binary").summary == plan


def test_a_release_that_is_gone_since_the_save_changes_nothing(box):
    assert box.save("reticulum", sideband="2.3.1").ok and _on_manual(box.svc, "sideband").ok
    box.local.write_text('[pins]\nsideband = "2.2.9"\n')
    res = _on_manual(box.svc, "sideband")
    assert not res.ok and "has no version 2.2.9" in res.summary
    assert version_pin.in_effect(box.svc._paths)["sideband"]["version"] == "2.3.1"


@pytest.mark.parametrize("stack, part, number", RIGHT)
def test_the_number_in_effect_stays_while_the_settings_do_not_read(box, stack, part, number):
    assert box.save(stack, **{part: number}).ok and _on_manual(box.svc, part).ok
    settings_fixture.spoil(box.svc._paths.runtime_root)
    with pytest.raises(config.ConfigError, match="local.toml"):
        box.svc.update(part, apply=True, source="manual")
    assert version_pin.in_effect(box.svc._paths)[part]["version"] == number


def test_a_part_that_leaves_the_lane_leaves_the_others_on_it(box):
    assert _on_manual(box.svc, "sideband").ok and _on_manual(box.svc, "graywolf").ok
    version_pin.leave(box.svc._paths, "graywolf")
    assert list(version_pin.in_effect(box.svc._paths)) == ["sideband"]


def test_manual_without_a_pin_is_known_working_and_stays_on_the_lane(box):
    before = box.svc.stacks()
    assert _on_manual(box.svc, "graywolf").ok and box.asked == []
    assert version_pin.in_effect(box.svc._paths) == {"graywolf": {"version": "", "sha256": ""}}
    assert box.svc.stacks() == before


@pytest.mark.parametrize("text", ["{", "[]", '{"sideband": {"version": "main", "sha256": ""}}', '{"sideband": "2.3.1"}'])
def test_a_record_that_cannot_be_read_is_known_working(box, text):
    before = box.svc.stacks()
    (box.svc._paths.under("state")).mkdir(exist_ok=True)
    box.svc._paths.under("state", "version-pins.json").write_text(text)
    assert box.svc.stacks() == before


def test_a_damaged_entry_of_the_record_leaves_the_other_parts_at_their_numbers(box):
    record = box.svc._paths.under("state", "version-pins.json")
    for part, number in (("graywolf", "0.14.12"), ("sideband", "2.3.1")):
        assert box.save(box.svc.stack_of(part), **{part: number}).ok and _on_manual(box.svc, part).ok
    text = json.loads(record.read_text())
    text["graywolf"]["version"] = "?"
    record.write_text(json.dumps(text))
    assert {p: n["version"] for p, n in version_pin.in_effect(box.svc._paths).items()} == {"sideband": "2.3.1"}
    assert box.save("meshtastic", meshtastic_web="2.8.2").ok and _on_manual(box.svc, "meshtastic-web").ok
    assert sorted(json.loads(record.read_text())) == ["meshtastic-web", "sideband"]


@pytest.mark.parametrize("part, short, name", [("meshtastic-cli", "2.7", "2.7.0"), ("sideband", "1.8", "1.8.0")])
def test_a_shortened_number_is_refused_with_the_name_of_its_release(box, monkeypatch, capsys, part, short, name):
    monkeypatch.setattr(cli, "ControllerService", lambda: box.svc)
    package = {"meshtastic-cli": "meshtastic"}.get(part, "sbapp")               # PyPI answers for 2.7 with 2.7.0
    monkeypatch.setitem(ANSWERS, PYPI.format(package, short), ("200", '{"info": {"version": "%s"}, "urls": [{}]}' % name))
    assert cli.main(["pin", part, short]) == 1 and box.pins() == {}
    assert f"PyPI names it {name}, not {short}" in capsys.readouterr().out


def test_the_terminal_lists_only_the_parts_that_can_have_a_pin(box, monkeypatch, capsys):
    monkeypatch.setattr(cli, "ControllerService", lambda: box.svc)
    assert cli.main(["pin"]) == 0
    parts = {p.strip() for ln in capsys.readouterr().out.splitlines() for p in ln.split(",")}
    assert "meshcom-qemu" in parts and "meshcom-gps" not in parts                              # the relay has a repository
    assert cli.main(["pin", "meshcom-gps"]) == 1 and "has no pin" in capsys.readouterr().out
