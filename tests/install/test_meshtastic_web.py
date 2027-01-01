"""The Meshtastic web client as its own component (docs/provenance.md, "The web client"): four
selectors (binary = the manifest pin, manual = the user's, stable / dev = a lab-smoked index-v3 entry), the selector kept
by a bare update or rebuild (D3), the pairing with the installed meshtasticd, and the move of the
served root out of the meshtasticd tree. Driven through the service with only the HTTP and
extraction seams stubbed, so the real index parser, selection and record run."""
from __future__ import annotations

import json
import re

import pytest
import stores_fixture
from htmlq import parse

from lhpc.core import binary_install as bi
from lhpc.core import stackupdates, version_pin
from lhpc.core import web_client as wc
from lhpc.core.assets import asset_path
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService

DAEMON_A, DAEMON_B = "a" * 40, "b" * 40
_REAL_HTTP_GET = bi._http_get
_REAL_OPEN_STREAM = bi._open_stream


def _svc(tmp_path, monkeypatch, manifest_path=None):
    monkeypatch.setattr(ControllerService, "binary_target", lambda self: "aarch64-trixie")
    return ControllerService(manifest_path=manifest_path, system=FakeSystem().system,
                             paths=Paths(runtime_root=tmp_path))


def _web(sha, channel, daemon, web_commit="c" * 40, version="2.8.0"):
    filename = f"meshtastic-web-{sha}.tar.zst"
    return {"filename": filename, "url": f"https://example.invalid/{filename}", "sha256": sha,
            "size": 10, "built_from": web_commit,
            "components": {"meshtastic-web": web_commit, "meshtastic": daemon},
            "lhpc_commit": "d" * 40, "builder_commit": "e" * 40, "target": "aarch64-trixie",
            "os": "trixie", "container_digest": "debian@sha256:" + "f" * 64, "runtime_deps": [],
            "smoke": {"mode": "mandatory", "result": "passed"}, "extract_to": "runtime-root",
            "inputs": {}, "channel": channel, "web_version": version,
            "published_at": "2026-10-16T08:00:00Z"}


def _serve(monkeypatch, entries):
    """The index (schema 3) and an extraction that lays down the client the entry names."""
    index = {"schema": 3, "stacks": {"meshtastic-web": entries}}
    monkeypatch.setattr(bi, "_http_get", lambda url, max_bytes: json.dumps(index).encode())
    monkeypatch.setattr(bi, "require_zstd", lambda: None)
    monkeypatch.setattr(bi, "download_artifact", lambda entry, dest: open(dest, "wb").close())

    def extract(tar_path, stage, roots):
        assert roots == (wc.ROOT_REL + "/web",)
        web = __import__("pathlib").Path(stage) / wc.ROOT_REL / "web"
        web.mkdir(parents=True)
        (web / "index.html").write_text(f"client from {tar_path}")
        return [wc.ROOT_REL + "/web/index.html"]
    monkeypatch.setattr(bi, "validate_and_extract", extract)


def _daemon(svc, binary_receipt, commit):
    """meshtasticd installed from a binary whose recorded commit is `commit`."""
    binary_receipt(svc, "meshtastic", commits=dict.fromkeys(svc.binary_spec("meshtastic").covers, commit))


def _binary_client(svc, version, sha=""):
    """What the `binary` build leaves: the fetch script's files and record, then the controller's. `sha`: the manifest's."""
    from lhpc.core.lifecycle import BUILD_MARKER_TEXT
    comp = wc.component(svc)
    root = svc._paths.runtime_root
    (root / wc.ROOT_REL / "web").mkdir(parents=True, exist_ok=True)
    (root / wc.ROOT_REL / "web" / "index.html").write_text("pinned client")
    (root / wc.PROVENANCE_REL).write_text(f"web_version={version}\nweb_sha256={sha or wc.pin(comp)[1]}\n"
                                          "pinned=yes\nsource=lhpc-manifest\n")
    wc.record_binary(svc)
    svc.build_inputs_path(comp).write_text(svc.build_inputs_text(comp))
    (root / comp.build_marker).write_text(BUILD_MARKER_TEXT)


# ---- the component -------------------------------------------------------------------------

def test_the_web_client_is_its_own_component_outside_the_meshtasticd_tree(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch)
    st = svc.stack("meshtastic")
    web, daemon = st.component("meshtastic-web"), st.component("meshtastic")
    assert web.optional and not web.run_argv                    # never started with the stack
    assert web.build_marker == wc.ROOT_REL + "/.lhpc-built"     # static: D3
    assert web.build_root == wc.ROOT_REL
    assert wc.pin(web)[0] and len(wc.pin(web)[1]) == 64
    assert not any(wc.SCRIPT in " ".join(s["argv"]) for s in daemon.build_steps)
    assert "meshtastic-web" not in dict(daemon.build_inputs)    # a web move no longer rebuilds it
    root = next(p for p in daemon.config_file.params if p.key == "RootPath")
    assert root.default == "{runtime}/" + wc.ROOT_REL + "/web"
    assert "meshtastic-web" not in svc.binary_spec("meshtastic").covers


