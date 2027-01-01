"""Mandatory system dependencies block Install; optional ones only warn — uniformly across the
service classifier, the CLI, the web confirm page, and auto-install (plan preflight + mid-run gate +
the /auto-install page). Deterministic: FakeSystem drives `check_file` presence via `exists`; the one
`cmd` dep (kiss `socat`) is driven by patching `shutil.which`.

Fixtures of note:
- `chat` main component (`loraham-chat`, NOT optional) requires the ncurses header (`check_file`) →
  a MANDATORY dep, absent under a bare FakeSystem → block.
- `kiss` optional component (`loraham-kiss-serial`, optional=true) requires `socat` (`cmd`) → an
  OPTIONAL dep → warn.
"""

import html
import itertools
import json
import os
import re
import shutil
from pathlib import Path

import pytest

from lhpc.core import jobresult, jobs, procident, radios, source_registry
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService, ActionResult
from lhpc.adapters.web.app import create_app
from lhpc.adapters.cli import main as cli


def _svc(tmp_path, paths=(), groups=("spi", "gpio"), manifest=None):
    fake = FakeSystem(effective_group_names=frozenset(groups), configured_group_names=frozenset(groups),
                      paths=set(paths))
    return ControllerService(manifest_path=manifest, system=fake.system, paths=Paths(runtime_root=tmp_path))


@pytest.fixture
def _socat_absent(monkeypatch):
    real = shutil.which
    monkeypatch.setattr(shutil, "which", lambda n, *a, **k: None if n == "socat" else real(n, *a, **k))


# --- service classifier ---------------------------------------------------------------------------

def test_mandatory_dep_of_nonoptional_component_blocks(tmp_path):
    gate = _svc(tmp_path).install_dep_gate("chat")            # ncurses header absent
    assert gate["block"] and not gate["warn"]
    assert all(d["mandatory"] for d in gate["block"])
    assert any("ncurses" in (d["what"] or "").lower() for d in gate["block"])


def test_optional_dep_of_optional_component_only_warns(tmp_path, _socat_absent):
    gate = _svc(tmp_path).install_dep_gate("kiss")           # socat missing, on the OPTIONAL PTY comp
    assert gate["warn"] and not gate["block"]
    assert all(not d["mandatory"] for d in gate["warn"])
    assert any("socat" in (d["what"] or "").lower() for d in gate["warn"])


def test_runtime_group_capability_is_excluded_from_the_gate(tmp_path, monkeypatch):
    # Build headers, commands + spidev present so only the spi/gpio GROUP capability is unmet; group caps gate
    # start, not install -> they appear in neither block nor warn. (meshtasticd itself is a managed
    # build now, so its presence is not an apt dependency at all.)
    monkeypatch.setattr(shutil, "which", lambda n, *a, **k: f"/usr/bin/{n}")
    svc = _svc(tmp_path, paths=("/usr/include/yaml-cpp/yaml.h", "/usr/include/jsoncpp/json/json.h", "/dev/spidev0.0"),
               groups=())
    gate = svc.install_dep_gate("meshtastic")
    assert gate["block"] == [] and gate["warn"] == []
    assert any(d["runtime"] for d in svc.system_deps("meshtastic"))   # the group cap still surfaces


def test_system_deps_carry_mandatory_flag(tmp_path):
    deps = _svc(tmp_path).system_deps("chat")
    assert deps and all("mandatory" in d for d in deps)
    assert all(d["mandatory"] for d in deps)                  # chat's only comp is non-optional


# --- CLI -----------------------------------------------------------------------------------------

def _patch_gate(monkeypatch, mapping):
    monkeypatch.setattr(ControllerService, "install_dep_gate",
                        lambda self, t, source="": mapping.get(t, {"block": [], "warn": []}))