# ---- selection -----------------------------------------------------------------------------

def test_select_web_takes_the_first_entry_of_the_channel_paired_with_the_installed_daemon():
    entries = [bi._parse_entry("meshtastic-web", e) for e in (
        _web("1" * 64, "dev", DAEMON_A), _web("2" * 64, "stable", DAEMON_B),
        _web("3" * 64, "stable", DAEMON_A), _web("4" * 64, "stable", DAEMON_A))]
    assert bi.select_web(entries, "stable", DAEMON_A).sha256 == "3" * 64
    assert bi.select_web(entries, "dev", DAEMON_A).sha256 == "1" * 64
    assert entries[0].provenance["channel"] == "dev" and entries[0].provenance["web_version"] == "2.8.0"
    with pytest.raises(bi.BinaryInstallError, match="--source binary"):
        bi.select_web(entries, "dev", DAEMON_B)


def test_pinned_is_refused_the_web_client_has_no_compiled_lane(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch)
    res = svc.update("meshtastic-web", apply=True, source="pinned")
    assert not res.ok and res.data["refusal"] == "no_compiled_lane"
    assert "lhpc update meshtastic-web --source binary --yes" in res.next_commands


def test_stable_installs_the_entry_paired_with_the_installed_daemon(tmp_path, monkeypatch, binary_receipt):
    svc = _svc(tmp_path, monkeypatch)
    _daemon(svc, binary_receipt, DAEMON_A)
    _serve(monkeypatch, [_web("5" * 64, "stable", DAEMON_B), _web("6" * 64, "stable", DAEMON_A)])
    res = svc.update("meshtastic-web", apply=True, source="stable")
    assert res.ok, res.summary
    prov = wc.read_provenance(svc._paths)
    assert (prov["selector"], prov["meshtasticd"], prov["web_sha256"]) == ("stable", DAEMON_A, "6" * 64)
    assert (tmp_path / wc.ROOT_REL / "web" / "index.html").is_file()
    assert svc.is_built(wc.component(svc))
    assert "(stable, differs)" in wc.status(svc)


def test_no_paired_entry_is_refused_before_any_download(tmp_path, monkeypatch, binary_receipt):
    svc = _svc(tmp_path, monkeypatch)
    _daemon(svc, binary_receipt, DAEMON_A)
    _serve(monkeypatch, [_web("5" * 64, "stable", DAEMON_B)])
    monkeypatch.setattr(bi, "download_artifact", lambda *a: pytest.fail("must refuse first"))
    res = svc.update("meshtastic-web", apply=True, source="stable")
    assert not res.ok and res.data["refusal"] == "none_paired"
    assert "lhpc update meshtastic-web --source binary --yes" in res.next_commands


@pytest.mark.parametrize("cause, said", [("malformed", "malformed published_at"),
                                         ("unreachable", "download failed"),
                                         ("no-zstd", "zstd is not installed")])
def test_any_other_index_error_is_a_plain_failure_not_the_typed_refusal(tmp_path, monkeypatch, binary_receipt,
                                                                        cause, said):
    """Only "no pair" is the typed `none_paired`; a malformed entry, an unreachable index and a
    missing zstd fail plainly."""
    import urllib.error
    real_zstd = bi.require_zstd
    svc = _svc(tmp_path, monkeypatch)
    _daemon(svc, binary_receipt, DAEMON_A)
    _serve(monkeypatch, [{**_web("5" * 64, "stable", DAEMON_A),
                          **({"published_at": "yesterday"} if cause == "malformed" else {})}])
    if cause == "unreachable":
        class _Down:
            def open(self, req, timeout):
                raise urllib.error.URLError("network unreachable")
        monkeypatch.setattr(bi, "_http_get", _REAL_HTTP_GET)          # the real fetch, its network down
        monkeypatch.setattr(bi, "_open_stream", _REAL_OPEN_STREAM)
        monkeypatch.setattr(bi.urllib.request, "build_opener", lambda *a: _Down())    # rule-4: no network, the opener refuses
    if cause == "no-zstd":
        monkeypatch.setattr(bi, "require_zstd", real_zstd)
        monkeypatch.setattr(bi.shutil, "which", lambda name: None)
    res = svc.update("meshtastic-web", apply=True, source="stable")
    assert not res.ok and res.data == {"binary_failed": True}
    assert said in res.summary


_GONE = object()


@pytest.mark.parametrize("bad", [
    {"web_version": _GONE}, {"web_version": ""}, {"web_version": "2.8.0 beta"},
    {"web_version": "2.8.0\nselector=binary"}, {"web_version": "v" * 65},
    {"channel": _GONE}, {"channel": "nightly"},
    {"components": {"meshtastic": DAEMON_A}},
    {"components": {"meshtastic-web": "c" * 9, "meshtastic": DAEMON_A}},
    {"components": {"meshtastic-web": "c" * 40}},
], ids=["no-version", "empty-version", "space-version", "newline-version", "long-version", "no-channel",
        "other-channel", "no-web-commit", "short-web-commit", "no-daemon-commit"])
@pytest.mark.parametrize("where", ["matching", "later"])
def test_a_web_entry_without_valid_metadata_fails_plainly_before_any_download(
        tmp_path, monkeypatch, binary_receipt, bad, where):
    """The web fields are checked while the index is parsed: a malformed entry, the one that
    would match or a LATER one, refuses the read plainly; nothing is downloaded or recorded."""
    svc = _svc(tmp_path, monkeypatch)
    _daemon(svc, binary_receipt, DAEMON_A)
    broken = {**_web("5" * 64, "stable", DAEMON_A), **bad}
    broken = {k: v for k, v in broken.items() if v is not _GONE}
    _serve(monkeypatch, [broken] if where == "matching" else [_web("6" * 64, "stable", DAEMON_A), broken])
    monkeypatch.setattr(bi, "download_artifact", lambda *a: pytest.fail("must refuse first"))
    res = svc.update("meshtastic-web", apply=True, source="stable")
    assert not res.ok and res.data == {"binary_failed": True}
    assert "lacks a valid channel, web_version or component commit" in res.summary
    assert not (tmp_path / wc.PROVENANCE_REL).exists()


@pytest.mark.parametrize("channel, label", [("stable", "v2.7.2"), ("dev", "nightly-v2.7.2-53ffb84b3c82")])
def test_the_publishers_version_labels_install(tmp_path, monkeypatch, binary_receipt, channel, label):
    """lhpc-binaries publishes upstream's release labels (its lib_index.py: `[A-Za-z0-9.@+_-]{1,64}`);
    the two the live index carries parse, install and are recorded as published."""
    svc = _svc(tmp_path, monkeypatch)
    _daemon(svc, binary_receipt, DAEMON_A)
    _serve(monkeypatch, [_web("6" * 64, channel, DAEMON_A, version=label)])
    assert svc.update("meshtastic-web", apply=True, source=channel).ok
    assert wc.read_provenance(svc._paths)["web_version"] == label


# ---- D3: the choice survives; a pin move changes only the known-working entry ----------------

def test_a_bare_update_keeps_the_recorded_selector(tmp_path, monkeypatch, binary_receipt):
    svc = _svc(tmp_path, monkeypatch)
    _daemon(svc, binary_receipt, DAEMON_A)
    _serve(monkeypatch, [_web("6" * 64, "dev", DAEMON_A)])
    assert svc.update("meshtastic-web", apply=True, source="dev").ok
    assert svc.stack_lane("meshtastic-web") == ""      # the CLI's bare update
    _serve(monkeypatch, [_web("7" * 64, "dev", DAEMON_A), _web("6" * 64, "dev", DAEMON_A)])
    assert svc.update("meshtastic-web", apply=True, source="").ok
    prov = wc.read_provenance(svc._paths)
    assert (prov["selector"], prov["web_sha256"]) == ("dev", "7" * 64)


def test_a_pin_move_leaves_a_stable_client_built_and_makes_a_binary_one_read_behind(
        tmp_path, monkeypatch, binary_receipt):
    svc = _svc(tmp_path, monkeypatch)
    _daemon(svc, binary_receipt, DAEMON_A)
    pin = wc.pin(wc.component(svc))[0]
    _binary_client(svc, pin)
    assert "(binary, current)" in wc.status(svc)
    _binary_client(svc, "0.0.1")                                    # the pin moved past it
    line = wc.status(svc)
    assert "(binary, behind; pin " + pin in line and svc.is_built(wc.component(svc))
    _serve(monkeypatch, [_web("6" * 64, "stable", DAEMON_A, version="0.0.1")])
    assert svc.update("meshtastic-web", apply=True, source="stable").ok
    assert "(stable, differs)" in wc.status(svc)      # never behind: not the pin's
    assert svc.is_built(wc.component(svc))