@pytest.mark.contract
def test_cli_install_refuses_on_mandatory_and_never_installs(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path / "rt"))
    cli.main(["bootstrap", "--yes"]); capsys.readouterr()
    _patch_gate(monkeypatch, {"chat": {"block": [{"what": "ncurses.h", "mandatory": True,
                                                  "install": "sudo apt install -y libncurses-dev"}],
                                       "warn": []}})
    ran = []
    monkeypatch.setattr(ControllerService, "install",
                        lambda self, *a, **k: ran.append(1) or ActionResult(True, "x"))
    rc = cli.main(["install", "chat"])
    out = capsys.readouterr().out
    assert rc == 1 and not ran                                # refused BEFORE install ran
    assert "Refusing to install 'chat'" in out and "libncurses-dev" in out


_MT = {"meshtastic"}


@pytest.mark.parametrize("argv, lanes, installed, gated", [
    (["meshtastic", "--source", "dev"], {}, _MT, True), (["meshtastic", "--source", "binary"], {}, _MT, False),
    (["meshtastic"], {}, _MT, True),                    # its installed source lane (stack_lane "")
    (["meshtastic"], {"meshtastic": "binary"}, _MT, False),     # binary-installed: a download
    ([], {}, _MT, True),                                # a bare update: every installed stack it updates from source
    ([], {}, {"chat"}, False),                          # bare: a stack never installed is not updated, so not gated
    ([], {"meshtastic": "binary"}, _MT, False),         # bare: each stack by its own lane, here a download
], ids=["source-dev", "source-binary", "source-lane", "binary-lane", "bare", "bare-not-installed", "bare-binary-lane"])
def test_cli_update_from_source_refuses_on_mandatory_and_never_updates(tmp_path, monkeypatch, capsys, argv, lanes,
                                                                        installed, gated):
    # An update that builds from source takes install's gate first; the binary lane downloads and is not gated.
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path / "rt"))
    cli.main(["bootstrap", "--yes"]); capsys.readouterr()
    _patch_gate(monkeypatch, {"meshtastic": {"block": [{"what": "jsoncpp headers", "mandatory": True,
                                                        "install": "sudo apt install -y libjsoncpp-dev"}],
                                             "warn": []}})
    monkeypatch.setattr(ControllerService, "stack_lane", lambda self, t: lanes.get(t, ""))
    monkeypatch.setattr(ControllerService, "is_installed", lambda self, t: t in installed)
    ran = []
    monkeypatch.setattr(ControllerService, "update",
                        lambda self, *a, **k: ran.append(k.get("source")) or ActionResult(True, "x"))
    rc = cli.main(["update", *argv, "--yes"])
    out = capsys.readouterr().out
    if gated:
        assert rc == 1 and ran == [], out                                     # refused BEFORE the update ran
        assert "  meshtastic: jsoncpp headers" in out.splitlines() and "Refusing to update" in out, out
        assert "  sudo apt install -y libjsoncpp-dev" in out.splitlines(), out
    else:
        assert rc == 0 and ran and "Refusing" not in out, out


def test_cli_install_warns_on_optional_but_proceeds(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path / "rt"))
    cli.main(["bootstrap", "--yes"]); capsys.readouterr()
    _patch_gate(monkeypatch, {"kiss": {"block": [],
                                       "warn": [{"what": "socat", "mandatory": False,
                                                 "install": "sudo apt install -y socat"}]}})
    rc = cli.main(["install", "kiss", "--check"])             # --check -> dry-run, no real work
    out = capsys.readouterr().out
    assert rc == 0
    assert "WARN" in out and "socat" in out


# --- web per-stack confirm page ------------------------------------------------------------------

def _real_app(tmp_path, paths=(), manifest=None):
    svc_holder = {}
    def factory():
        svc = _svc(tmp_path, paths=paths, manifest=manifest)
        svc_holder["svc"] = svc
        return svc
    app = create_app(service_factory=factory)
    app.config["SESSION_COOKIE_SECURE"] = False
    return app.test_client()


def _csrf(c, path="/stacks"):
    return c.get(path).get_data(as_text=True).split('name="_csrf" value="')[1].split('"')[0]