def _fetch_svc(tmp_path, monkeypatch, rc):
    """A service whose `binary` fetch step (the web-assets script) returns `rc` and, when that is 0, records the
    version it was given as the script does; nothing else is faked, so the real build loop runs."""
    from lhpc.core.probes.backends import CommandResult

    class _Fetch(dict):
        def get(self, argv, default=None):
            web = len(argv) > 1 and argv[1].endswith("/" + wc.SCRIPT)
            if web and rc == 0:
                (tmp_path / wc.PROVENANCE_REL).write_text(f"web_version={argv[3]}\nweb_sha256={argv[4]}\npinned=yes\n")
            return CommandResult(rc, "", "" if rc == 0 else "curl: (6) could not resolve host") if web else default
    monkeypatch.setattr(ControllerService, "binary_target", lambda self: "aarch64-trixie")
    return ControllerService(system=FakeSystem(commands=_Fetch()).system, paths=Paths(runtime_root=tmp_path))


def test_a_failed_switch_to_binary_keeps_the_stable_client_and_its_record(tmp_path, monkeypatch, binary_receipt):
    """The `binary` choice is recorded only by a build that succeeded: a failed fetch leaves the
    stable client AND its record as they were (never "binary, current" over stable bytes)."""
    svc = _fetch_svc(tmp_path, monkeypatch, rc=1)
    _daemon(svc, binary_receipt, DAEMON_A)
    _serve(monkeypatch, [_web("6" * 64, "stable", DAEMON_A)])
    assert svc.update("meshtastic-web", apply=True, source="stable").ok
    files = (tmp_path / wc.ROOT_REL / "web" / "index.html", tmp_path / wc.PROVENANCE_REL)
    before = {p: p.read_bytes() for p in files}
    res = svc.update("meshtastic-web", apply=True, source="binary")
    assert not res.ok
    assert {p: p.read_bytes() for p in files} == before
    assert "(stable, differs)" in wc.status(svc)


def test_a_switch_to_binary_builds_the_pin_and_records_it_under_the_web_lock(tmp_path, monkeypatch, binary_receipt):
    """With stable recorded, `--source binary` runs the pin's fetch (not the stable re-install), and
    the `binary` record is written while the web lock is still held, so no stable/dev install can
    land between the build and the record."""
    from lhpc.core import reslock
    svc = _fetch_svc(tmp_path, monkeypatch, rc=0)
    _daemon(svc, binary_receipt, DAEMON_A)
    _serve(monkeypatch, [_web("6" * 64, "stable", DAEMON_A)])
    assert svc.update("meshtastic-web", apply=True, source="stable").ok
    monkeypatch.setattr(bi, "download_artifact", lambda *a: pytest.fail("the stable client was fetched again"))
    real, held = wc.record_binary, []

    def record_binary(s):
        try:
            with wc.lock(s._paths):
                held.append(False)
        except reslock.ResourceBusy:
            held.append(True)
        real(s)
    monkeypatch.setattr(wc, "record_binary", record_binary)
    res = svc.update("meshtastic-web", apply=True, source="binary")
    assert res.ok, (res.summary, res.details)
    assert held == [True]
    assert wc.selector(wc.read_provenance(svc._paths)) == "binary"


def test_a_client_leaves_manual_for_stable_only_when_that_is_installed(tmp_path, monkeypatch, binary_receipt):
    svc = _fetch_svc(tmp_path, monkeypatch, rc=0)
    _daemon(svc, binary_receipt, DAEMON_A)
    _binary_client(svc, "0.0.1")
    assert svc.update("meshtastic-web", apply=True, source="manual").ok
    _serve(monkeypatch, [_web("6" * 64, "stable", DAEMON_A)])
    with monkeypatch.context() as broken:                                     # a paired entry whose download breaks off
        broken.setattr(bi, "download_artifact", lambda *a: (_ for _ in ()).throw(bi.BinaryInstallError("broken off")))
        assert not svc.update("meshtastic-web", apply=True, source="stable").ok
    assert list(version_pin.in_effect(svc._paths)) == ["meshtastic-web"]
    for entry, lane in ((_web("6" * 64, "stable", DAEMON_B), "manual"), (_web("6" * 64, "stable", DAEMON_A), "stable")):
        _serve(monkeypatch, [entry])
        assert svc.update("meshtastic-web", apply=True, source="stable").ok is (lane == "stable")
        assert wc.selector(wc.read_provenance(svc._paths)) == lane
        assert list(version_pin.in_effect(svc._paths)) == (["meshtastic-web"] if lane == "manual" else [])


def _cli(svc, monkeypatch, *argv):
    from lhpc.adapters.cli import main as cli_main
    monkeypatch.setattr(cli_main, "ControllerService", lambda *a, **k: svc)
    return cli_main.main(list(argv))