@pytest.mark.contract
def test_confirm_page_blocks_apply_on_mandatory(tmp_path):
    c = _real_app(tmp_path)
    cf = c.post("/action", data={"_csrf": _csrf(c), "op": "install",
                                 "target": "chat"}).get_data(as_text=True)
    assert "Missing system dependencies" in cf                # depnote-bad mandatory block
    assert 'name="confirmed" value="yes"' not in cf          # Apply form suppressed


@pytest.mark.contract
def test_confirm_page_warns_but_allows_apply_on_optional(tmp_path, _socat_absent):
    c = _real_app(tmp_path)
    cf = c.post("/action", data={"_csrf": _csrf(c), "op": "install",
                                 "target": "kiss"}).get_data(as_text=True)
    assert "Optional dependencies not installed" in cf and "socat" in cf
    assert "Missing system dependencies" not in cf           # NOT a hard block
    assert 'name="confirmed" value="yes"' in cf              # Apply form still present


def test_confirm_page_labels_a_gui_only_warning_as_opt_in(tmp_path):
    """A warn list that is ENTIRELY GUI-only says so — a headless operator must not be told an
    opt-in toolkit is a plain "optional dependency" they ought to install."""
    # Voice's CORE headers are present, GTK is not -> the warn list is purely GUI and there is no
    # mandatory block, which is exactly the headless case this wording exists for.
    c = _real_app(tmp_path, paths=("/usr/include/codec2/codec2.h",
                                   "/usr/include/alsa/asoundlib.h",
                                   "/usr/include/ncurses.h"))
    cf = c.post("/action", data={"_csrf": _csrf(c), "op": "install",
                                 "target": "voice"}).get_data(as_text=True)
    assert "GUI-only dependencies not installed (opt-in: --with-gui)" in cf
    assert "Optional dependencies not installed" not in cf
    assert 'name="confirmed" value="yes"' in cf                # still allowed to proceed


# --- auto-install -----------------------------------------------------------------------------------

def test_auto_install_plan_preflight_lists_blocked_and_advises_abort(tmp_path):
    r = _svc(tmp_path).auto_install(apply=False)              # bare FakeSystem -> header deps missing
    assert r.ok
    assert any(d.startswith("  [blocked] chat:") for d in r.details)    # rule-10: a sentence's opening; the result carries no typed field
    assert any("will be SKIPPED" in d for d in r.details)


def test_auto_install_page_shows_skip_warning_without_disabling_start(tmp_path, monkeypatch):
    # Isolate the dep card from the auto-install-state gate so the Start button's only possible disabler
    # would be a dep-based one — which we deliberately do NOT add.
    monkeypatch.setattr(ControllerService, "_auto_install_gate", lambda self: "")
    c = _real_app(tmp_path)
    body = c.get("/auto-install").get_data(as_text=True)
    assert "will be SKIPPED" in body and "chat" in body      # mandatory-missing stack listed
    assert '<button type="submit" disabled>' not in body     # dep block does NOT disable Start


def test_auto_install_preflight_helper_classifies_block_vs_warn(tmp_path, _socat_absent):
    pf = _svc(tmp_path).auto_install_dep_preflight()
    assert any(s["stack"] == "chat" for s in pf["block"])     # ncurses -> block
    assert any(s["stack"] == "kiss" for s in pf["warn"])      # socat -> warn only


def test_preflight_skips_rows_that_install_as_a_binary(tmp_path, monkeypatch):
    """Build dependencies do not gate a download, so a binary-channel row must not be announced as
    "will be SKIPPED" — the run would never skip it (same channel-before-dep-gate rule the driver
    and the confirm page follow)."""
    svc = _svc(tmp_path)
    monkeypatch.setattr(ControllerService, "default_channel",
                        lambda self, sid: self.BINARY_CHANNEL if sid == "chat" else "dev")
    pf = svc.auto_install_dep_preflight()
    assert not any(s["stack"] == "chat" for s in pf["block"])       # binary row -> not gated
    pf_src = svc.auto_install_dep_preflight(source="pinned")        # explicit source run
    assert any(s["stack"] == "chat" for s in pf_src["block"])       # gated again


@pytest.mark.needs_session
def test_auto_install_gate_blocks_before_any_source_work(tmp_path, monkeypatch):
    # Stub freeze/adopt/build/test so the run reaches the per-stack loop fast — but leave the REAL
    # dep gate in place. `chat` has sources AND a mandatory dep missing (ncurses header) -> it must
    # be BLOCKED by the early gate, before its source phase is ever entered.
    # (meshtastic is no longer usable here: it declares no source, so it is outside the
    # install/build/test scope entirely — its deps surface on the Dependencies page instead.)
    from lhpc.core.install import Installer, PlanAction
    monkeypatch.setattr(ControllerService, "_frozen_ref",
                        lambda self, comp, source: (("f" * 40, "frozen: stub"), ""))
    monkeypatch.setattr(Installer, "adopt_source",
                        lambda self, comp, force=False, source="pinned", pinned_expected=None,
                        locked=False: PlanAction("adopt", "", f"adopt {comp.id}",
                                                 status="done", detail="ok"))
    monkeypatch.setattr(ControllerService, "build",
                        lambda self, t, apply=False, auto_install_ctx=None, **k: ActionResult(True, "built"))
    monkeypatch.setattr(ControllerService, "test",
                        lambda self, t, tx=False, apply=False, auto_install_ctx=None, **k:
                        ActionResult(True, "tested"))
    lines = []
    assert not _svc(tmp_path).auto_install(apply=True, tests=True, emit=lines.append).ok
    joined = "\n".join(lines)
    assert "==== chat: BLOCKED (missing mandatory system deps" in joined
    assert "==== chat: sources ====" not in joined            # never reached the source phase


def test_radiolib_build_deps_warn_on_a_fresh_image(tmp_path):
    # Field-verified (Trixie lite): cmake, the lgpio dev header, and the C++ toolchain are absent and the
    # RadioLib/daemon build fails on them. They are build-only deps of the OPTIONAL radiolib component, so
    # the daemon's install gate WARNS (never blocks source install) with the exact operator commands —
    # closing the "pre-check stayed green" gap.
    gate = _svc(tmp_path).install_dep_gate("daemon")           # bare FakeSystem -> the build deps absent
    warn = {d["install"] for d in gate["warn"]}
    assert "sudo apt install -y cmake" in warn
    assert "sudo apt install -y liblgpio-dev" in warn
    assert "sudo apt install -y build-essential" in warn
    assert all(not d["mandatory"] for d in gate["warn"])       # build deps of an optional comp -> warn


def test_meshcom_declares_its_build_system_deps(tmp_path):
    # The genuine apt deps a fresh Trixie lite lacks BLOCK install with copyable commands: the bridge's
    # OpenSSL build header (libssl-dev) and the qemu-xtensa networking lib (libslirp0). The Espressif
    # qemu binary AND PlatformIO are MANAGED (provisioned into the runtime root by `lhpc build`), so they
    # are NOT install-gate blockers — no $HOME qemu copybox, no pipx.
    installs = [d["install"] for d in _svc(tmp_path).install_dep_gate("meshcom")["block"]]
    assert "sudo apt install -y libssl-dev" in installs, installs
    assert "sudo apt install -y libslirp0" in installs, installs
    assert not any("espressif/qemu/releases" in (i or "") for i in installs), installs   # qemu is managed
    assert not any("pipx install platformio" in (i or "") for i in installs), installs   # pio is managed