@pytest.mark.parametrize("source", [(), ("--source", "binary")])
def test_the_update_command_installs_the_pinned_client(tmp_path, monkeypatch, binary_receipt, capsys, source):
    svc = _fetch_svc(tmp_path, monkeypatch, rc=0)
    _daemon(svc, binary_receipt, DAEMON_A)
    _binary_client(svc, "0.0.1")
    marker = tmp_path / wc.component(svc).build_marker
    marker.unlink()                                                 # only the build writes it again
    rc = _cli(svc, monkeypatch, "update", "meshtastic-web", *source, "--yes")
    assert rc == 0 and marker.is_file(), capsys.readouterr().out
    prov = wc.read_provenance(svc._paths)
    assert (prov["web_version"], wc.selector(prov)) == (wc.pin(wc.component(svc))[0], "binary"), prov


@pytest.mark.parametrize("yes, installed", [(True, True), (False, False)])
def test_the_update_command_installs_a_stable_client_once_confirmed(tmp_path, monkeypatch, binary_receipt, capsys,
                                                                   yes, installed):
    from lhpc.adapters.cli import main as cli_main
    svc = _fetch_svc(tmp_path, monkeypatch, rc=0)
    _daemon(svc, binary_receipt, DAEMON_A)
    _serve(monkeypatch, [_web("6" * 64, "stable", DAEMON_A)])
    asked = []
    monkeypatch.setattr(cli_main, "_confirm", lambda prompt: asked.append(prompt))          # answered no
    rc = _cli(svc, monkeypatch, "update", "meshtastic-web", "--source", "stable", *(["--yes"] if yes else []))
    assert rc == 0 and len(asked) == (0 if yes else 1), capsys.readouterr().out
    assert (wc.read_provenance(svc._paths).get("selector") == "stable") is installed


def _source_check(svc, monkeypatch, capsys, *target):
    capsys.readouterr()
    _cli(svc, monkeypatch, "source-check", *target, "--json")
    return json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("target", [(), ("meshtastic",), ("meshtastic-web",)])
def test_a_source_check_names_a_client_older_than_the_pin(tmp_path, monkeypatch, binary_receipt, capsys, target):
    """`stacks_behind` is what a self-update reports, so the name in it is one `lhpc update` accepts and acts on."""
    svc = _svc(tmp_path, monkeypatch)
    _daemon(svc, binary_receipt, DAEMON_A)
    _serve(monkeypatch, [])
    _binary_client(svc, "0.0.1")
    doc = _source_check(svc, monkeypatch, capsys, *target)
    assert doc["data"]["stacks_behind"] == ["meshtastic-web"], doc
    assert "have an update" in doc["summary"], doc
    _binary_client(svc, wc.pin(wc.component(svc))[0])
    current = _source_check(svc, monkeypatch, capsys, *target)
    assert current["data"]["stacks_behind"] == [], current
    # still looked at: the same number checked, one verdict moved from behind to current
    before, after = doc["data"], current["data"]
    assert after["checked"] == before["checked"] >= 1, current
    assert after["counts"]["up_to_date"] == before["counts"]["up_to_date"] + 1, current


@pytest.mark.parametrize("installed, pinned, offered", [
    ("9.9.9", "9.9.9.8-gabc1234", True), ("9.9.9.8-gabc1234", "9.9.9.12-g0123abc", True),
    ("9.9.9.8-gabc1234", "9.9.10", True), ("9.9.9.8-gabc1234", "9.9.9", False),
    ("9.9.9.12-g0123abc", "9.9.9.8-gabc1234", False)])
def test_a_commit_as_the_pin_is_newer_than_the_release_before_it(tmp_path, monkeypatch, binary_receipt, capsys,
                                                                 installed, pinned, offered):
    """The pin's label counts the commits after that release: a dash there would read as a version before it."""
    manifest = tmp_path / "manifest.toml"
    manifest.write_text(re.sub(r'(?<=meshtastic-web-assets\.sh", "{runtime}/build/tools/meshtastic-web/web", ")[^"]+', pinned,
                               asset_path("manifest.example.toml").read_text()))
    svc = _svc(tmp_path, monkeypatch, manifest)
    _daemon(svc, binary_receipt, DAEMON_A)
    _serve(monkeypatch, [])
    _binary_client(svc, installed)
    said = _source_check(svc, monkeypatch, capsys, "meshtastic-web")["data"]
    assert (said["stacks_behind"], said["counts"]["behind"], said["counts"]["up_to_date"]) == (
        ["meshtastic-web"] * offered, offered, not offered)