def test_managed_tools_never_block_install_but_still_gate_start(tmp_path, monkeypatch):
    # A managed (provisioned=true) tool is EXCLUDED from the install gate — it does not exist until
    # `lhpc build` — yet it remains a START pre-check (missing_requirements), satisfied by the in-root
    # artifact OR the PATH `cmd` override.
    real = shutil.which
    monkeypatch.setattr(shutil, "which",
                        lambda n, *a, **k: None if n in ("qemu-system-xtensa", "pio") else real(n, *a, **k))
    svc = _svc(tmp_path)
    # NOT in the install block (neither on PATH nor in-root, but provisioned) — no managed tool blocks.
    block = svc.install_dep_gate("meshcom")["block"]
    assert not any(d.get("provisioned") for d in block), block
    assert not any("espressif/qemu/releases" in (d["install"] or "") for d in block), block
    # ...but STILL a start pre-check: missing_requirements flags them when absent everywhere.
    comp = next(c for s in svc.stacks() for c in s.components if c.id == "meshcom-qemu")
    missing_cmds = {r.cmd for r in svc._lifecycle().missing_requirements(comp)}
    assert {"qemu-system-xtensa", "pio"} <= missing_cmds
    # qemu-system-xtensa on PATH (operator override) -> satisfied at start.
    monkeypatch.setattr(shutil, "which",
                        lambda n, *a, **k: "/usr/local/bin/qemu-system-xtensa"
                        if n == "qemu-system-xtensa" else (None if n == "pio" else real(n, *a, **k)))
    missing_cmds = {r.cmd for r in svc._lifecycle().missing_requirements(comp)}
    assert "qemu-system-xtensa" not in missing_cmds and "pio" in missing_cmds


def test_managed_qemu_satisfied_by_in_root_artifact(tmp_path, monkeypatch):
    # The in-root binary (a {runtime}-substituted check_file) satisfies the qemu start pre-check.
    # No qemu on the host PATH, so only the in-root artifact can satisfy it.
    import os
    real = shutil.which
    monkeypatch.setattr(shutil, "which",
                        lambda n, *a, **k: None if n == "qemu-system-xtensa" else real(n, *a, **k))
    qpath = os.path.join(str(tmp_path),
                         "build/tool-cache/qemu-xtensa/esp_develop_9.2.2_20261109_cache_iommu/qemu/bin/qemu-system-xtensa")

    def missing(paths):
        svc = ControllerService(system=FakeSystem(paths=paths).system, paths=Paths(runtime_root=tmp_path))
        comp = next(c for s in svc.stacks() for c in s.components if c.id == "meshcom-qemu")
        return {r.cmd for r in svc._lifecycle().missing_requirements(comp)}

    assert "qemu-system-xtensa" in missing(set())   # the same box without the artifact
    assert "qemu-system-xtensa" not in missing({qpath})


# --- lane-keyed requirements (`sources`) ---------------------------------------------------------------

_LANES = json.loads((Path(__file__).resolve().parent.parent / "data" / "require_lanes.json").read_text())


def _lane_box(tmp_path, monkeypatch, stack, lane, paths=(), absent_cmds=None, manifest=None):
    """A box whose every source of `stack` is recorded on `lane` (the lane each requirement is judged on). Default:
    every census row missing — headers and library files absent (bare FakeSystem `exists`), every command absent
    (`shutil.which`); no radio in the hardware list (its tests opt out of the baseline LoRaHAM pair, both SPI
    radios, with `no_default_hardware`), so the backend default is "daemon" and no backend=spi row enters the gate;
    no local gpsd."""
    monkeypatch.setattr(shutil, "which", lambda n, *a, **k: None if absent_cmds is None or n in absent_cmds
                        else "/usr/bin/" + n)
    svc = _svc(tmp_path, paths=paths, manifest=manifest)
    assert radios.load(svc._paths).radios == ()           # no SPI radio: the backend default stays "daemon"
    by_path = {}
    for c in svc.stack(stack).components if lane else ():         # lane None: a fresh box, no record (reads "pinned")
        if c.source:
            by_path.setdefault(c.source.path, []).append(c.id)
    for path, comps in by_path.items():
        assert source_registry.write_record(svc._paths, source_registry.RegistryRecord(
            path, "", lane, "", 1.0, "", tuple(comps)))
        assert source_registry.recorded_selector(svc._paths, path) == lane     # the record reads back (no fallback)
    svc.invalidate_snapshot()
    return svc


@pytest.mark.no_default_hardware
@pytest.mark.parametrize("stack, lane", [(s, lane) for s, by in _LANES["install_gate"].items() for lane in by])
def test_install_gate_holds_each_requirement_on_its_lanes(tmp_path, monkeypatch, stack, lane):
    """Every manifest requirement x every source lane: the gate's whole block and warn lists, each entry whole, equal
    the literal (tests/data/require_lanes.json `install_gate`, computed once from the manifest's `sources` by the
    gate's own rules: first declaration per install key, gui = every declaration gui, mandatory = some non-gui
    declaration in a non-optional component). A requirement dropped from, or added to, a lane changes a cell."""
    gate = _lane_box(tmp_path, monkeypatch, stack, lane).install_dep_gate(stack)
    assert gate == _LANES["install_gate"][stack][lane]


@pytest.mark.no_default_hardware
@pytest.mark.parametrize("stack", list(_LANES["install_gate"]))
def test_manual_needs_the_packages_of_known_working(tmp_path, monkeypatch, stack):
    """A pin is built like the manifest's: a forgotten lane word would leave out every build package."""
    gate = _lane_box(tmp_path, monkeypatch, stack, "manual").install_dep_gate(stack)
    assert gate == _LANES["install_gate"][stack]["pinned"]


@pytest.mark.no_default_hardware
@pytest.mark.parametrize("lane, blocked", [
    ("pinned", ["sudo apt install -y ca-certificates curl", "sudo apt install -y libjsoncpp-dev"]),
    ("stable", ["sudo apt install -y ca-certificates curl", "sudo apt install -y libjsoncpp-dev"]),
    ("dev", ["sudo apt install -y ca-certificates curl", "sudo apt install -y libjsoncpp-dev"]),
])
def test_meshtastic_install_gate_asks_jsoncpp_only_on_its_lanes(tmp_path, monkeypatch, lane, blocked):
    # Every source lane asks for jsoncpp: develop (the pin's branch, and dev) builds against the system jsoncpp, stable
    # installs upstream's newest release; a binary install is not gated. The yaml-cpp set is present, so only curl,
    # jsoncpp and zstd can be missing. zstd unpacks the web client, a part that Meshtastic runs without: a warning.
    svc = _lane_box(tmp_path, monkeypatch, "meshtastic", lane, paths=("/usr/include/yaml-cpp/yaml.h",),
                    absent_cmds={"curl", "zstd"})
    gate = svc.install_dep_gate("meshtastic")
    assert [d["install"] for d in gate["block"]] == blocked
    assert [d["install"] for d in gate["warn"]] == ["sudo apt install -y zstd"]