@pytest.mark.parametrize("target", [(), ("meshtastic",), ("meshtastic-web",)])
def test_other_files_of_the_pinned_version_are_an_update_until_the_command_brings_them(tmp_path, monkeypatch, binary_receipt,
                                                                                        capsys, web, target):
    """2.8.3 came first as upstream's build.tar, without files that it asks for. A box that has it keeps the version number
    when the pin moves to the complete files, so the number alone would call it current."""
    svc = _fetch_svc(tmp_path, monkeypatch, rc=0)
    _daemon(svc, binary_receipt, DAEMON_A)
    _serve(monkeypatch, [])
    version, sha = wc.pin(wc.component(svc))
    _binary_client(svc, version, sha="1" * 64)
    page = web(service_factory=lambda: svc)

    def row():
        answer = page.get("/stacks/meshtastic/body")
        assert answer.status_code == 200
        doc = parse(answer.get_data(as_text=True))
        shown = doc.within(doc.by_id("webclient-line"))
        return shown.find("span", class_="pill")[0].text, len(shown.find("span", **{"data-state": "behind"}))
    assert f"web client {version} (binary, behind; the pin has other files of this version)" in wc.status(svc)
    assert row() == (version, 1)
    assert _source_check(svc, monkeypatch, capsys, *target)["data"]["stacks_behind"] == ["meshtastic-web"]

    assert _cli(svc, monkeypatch, "update", "meshtastic-web", "--yes") == 0
    assert wc.read_provenance(svc._paths)["web_sha256"] == sha
    assert f"web client {version} (binary, current)" in wc.status(svc)
    assert _source_check(svc, monkeypatch, capsys, *target)["data"]["stacks_behind"] == []
    assert row() == (version, 0)


def test_a_check_of_the_client_alone_does_not_date_the_sources_check(tmp_path, monkeypatch, binary_receipt, capsys):
    """The console shows `checked_at` for the installed sources, which that check never looked at."""
    svc = _svc(tmp_path, monkeypatch)
    _daemon(svc, binary_receipt, DAEMON_A)
    _binary_client(svc, "0.0.1")
    stackupdates.record(svc._paths, {}, now=1000)
    assert _source_check(svc, monkeypatch, capsys, "meshtastic-web")["data"]["checked"] == 1
    assert stackupdates.read_cache(svc._paths)["checked_at"] == 1000


@pytest.mark.parametrize("target", [(), ("meshtastic",), ("meshtastic-web",)])
def test_a_source_check_offers_no_older_client_as_an_update(tmp_path, monkeypatch, binary_receipt, capsys, target):
    """After a pin moved back, an "update" would install the older client (red before: named in `stacks_behind`)."""
    svc = _svc(tmp_path, monkeypatch)
    _daemon(svc, binary_receipt, DAEMON_A)
    _serve(monkeypatch, [])
    _binary_client(svc, "999.0.0")
    doc = _source_check(svc, monkeypatch, capsys, *target)
    assert doc["data"]["stacks_behind"] == [] and "have an update" not in doc["summary"], doc
    assert stackupdates.fetched_releases(svc, *target)[wc.COMPONENT] == stackupdates.UP_TO_DATE      # still looked at


def test_a_source_check_does_not_name_a_stable_an_absent_or_another_stacks_client(tmp_path, monkeypatch,
                                                                                binary_receipt, capsys):
    svc = _svc(tmp_path, monkeypatch)
    _daemon(svc, binary_receipt, DAEMON_A)
    _serve(monkeypatch, [_web("6" * 64, "stable", DAEMON_A, version="0.0.1")])
    absent = _source_check(svc, monkeypatch, capsys, "meshtastic-web")
    assert absent["ok"] and absent["data"]["stacks_behind"] == [], absent
    assert svc.update("meshtastic-web", apply=True, source="stable").ok
    assert _source_check(svc, monkeypatch, capsys, "meshtastic-web")["data"]["stacks_behind"] == []
    _binary_client(svc, "0.0.1")
    assert _source_check(svc, monkeypatch, capsys, "daemon")["data"]["stacks_behind"] == []


# ---- the pairing with meshtasticd ------------------------------------------------------------

def test_a_daemon_change_reads_unproven_in_status_and_doctor(tmp_path, monkeypatch, binary_receipt):
    svc = _svc(tmp_path, monkeypatch)
    _daemon(svc, binary_receipt, DAEMON_A)
    _serve(monkeypatch, [_web("6" * 64, "stable", DAEMON_A)])
    assert svc.update("meshtastic-web", apply=True, source="stable").ok
    assert "unproven" not in wc.status(svc)
    _daemon(svc, binary_receipt, DAEMON_B)                          # meshtasticd replaced
    assert "unproven for this meshtasticd (bbbbbbbbb)" in wc.status(svc)
    assert any("unproven" in d for d in svc.doctor().details)
    assert any("unproven" in d for d in svc.status("meshtastic").details)