def test_install_gate_holds_a_lane_keyed_row_of_a_component_without_a_source(tmp_path):
    # A component with no source has no lane to judge on (its source reads ""): its lane-keyed row holds (fail-safe,
    # the gate blocks). The twin on an install source outside the row's lanes leaves it out (the row is lane-keyed).
    mf = tmp_path / "manifest.toml"
    mf.write_text('''[[stack]]
id = "syn"
name = "Syn"
summary = "s"
main = "c"
[[stack.component]]
id = "c"
name = "C"
kind = "service"
purpose = "p"
readiness = "process"
run_argv = ["./c"]
  [[stack.component.require]]
  check_file = "/usr/include/syn.h"
  sources = ["stable", "dev"]
  install = "sudo apt install -y libsyn-dev"
  note = "syn headers"
''')
    svc = ControllerService(manifest_path=mf, system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    assert svc.stack("syn").components[0].source is None
    assert [d["install"] for d in svc.install_dep_gate("syn")["block"]] == ["sudo apt install -y libsyn-dev"]
    assert svc.install_dep_gate("syn", source="pinned") == {"block": [], "warn": []}


# --- each lane site passes its own lane (S1-S10: the twin call on the same box differs only in the lane) ---------
# On the lane-split manifest (conftest lane_split_manifest: jsoncpp on stable + dev only), so the lanes' rows differ.

_CURL, _JSONCPP = "sudo apt install -y ca-certificates curl", "sudo apt install -y libjsoncpp-dev"
_YAML = ("/usr/include/yaml-cpp/yaml.h",)


def _mesh_cli(tmp_path, monkeypatch, lane, manifest):
    """The CLI on a box with meshtastic recorded on `lane` (None = fresh), only curl and the jsoncpp header absent: the
    REAL gate runs; install and update only record the source they were called with."""
    svc = _lane_box(tmp_path, monkeypatch, "meshtastic", lane, paths=_YAML, absent_cmds={"curl"}, manifest=manifest)
    monkeypatch.setattr(cli, "ControllerService", lambda *a, **k: svc)
    ran = []
    for name in ("install", "update"):
        monkeypatch.setattr(ControllerService, name,
                            lambda self, *a, **k: ran.append(k.get("source")) or ActionResult(True, "x"))
    return svc, ran


def _retry_cmds(out):
    """The CLI gate's copyable commands under "Install them, then retry:", whole and in order."""
    lines = out.splitlines()
    tail = lines[lines.index("Install them, then retry:") + 1:]
    return [ln.strip() for ln in itertools.takewhile(lambda ln: ln.startswith("  "), tail)]


@pytest.mark.no_default_hardware
@pytest.mark.parametrize("check", [True, False], ids=["check", "apply"])
def test_cli_install_gates_on_the_source_it_installs_from(tmp_path, monkeypatch, capsys, check, lane_split_manifest):
    # A dev-recorded box installing `--source pinned` is judged on pinned (no jsoncpp), not on its recorded lane.
    _, ran = _mesh_cli(tmp_path, monkeypatch, "dev", lane_split_manifest)
    rc = cli.main(["install", "meshtastic", "--source", "pinned", *(["--check"] if check else [])])
    out = capsys.readouterr().out
    assert rc == 1 and _retry_cmds(out) == [_CURL], out
    assert ran == (["pinned"] if check else []), ran          # --check renders the plan; apply never installs


@pytest.mark.no_default_hardware
def test_cli_web_install_gates_on_the_source_it_installs_from(tmp_path, monkeypatch, capsys, lane_split_manifest):
    # The web job's CLI path (--web-result): the same refusal, judged on the requested lane.
    svc, ran = _mesh_cli(tmp_path, monkeypatch, "dev", lane_split_manifest)
    aid, web = "c" * 32, "install-meshtastic.log"
    assert jobs.write_job_marker(svc._paths, web, os.getpid(), "meshtastic", "install",
                                 ident=procident.proc_identity(os.getpid()), attempt_id=aid)
    assert jobresult.reserve(svc._paths, web, aid, "install", "meshtastic", "meshtastic", [])
    monkeypatch.setenv("LHPC_WEBJOB_GATE_TIMEOUT_S", "0.5")
    rc = cli.main(["install", "meshtastic", "--yes", "--source", "pinned", "--web-result", web, "--attempt-id", aid])
    out = capsys.readouterr().out
    assert rc == 1 and ran == [] and _retry_cmds(out) == [_CURL], out


@pytest.mark.no_default_hardware
def test_cli_update_gates_on_the_source_it_updates_from(tmp_path, monkeypatch, capsys, lane_split_manifest):
    # A pinned-recorded box updating `--source dev` is judged on dev (jsoncpp too), not on its recorded lane.
    _, ran = _mesh_cli(tmp_path, monkeypatch, "pinned", lane_split_manifest)
    rc = cli.main(["update", "meshtastic", "--source", "dev", "--yes"])
    out = capsys.readouterr().out
    assert rc == 1 and ran == [] and _retry_cmds(out) == [_CURL, _JSONCPP], out


def _fresh_mesh(monkeypatch):
    """A fresh box (no source record: the recorded lane reads "pinned"): only curl and the jsoncpp header absent."""
    monkeypatch.setattr(shutil, "which", lambda n, *a, **k: None if n == "curl" else "/usr/bin/" + n)


@pytest.mark.no_default_hardware
def test_web_install_confirm_and_apply_gate_on_the_chosen_source(tmp_path, monkeypatch, lane_split_manifest):
    # The confirm page lists, and the apply POST refuses on, the rows of the source the operator chose (dev).
    _fresh_mesh(monkeypatch)
    spawned = []
    monkeypatch.setattr(ControllerService, "spawn_web_job", lambda self, *a, **k: spawned.append(1))
    c = _real_app(tmp_path, paths=_YAML, manifest=lane_split_manifest)
    form = {"_csrf": _csrf(c), "op": "install", "target": "meshtastic", "source": "dev"}
    page = c.post("/action", data=form).get_data(as_text=True)
    assert [html.unescape(t) for t in re.findall(r'<pre class="next" id="dep-\d+">(.*?)</pre>', page)] == \
        [_CURL, _JSONCPP], page
    page = c.post("/action", data={**form, "confirmed": "yes"}, follow_redirects=True).get_data(as_text=True)
    refusal = re.findall(r"System dependencies missing — install them first: ([^<]*)<", page)
    assert [html.unescape(t) for t in refusal] == [f"{_CURL}; {_JSONCPP}"] and spawned == [], page


@pytest.mark.no_default_hardware
def test_auto_install_preflight_and_plan_gate_on_the_run_source(tmp_path, monkeypatch, lane_split_manifest):
    # An auto-install run on dev: the page's preflight and the plan's [blocked] line judge meshtastic on dev.
    _fresh_mesh(monkeypatch)
    svc = _svc(tmp_path, paths=_YAML, manifest=lane_split_manifest)
    pf = svc.auto_install_dep_preflight(source="dev")
    assert [[d["install"] for d in s["deps"]] for s in pf["block"] if s["stack"] == "meshtastic"] == \
        [[_CURL, _JSONCPP]], pf
    details = svc.auto_install(source="dev", apply=False).details
    assert [d for d in details if d.startswith("  [blocked] meshtastic:")] == \
        [f"  [blocked] meshtastic: missing mandatory deps — run: {_CURL}; {_JSONCPP}"], details


@pytest.mark.no_default_hardware
@pytest.mark.needs_session
def test_auto_install_per_stack_gate_blocks_on_the_selected_version(tmp_path, monkeypatch, lane_split_manifest):
    # A run whose selection puts meshtastic on dev (its daemon dependency on pinned) blocks it on dev's rows before
    # any source work (the run-wide source stays pinned; the per-stack version decides). Source work is stubbed, the
    # REAL gate stays.
    from lhpc.core.install import Installer, PlanAction
    monkeypatch.setattr(ControllerService, "_frozen_ref",
                        lambda self, comp, source: (("f" * 40, "frozen: stub"), ""))
    monkeypatch.setattr(Installer, "adopt_source",
                        lambda self, comp, force=False, source="pinned", pinned_expected=None,
                        locked=False: PlanAction("adopt", "", f"adopt {comp.id}", status="done", detail="ok"))
    monkeypatch.setattr(ControllerService, "build",
                        lambda self, t, apply=False, auto_install_ctx=None, **k: ActionResult(True, "built"))
    monkeypatch.setattr(ControllerService, "test",
                        lambda self, t, tx=False, apply=False, auto_install_ctx=None, **k: ActionResult(True, "tested"))
    _fresh_mesh(monkeypatch)
    svc, lines = _svc(tmp_path, paths=_YAML, manifest=lane_split_manifest), []
    pick = {"daemon": "pinned", "meshtastic": "dev"}
    sel = {st.id: {"install": st.id in pick, "version": pick.get(st.id, "pinned"), "tests": False, "tx": False}
           for st, _ in svc._auto_install_scope()}
    res = svc.auto_install(apply=True, tests=True, emit=lines.append, selection=sel)
    assert [ln for ln in lines if ln.startswith("==== meshtastic:")] == \
        [f"==== meshtastic: BLOCKED (missing mandatory system deps — run: {_CURL}; {_JSONCPP}) ===="], (res.summary, res.details, lines)