def test_the_daemon_install_re_pairs_the_kept_selector_in_the_same_run(tmp_path, monkeypatch, binary_receipt):
    svc = _svc(tmp_path, monkeypatch)
    _daemon(svc, binary_receipt, DAEMON_A)
    _serve(monkeypatch, [_web("6" * 64, "stable", DAEMON_A)])
    assert svc.update("meshtastic-web", apply=True, source="stable").ok
    _daemon(svc, binary_receipt, DAEMON_B)
    _serve(monkeypatch, [_web("8" * 64, "stable", DAEMON_B), _web("6" * 64, "stable", DAEMON_A)])
    from lhpc.core.service_base import ActionResult
    res = wc.after_daemon(svc, ActionResult(True, "Installed 'meshtastic' from the published binary."))
    assert res.ok and any("web client" in d for d in res.details)
    prov = wc.read_provenance(svc._paths)
    assert (prov["selector"], prov["meshtasticd"], prov["web_sha256"]) == ("stable", DAEMON_B, "8" * 64)


def test_no_entry_for_the_new_daemon_keeps_the_client_named_unproven(tmp_path, monkeypatch, binary_receipt):
    svc = _svc(tmp_path, monkeypatch)
    _daemon(svc, binary_receipt, DAEMON_A)
    _serve(monkeypatch, [_web("6" * 64, "stable", DAEMON_A)])
    assert svc.update("meshtastic-web", apply=True, source="stable").ok
    _daemon(svc, binary_receipt, DAEMON_B)
    from lhpc.core.service_base import ActionResult
    res = wc.after_daemon(svc, ActionResult(True, "Installed 'meshtastic' from the published binary."))
    assert res.ok and any("[unproven]" in d for d in res.details)
    assert wc.read_provenance(svc._paths)["web_sha256"] == "6" * 64   # the installed client stays
    assert (tmp_path / wc.ROOT_REL / "web" / "index.html").is_file()


# ---- the migration of a saved root -----------------------------------------------------------

def _rendered_root(svc) -> str:
    svc.write_config_files("meshtastic", band="868")
    text = (svc._paths.runtime_root / "config/files/r2/meshtasticd.yaml").read_text()     # K4b: meshtastic@r2's own
    return next(ln.split(":", 1)[1].strip() for ln in text.splitlines()
                if ln.strip().startswith("RootPath:"))


@pytest.mark.parametrize("saved", ["{runtime}/build/tools/meshtasticd/web", "RENDERED", None])
def test_a_saved_old_root_serves_from_the_new_default(tmp_path, monkeypatch, saved):
    """Saved settings normally carry no `web_root` (None: the default renders at every start).
    A saved OLD managed root, literal or rendered, follows the move too — whichever way the box
    was upgraded, since the rule runs at every render."""
    from lhpc.core.config import save_stack_config
    svc = _svc(tmp_path, monkeypatch)
    if saved is not None:
        value = str(tmp_path / wc.OLD_ROOT_REL) if saved == "RENDERED" else saved
        save_stack_config(svc._paths, "meshtastic", {"file_web_root": value}, inst=stores_fixture.inst_of(svc, "meshtastic", "868"))
    assert _rendered_root(svc) == str(tmp_path / wc.ROOT_REL / "web")


def test_an_operators_own_root_is_kept(tmp_path, monkeypatch):
    from lhpc.core.config import save_stack_config
    svc = _svc(tmp_path, monkeypatch)
    save_stack_config(svc._paths, "meshtastic", {"file_web_root": "/srv/my-client"}, inst=stores_fixture.inst_of(svc, "meshtastic", "868"))
    assert _rendered_root(svc) == "/srv/my-client"


def test_status_says_not_served_when_an_operator_root_selects_another_directory(tmp_path, monkeypatch,
                                                                                binary_receipt):
    from lhpc.core.config import save_stack_config
    svc = _svc(tmp_path, monkeypatch)
    _daemon(svc, binary_receipt, DAEMON_A)
    _binary_client(svc, wc.pin(wc.component(svc))[0])
    assert "not served" not in wc.status(svc)
    save_stack_config(svc._paths, "meshtastic", {"file_web_root": "/srv/my-client"}, inst=stores_fixture.inst_of(svc, "meshtastic", "868"))
    svc.invalidate_snapshot()
    assert _rendered_root(svc) == "/srv/my-client"
    assert "not served: meshtasticd's RootPath is /srv/my-client" in wc.status(svc)
    save_stack_config(svc._paths, "meshtastic", {"file_web_root": str(tmp_path / wc.OLD_ROOT_REL)}, inst=stores_fixture.inst_of(svc, "meshtastic", "868"))
    svc.invalidate_snapshot()
    assert "not served" not in wc.status(svc)            # the old managed root follows the move


@pytest.mark.parametrize("where", ["rename", "provenance"])
def test_a_failed_swap_puts_the_previous_client_back(tmp_path, monkeypatch, binary_receipt, where):
    """At the rename, or after it (a sidecar write): the previous client, its record, its
    build-inputs sidecar and its marker are all back, so it still reads built."""
    import pathlib
    svc = _svc(tmp_path, monkeypatch)
    _daemon(svc, binary_receipt, DAEMON_A)
    _binary_client(svc, wc.pin(wc.component(svc))[0])
    comp = wc.component(svc)
    before = {p: p.read_text() for p in (tmp_path / wc.PROVENANCE_REL, svc.build_inputs_path(comp),
                                         tmp_path / comp.build_marker)}
    if where == "rename":
        real = pathlib.Path.rename

        def rename(self, target):
            if self.parts[-1] == "web" and "stage" in self.parts:
                raise OSError("disk full")
            return real(self, target)
        monkeypatch.setattr(pathlib.Path, "rename", rename)
    else:
        def write_provenance(paths, record):
            raise OSError("disk full")
        monkeypatch.setattr(wc, "write_provenance", write_provenance)
    _serve(monkeypatch, [_web("6" * 64, "stable", DAEMON_A)])
    res = svc.update("meshtastic-web", apply=True, source="stable")
    assert not res.ok and "disk full" in res.summary
    assert (tmp_path / wc.ROOT_REL / "web" / "index.html").read_text() == "pinned client"
    assert {p: p.read_text() for p in before} == before
    assert svc.is_built(comp)
    assert list((tmp_path / wc.ROOT_REL).glob(".web-*")) == []      # no leftover swap dir


@pytest.mark.skipif(__import__("os").geteuid() == 0, reason="root reads a mode-000 file")
def test_an_unreadable_sidecar_stops_the_swap_before_anything_moves(tmp_path, monkeypatch, binary_receipt):
    """An existing sidecar that cannot be read is not "absent": the swap never starts, so a later
    failure has nothing to roll back over it (a rollback would have deleted it)."""
    svc = _svc(tmp_path, monkeypatch)
    _daemon(svc, binary_receipt, DAEMON_A)
    _binary_client(svc, wc.pin(wc.component(svc))[0])
    comp = wc.component(svc)
    files = (tmp_path / wc.ROOT_REL / "web" / "index.html", tmp_path / wc.PROVENANCE_REL,
             svc.build_inputs_path(comp), tmp_path / comp.build_marker)
    before = {p: p.read_bytes() for p in files}
    monkeypatch.setattr(wc, "write_provenance", lambda paths, record: pytest.fail("the swap started"))
    _serve(monkeypatch, [_web("6" * 64, "stable", DAEMON_A)])
    (tmp_path / wc.PROVENANCE_REL).chmod(0)
    try:
        res = svc.update("meshtastic-web", apply=True, source="stable")
    finally:
        (tmp_path / wc.PROVENANCE_REL).chmod(0o644)
    assert not res.ok and "Permission denied" in res.summary
    assert {p: p.read_bytes() for p in files} == before
    assert list((tmp_path / wc.ROOT_REL).glob(".web-*")) == []


def test_the_web_install_nests_inside_the_auto_install_boundary(tmp_path, monkeypatch, binary_receipt):
    """Auto-install calls `binary_install(locked=True)` with its boundary held (admission,
    exclusive config stability, the source guard); the web client's build then runs inside it.
    The re-entrant guards must let it through, not block on the run's own locks."""
    from lhpc.core.probes.backends import CommandResult
    from lhpc.core.service_base import ActionResult

    class _FetchSucceeds(dict):                     # only the web fetch step is faked
        def get(self, argv, default=None):
            ok = len(argv) > 1 and argv[1].endswith("/" + wc.SCRIPT)
            return CommandResult(0, "", "") if ok else default
    monkeypatch.setattr(ControllerService, "binary_target", lambda self: "aarch64-trixie")
    svc = ControllerService(system=FakeSystem(commands=_FetchSucceeds()).system,
                            paths=Paths(runtime_root=tmp_path))
    _daemon(svc, binary_receipt, DAEMON_A)
    srcs = sorted({c.source.path for c in svc.stack("meshtastic").components if c.source})
    with (svc._admission_guard("auto-install"), svc._config_stable(exclusive=True),
          svc._source_operation_guard(srcs, op="auto-install")):
        res = wc.after_daemon(svc, ActionResult(True, "Installed 'meshtastic' from the published binary."))
    assert res.ok, (res.summary, res.details)
    assert any("build meshtastic-web" in d for d in res.details)
    assert wc.read_provenance(svc._paths).get("meshtasticd") == DAEMON_A
