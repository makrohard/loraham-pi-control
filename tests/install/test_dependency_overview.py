"""Dependency aggregation + the Dependencies level (Apps › LoRaHAM Pi Control › Install › Dependencies) + a stack's
System dependencies + the Stacks-page banner.

Read-only page load (proven via a mutating-method guard), mandatory/optional/runtime classification,
and green/yellow banner colouring.
"""


from dataclasses import replace

import htmlq
import pytest
import radios_fixture

from lhpc.adapters.web.app import create_app
from lhpc.core import config as _cfg
from lhpc.core import instances
from lhpc.core.services import ControllerService
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.deps import DepItem
from lhpc.core.lifecycle import GROUP_MISSING_HINT, GROUP_RESTART_CMD, GROUP_RESTART_HINT, GUI_MISSING_HINT


_MUTATING = {"start", "stop", "build", "update", "test", "uninstall", "daemon_set"}

# The managed Meshtastic CLI venv (provisioned by `lhpc build meshtastic`), runtime-root-relative.
_MT_CLI = "build/tools/meshtastic-cli/.venv/bin/meshtastic"
# meshtasticd is BUILT from a pinned checkout now (not an apt binary), so the stack is "installed"
# only once its source is adopted, and its build headers are an ordinary system dep.
_MT_SRC = "src/meshtastic-firmware"
_MT_HDR, _MT_JSON = "/usr/include/yaml-cpp/yaml.h", "/usr/include/jsoncpp/json/json.h"


def _mt_ready(tmp_path):
    """Adopt the meshtastic source so the stack counts as installed; return its extra dep paths."""
    (tmp_path / _MT_SRC).mkdir(parents=True, exist_ok=True)
    return {_MT_HDR, _MT_JSON, "/dev/spidev0.0", str(tmp_path / _MT_CLI)}


class _Guard:
    """Fails the test if a page load calls a mutating service method."""
    def __init__(self, svc):
        self._s = svc

    def __getattr__(self, name):
        if name in _MUTATING:
            raise AssertionError(f"web invoked mutating method '{name}'")
        return getattr(self._s, name)


def _svc(tmp_path, groups=("spi", "gpio"), install=(), paths=()):
    fake = FakeSystem(effective_group_names=frozenset(groups), configured_group_names=frozenset(groups),
                      paths=set(paths) | {"/usr/bin/meshtasticd", "/dev/spidev0.0"})
    svc = ControllerService(system=fake.system, paths=Paths(runtime_root=tmp_path))
    for sid in install:                         # make a stack "installed" (its main source dir present)
        mc = svc.stack(sid).main_component
        if mc and mc.source:
            (tmp_path / mc.source.path).mkdir(parents=True, exist_ok=True)
    return svc


LEVEL = "/stacks/controller/menu/controller-system-deps"     # the Dependencies level's menu page


def _client(svc):
    app = create_app(service_factory=lambda: _Guard(svc))
    app.config["SESSION_COOKIE_SECURE"] = False
    return app.test_client()


def _mt_group_dep(overview):
    for sec in overview["sections"]:
        if sec.get("stack") == "meshtastic":
            for d in sec["deps"]:
                if d["runtime"]:
                    return d
    return None


# --- aggregation / classification -----------------------------------------------------------------

def test_group_capability_is_mandatory_runtime_and_unmet_without_groups(tmp_path):
    ov = _svc(tmp_path, groups=(), install=["meshtastic"]).dependency_overview()
    d = _mt_group_dep(ov)
    assert d is not None
    assert d["satisfied"] is False and d["mandatory"] is True and d["runtime"] is True
    assert d["install"] == "sudo usermod -aG spi,gpio $USER" and d["op"] is None
    assert ov["mandatory_missing"] >= 1


def test_group_capability_satisfied_when_in_groups(tmp_path):
    ov = _svc(tmp_path, groups=("spi", "gpio"), install=["meshtastic"]).dependency_overview()
    assert _mt_group_dep(ov)["satisfied"] is True


def test_uninstalled_stacks_are_not_listed(tmp_path):
    svc = _svc(tmp_path, install=[])                               # nothing installed
    ov = svc.dependency_overview()
    listed = {sec.get("stack") for sec in ov["sections"] if sec["kind"] == "stack"}
    # A stack that must be ADOPTED stays hidden until it is installed ...
    sourced = {s.id for s in svc.stacks()
               if s.main_component and s.main_component.source}
    assert not (listed & sourced)
    # A stack with NO source has nothing to adopt, so `is_installed` is trivially true and it is
    # listed from the start. graywolf is that shape: its material is an upstream .deb the operator
    # installs, so its dependency has to be visible without an install step. Every other stack is
    # sourced and stays hidden.
    unsourced = {s.id for s in svc.stacks()
                 if s.main_component and not s.main_component.source}
    assert listed == unsourced == {"graywolf"}


def test_nginx_is_an_optional_controller_dep(tmp_path):
    # controller_system_deps marks nginx required=False -> our overview must classify it optional.
    ov = _svc(tmp_path).dependency_overview()
    nginx = [d for sec in ov["sections"] if sec["kind"] == "controller"
             for d in sec["deps"] if "nginx" in d["label"]]
    assert nginx and nginx[0]["mandatory"] is False


def test_build_dependency_becomes_a_narrow_install_action(tmp_path):
    # daemon installed but its RadioLib build-dep checkout absent -> an lhpc-install ACTION (op/target).
    ov = _svc(tmp_path, install=["daemon"]).dependency_overview()
    actions = [d for sec in ov["sections"] for d in sec["deps"] if d["op"]]
    assert any(d["op"] == "install" and d["target"] == "daemon" and d["install"] == ""
               for d in actions)


# --- level -----------------------------------------------------------------------------------------

def test_dependencies_level_lists_installed_stack_with_grant_command(tmp_path):
    body = _client(_svc(tmp_path, groups=(), install=["meshtastic"])).get(LEVEL).get_data(as_text=True)
    assert "<summary>Dependencies</summary>" in body
    assert "grant it:" in body and "sudo usermod -aG spi,gpio $USER" in body   # runtime cap wording
    assert "Python venv dependencies" in body                                  # LHPC controller section


def test_pending_group_grant_shows_restart_command_not_seedocs(tmp_path):
    # A group grant CONFIGURED but not yet EFFECTIVE (restart pending) is a DISTINCT state: it flags
    # restart_pending, keeps the grant unsatisfied for gating but OUT of mandatory_missing, and offers a
    # copyable RESTART command (never another usermod, never the "see docs" fallback).
    fake = FakeSystem(effective_group_names=frozenset(),
                      configured_group_names=frozenset(("spi", "gpio")),
                      paths=_mt_ready(tmp_path))
    svc = ControllerService(system=fake.system, paths=Paths(runtime_root=tmp_path))
    # the fixture adopts the source and provides the build header + managed CLI, so the ONLY unmet
    # dep is the restart-pending group grant
    ov = svc.dependency_overview()
    d = _mt_group_dep(ov)
    assert d and d["runtime"] and not d["satisfied"]
    assert d["restart_pending"] is True and d["install"] == GROUP_RESTART_CMD    # copyable restart cmd
    assert d["detail"] == GROUP_RESTART_HINT and "missing" not in d["detail"]
    # summary: pending is NOT counted mandatory-missing; the page stays yellow via restart_pending.
    assert ov["restart_pending"] >= 1
    assert not any(sec.get("stack") == "meshtastic" and dd is d and dd["mandatory"] and not dd.get("restart_pending")
                   for sec in ov["sections"] for dd in sec["deps"])
    body = _client(svc).get(LEVEL).get_data(as_text=True)
    assert "restart pending" in body                       # badge + summary
    # the copyable restart command renders (Jinja HTML-escapes the quotes; copy.js copies textContent).
    assert "loginctl terminate-user" in body and "apply the grant:" in body
    assert "no automatic install command" not in body and "sudo usermod" not in body


def test_pending_only_page_is_not_all_satisfied_nor_mandatory_missing(tmp_path):
    # A page whose ONLY unmet dep is a restart-pending grant: header must read "restart pending" (yellow),
    # not "All dependencies satisfied" and not "mandatory dependencies missing".
    fake = FakeSystem(effective_group_names=frozenset(),
                      configured_group_names=frozenset(("spi", "gpio")),
                      paths=_mt_ready(tmp_path))
    svc = ControllerService(system=fake.system, paths=Paths(runtime_root=tmp_path))
    # the fixture adopts the source and provides the build header + managed CLI, so the ONLY unmet
    # dep is the restart-pending group grant
    ov = svc.dependency_overview()
    mt_mandatory_missing = sum(1 for sec in ov["sections"] if sec.get("stack") == "meshtastic"
                               for dd in sec["deps"]
                               if not dd["satisfied"] and dd["mandatory"] and not dd.get("restart_pending"))
    assert mt_mandatory_missing == 0 and ov["restart_pending"] >= 1
    body = _client(svc).get(LEVEL).get_data(as_text=True)
    assert "restart pending" in body and "All dependencies satisfied" not in body


def test_command_less_controller_dep_shows_its_note_not_seedocs(tmp_path, monkeypatch):
    # An un-installable-by-command controller dep (systemd on a non-systemd host: `apt install systemd`
    # is nonsense) shows its explanatory NOTE instead of "no automatic install command — see docs".
    # (systemctl exists on the test host, so craft the unmet noted dep rather than fake its absence.)
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    monkeypatch.setattr(ControllerService, "controller_system_deps",
                        lambda self: [{"title": "LHPC", "deps": [
                            {"what": "systemd (systemctl, loginctl)", "satisfied": False,
                             "required": False, "purpose": "managed --user service (managed-service mode)",
                             "install": "",
                             "note": "managed-service mode is unavailable on this host — no package "
                                     "can add systemd here."}]}])
    sysd = next(d for sec in svc.dependency_overview()["sections"] if sec["kind"] == "controller"
                for d in sec["deps"] if "systemd" in d["label"])
    assert not sysd["satisfied"] and sysd["install"] == "" and sysd["note"]
    body = _client(svc).get(LEVEL).get_data(as_text=True)
    assert "managed-service mode is unavailable" in body and "no automatic install command" not in body


def test_dependencies_level_renders_install_action_form(tmp_path):
    body = _client(_svc(tmp_path, install=["daemon"])).get(LEVEL).get_data(as_text=True)
    assert 'name="op" value="install"' in body and 'name="target" value="daemon"' in body


def test_dependencies_level_is_read_only(tmp_path):
    # _Guard raises if the GET path touches a mutating method.
    assert _client(_svc(tmp_path, install=["meshtastic"])).get(LEVEL).status_code == 200


# --- stacks banner ---------------------------------------------------------------------------------

def test_stacks_banner_yellow_when_mandatory_missing(tmp_path):
    body = _client(_svc(tmp_path, groups=(), install=["meshtastic"])).get("/stacks").get_data(as_text=True)
    assert "depnote depnote-warn" in body and f'href="{LEVEL}"' in body
    assert "mandatory" in body


def test_stacks_banner_green_when_only_optional_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(ControllerService, "dependency_overview",
                        lambda self: {"sections": [], "mandatory_missing": 0, "optional_missing": 2})
    body = _client(_svc(tmp_path)).get("/stacks").get_data(as_text=True)
    assert "depnote depnote-ok" in body and f'href="{LEVEL}"' in body
    assert "optional dependencies are missing" in body        # green banner text
    assert "mandatory dependenc" not in body                  # not the yellow variant


def test_stacks_no_banner_when_all_satisfied(tmp_path, monkeypatch):
    monkeypatch.setattr(ControllerService, "dependency_overview",
                        lambda self: {"sections": [], "mandatory_missing": 0, "optional_missing": 0})
    body = _client(_svc(tmp_path)).get("/stacks").get_data(as_text=True)
    # no dependency banner (neither colour); the Install row is there and the Dependency Overview card is gone
    assert "dependencies are missing" not in body and "dependency is missing" not in body
    assert 'id="controller-install"' in body and "Dependency Overview" not in body


def test_stacks_banner_yellow_when_restart_pending(tmp_path):
    # A restart-pending grant is excluded from mandatory_missing/optional_missing, so the /stacks banner
    # must have its OWN branch — else a pending-only state shows no proactive top-level signal.
    fake = FakeSystem(effective_group_names=frozenset(),                       # not yet effective
                      configured_group_names=frozenset(("spi", "gpio")),       # but granted
                      paths=_mt_ready(tmp_path))                          # CLI provisioned
    svc = ControllerService(system=fake.system, paths=Paths(runtime_root=tmp_path))
    # the fixture adopts the source and provides the build header + managed CLI
    body = _client(svc).get("/stacks").get_data(as_text=True)
    assert "depnote depnote-warn" in body and f'href="{LEVEL}"' in body   # proactive yellow banner
    assert "restart pending" in body
    assert "mandatory dependenc" not in body                                   # NOT counted mandatory-missing


def test_optional_dependency_note_is_dismissable_and_returns_when_it_grows(tmp_path):
    # On a headless box "GUI deps not installed" is EXPECTED and permanent, so the note must be
    # dismissable or it sits on the dashboard forever. But dismissing records the CURRENT
    # shortfall: a bigger one later is a different fact and must surface again.
    from lhpc.core.services import ControllerService
    from lhpc.core.paths import Paths
    svc = ControllerService(paths=Paths(runtime_root=tmp_path))
    (tmp_path / "state").mkdir(parents=True, exist_ok=True)
    small = {"optional_missing": 1, "gui_missing": 2}
    assert svc.dep_note_dismissed(small) is False          # nothing dismissed yet -> shown
    assert svc.dismiss_dep_note(small) is True
    assert svc.dep_note_dismissed(small) is True           # same shortfall -> stays hidden
    assert svc.dep_note_dismissed({"optional_missing": 2, "gui_missing": 2}) is False
    assert svc.dep_note_dismissed({"optional_missing": 1, "gui_missing": 3}) is False


# ---- one dependency source: a stack's section (the stack panel) and the overview read the same rows ----
_PC = "unsupported on x86_64 (needs SPI)"
_MT_JSON_LIB = "sudo apt install -y libjsoncpp-dev"
_SPI_REMEDY = "printf 'dtparam=spi=on\\ndtoverlay=spi0-0cs\\n' | sudo tee -a /boot/firmware/config.txt"
_MT_LIBS = ("sudo apt install -y libyaml-cpp-dev libuv1-dev libgpiod-dev libi2c-dev libusb-1.0-0-dev libulfius-dev "
            "libssl-dev libbluetooth-dev pkg-config")
_RNS = ("sudo apt install -y python3-libgpiod python3-spidev", "sudo apt install -y python3-spidev")


def _switch(sid):
    return f"; use the daemon backend: lhpc config {sid}@<rid> backend daemon"


def _arch_svc(tmp_path, arch, spi_only_meshtastic=False, monkeypatch=None):
    """r1 + r2 on a LoRaHAM board: Reticulum's r2 and Meshtastic's r1 run their direct-SPI backend; `arch` is the
    kernel's. `spi_only_meshtastic`: Meshtastic's backend param offers spi alone (no daemon backend)."""
    radios_fixture.write(tmp_path)
    radios_fixture.reticulum_backend(tmp_path, ["r2"])
    radios_fixture.reticulum_backend(tmp_path, ["r2"], "daemon", sid="meshtastic")
    svc = ControllerService(system=FakeSystem(files={"/proc/sys/kernel/arch": arch}).system,
                            paths=Paths(runtime_root=tmp_path))
    _cfg.save_hardware_setup(svc._paths, "loraham")
    svc._invalidate_config()
    if spi_only_meshtastic:
        st = svc.stack("meshtastic")
        spi_only = replace(st, components=tuple(
            replace(c, run_params=tuple(replace(p, choices=("spi",)) if p.name == instances.BACKEND else p
                                        for p in c.run_params)) for c in st.components))
        stack, stacks = svc.stack, svc.stacks
        monkeypatch.setattr(svc, "stack", lambda sid: spi_only if sid == "meshtastic" else stack(sid))
        monkeypatch.setattr(svc, "stacks", lambda: [spi_only if s.id == "meshtastic" else s for s in stacks()])
    return svc


def _section(svc, sid):
    section = getattr(svc, "dependency_section", None)
    assert callable(section), "no per-stack dependency section"
    return section(sid)


def _devices(rows):
    return [d for d in rows if "SPI device" in d["label"]]


@pytest.mark.parametrize("sid", ["meshtastic", "reticulum"])
def test_a_device_this_machine_cannot_have_carries_the_support_reason_and_no_command(tmp_path, sid):
    """intended: on a PC, a stack's SPI device row says why it cannot exist here (the support list's reason and the
    switch to the daemon backend), has no command and is not mandatory; a Pi's row has its remedy and no reason."""
    pc = _devices(_section(_arch_svc(tmp_path / "pc", "x86_64\n"), sid)["deps"])
    assert [(d.get("not_here"), d["install"], d["mandatory"]) for d in pc] == [(_PC + _switch(sid), "", False)]
    pi = _devices(_section(_arch_svc(tmp_path / "pi", "aarch64\n"), sid)["deps"])
    assert [(d.get("not_here"), d["install"], d["mandatory"]) for d in pi] == [("", _SPI_REMEDY, True)]


def test_a_stack_without_a_daemon_backend_has_the_reason_alone(tmp_path, monkeypatch):
    rows = _devices(_section(_arch_svc(tmp_path, "x86_64\n", True, monkeypatch), "meshtastic")["deps"])
    assert [d.get("not_here") for d in rows] == [_PC]                 # the reason, and no switch to name


def test_each_stack_row_names_the_component_that_needs_it(tmp_path):
    svc = _arch_svc(tmp_path, "aarch64\n")
    for s in svc.stacks():
        sec = _section(svc, s.id)
        own = {c.id for c in s.components}
        assert all(d.get("component") in own for d in sec["deps"] + sec.get("runtime", [])), s.id


def test_a_section_keeps_the_stacks_runtime_ordering(tmp_path):
    sec = _section(_arch_svc(tmp_path, "aarch64\n"), "chat")
    assert [(r["label"], r["component"], r["satisfied"]) for r in sec.get("runtime", ())] == [
        ("loraham-daemon must be running first", "loraham-chat", True)]


def test_the_overview_and_a_stacks_section_are_one_source(tmp_path):
    """Every installed stack's overview section is the stack's own section, row for row."""
    svc = _arch_svc(tmp_path, "x86_64\n")
    for s in svc.stacks():                                  # every stack counts as installed
        mc = s.main_component
        if mc and mc.source:
            (tmp_path / mc.source.path).mkdir(parents=True, exist_ok=True)
    over = {sec["stack"]: sec for sec in svc.dependency_overview()["sections"] if sec["kind"] == "stack"}
    assert over and set(over) == {s.id for s in svc.stacks() if svc.is_installed(s.id)}
    for sid, sec in over.items():
        assert _section(svc, sid) == sec, sid


# The install gate before the one source (recorded at its parent): per row (the support reason, command, mandatory).
GATE = {
    ("x86_64", "meshtastic"): [("", _MT_JSON_LIB, True), ("", _MT_LIBS, True), (_PC + _switch("meshtastic"), "", False)],
    ("x86_64", "reticulum"): [("", "sudo apt install -y libx11-dev", False), ("", _RNS[0], True), ("", _RNS[1], True),
                              (_PC + _switch("reticulum"), "", False)],
    ("aarch64", "meshtastic"): [("", _SPI_REMEDY, True), ("", _MT_JSON_LIB, True), ("", _MT_LIBS, True)],
    ("aarch64", "reticulum"): [("", _SPI_REMEDY, True), ("", "sudo apt install -y libx11-dev", False),
                               ("", _RNS[0], True), ("", _RNS[1], True)],
}


@pytest.mark.parametrize("arch, sid", sorted(GATE))
def test_the_install_gate_is_unchanged(tmp_path, arch, sid):
    """characterization: the install gate reads the same device reason as the dependency rows, and says what it
    said before (reason, command, mandatory per missing row)."""
    svc = _arch_svc(tmp_path, arch + "\n")
    rows = sorted((d["what"].partition(" — ")[0] if d["what"].startswith("unsupported") else "", d["install"],
                   d["mandatory"]) for d in svc.missing_system_deps(sid))
    assert rows == GATE[(arch, sid)]


# ---- the Dependencies level: one fold per section, the rows of the former Dependency Overview + stack panel ----
_C = "loraham-chat"
_BINARY_OK = "not needed — this component came from a binary artifact"
_APT = [{"title": "System packages (apt)", "deps": [
    {"what": "git", "satisfied": True, "required": True, "purpose": "source checkouts", "install": "x"},
    {"what": "nginx", "satisfied": False, "required": False, "purpose": "web proxy",
     "install": "sudo apt install -y nginx"},
    {"what": "systemd (systemctl, loginctl)", "satisfied": False, "required": False, "purpose": "managed service",
     "install": "", "note": "managed-service mode is unavailable on this host"}]}]


def _chat_report():
    """One row of every kind a stack section shows, for the chat stack (component loraham-chat)."""
    def it(kind, label, sat, detail="", cmd="", **kw):
        return DepItem(kind=kind, component=_C, label=label, satisfied=sat, detail=detail, install_cmd=cmd, **kw)
    return {"system": [
        it("system", "group spi", False, GROUP_RESTART_HINT, GROUP_RESTART_CMD, runtime=True, restart_pending=True),
        it("system", "group gpio", False, GROUP_MISSING_HINT, "sudo usermod -aG gpio $USER", runtime=True),
        it("system", "python3-tk", False, GUI_MISSING_HINT, "sudo apt install -y python3-tk", gui=True),
        it("system", "SPI device /dev/spidev0.0", False, "missing: /dev/spidev0.0", _SPI_REMEDY,
           not_here=_PC + _switch("chat")),
        it("system", "a tool without a command", False, "missing: tool")],
        "build": [it("build", "chat build", False, "not built", "lhpc build chat")],
        "runtime": [it("runtime", "loraham-daemon must be running first", True, "start the daemon first")]}


def _level(tmp_path, monkeypatch, path=LEVEL):
    """(svc, parsed page): chat and kiss installed; chat's report has every row kind, kiss has none."""
    svc = _svc(tmp_path, install=["chat", "kiss"])
    monkeypatch.setattr(ControllerService, "controller_system_deps", lambda self: _APT)
    real = ControllerService.deps_report
    monkeypatch.setattr(ControllerService, "deps_report", lambda self, sid: (
        _chat_report() if sid == "chat" else {} if sid == "kiss" else real(self, sid)))
    resp = _client(svc).get(path)
    assert resp.status_code == 200, path
    return svc, htmlq.parse(resp.get_data(as_text=True))


def _fold(doc, title):
    for f in doc.find("details", class_="dep-fold"):
        if doc.within(f).find("summary")[0].text.startswith(title):
            return f
    raise AssertionError(f"no fold {title!r}")


def _rows(doc, el):
    return {li.text.split(" · ")[0]: li for li in doc.within(el).find("li")}


def test_the_level_keeps_every_function_of_the_former_pages(tmp_path, monkeypatch):
    svc, doc = _level(tmp_path, monkeypatch)
    level = doc.by_id("controller-system-deps")
    assert level is not None
    assert " ".join(doc.within(level).find("div", class_="depnote")[0].text.split()) == (
        "3 mandatory dependencies missing · 1 restart pending · 3 optional · 1 GUI-only (opt-in) — resolve the "
        "mandatory ones below.")
    apt = _rows(doc, _fold(doc, "System packages (apt)"))
    assert "· required — source checkouts" in apt["satisfied git"].text
    systemd = apt["optional — missing systemd (systemctl, loginctl)"]
    assert "managed-service mode is unavailable on this host" in systemd.text
    chat = _fold(doc, "LoRaHAM Chat")
    rows = _rows(doc, chat)
    spi = rows["restart pending group spi"].text
    assert "apply the grant:" in spi and GROUP_RESTART_CMD in spi
    gpio = rows["missing group gpio"].text
    assert "grant it:" in gpio and "sudo usermod -aG gpio $USER" in gpio
    assert "GUI-only — opt-in python3-tk" in rows
    here = rows["not on this platform SPI device /dev/spidev0.0"]
    assert _PC + _switch("chat") in here.text and not doc.within(here).find("pre")       # the reason, no command
    assert "no automatic install command — see docs" in rows["missing a tool without a command"].text
    form = doc.within(rows["missing chat build"]).find("form")[0]
    assert doc.within(form).field_default("op") == "build" and doc.within(form).field_default("target") == "chat"
    assert all(f"needed by {_C}" in li.text for li in rows.values() if "loraham-daemon" not in li.text)
    assert [h.text for h in doc.within(chat).find("h3")] == ["Runtime ordering"]
    assert f"{_C} loraham-daemon must be running first (start the daemon first)" in rows
    assert "None required for this stack." in doc.within(_fold(doc, "LoRaHAM KISS TNC")).text
    assert "Not installed, so not listed here:" in doc.within(level).text
    assert svc.stack("meshtastic").name in doc.within(level).text


def test_a_fold_opens_by_itself_only_on_a_mandatory_miss_or_a_pending_restart(tmp_path, monkeypatch):
    svc, doc = _level(tmp_path, monkeypatch)
    assert _fold(doc, "LoRaHAM Chat").has_attr("open")                      # mandatory misses
    assert not _fold(doc, "System packages (apt)").has_attr("open")         # optional misses only
    assert not _fold(doc, "LoRaHAM KISS TNC").has_attr("open")                          # nothing missing
    row = svc._dependency_row
    assert svc._section({"deps": [row("a", False, False, "", "", restart_pending=True)]})["urgent"] is True  # optional
    assert svc._section({"deps": [row("a", False, False, "", ""), row("b", False, True, "", "", gui=True),
                                  row("c", True, True, "", "")]})["urgent"] is False


def test_a_fold_whose_only_miss_is_an_optional_pending_restart_opens_on_the_level(tmp_path, monkeypatch):
    # through the public report and the rendered level: kiss's only miss is a grant of its OPTIONAL component
    # (loraham-kiss-serial) that waits for a restart; chat has nothing missing
    svc = _svc(tmp_path, install=["chat", "kiss"])
    monkeypatch.setattr(ControllerService, "controller_system_deps", lambda self: _APT)
    pending = DepItem(kind="system", component="loraham-kiss-serial", label="group dialout", satisfied=False,
                      detail=GROUP_RESTART_HINT, install_cmd=GROUP_RESTART_CMD, runtime=True, restart_pending=True)
    monkeypatch.setattr(ControllerService, "deps_report",
                        lambda self, sid: {"system": [pending]} if sid == "kiss" else {})
    sec = svc.dependency_section("kiss")
    assert [(d["mandatory"], d["restart_pending"]) for d in sec["deps"]] == [(False, True)]    # optional, pending
    resp = _client(svc).get(LEVEL)
    assert resp.status_code == 200
    doc = htmlq.parse(resp.get_data(as_text=True))
    assert _fold(doc, "LoRaHAM KISS TNC").has_attr("open")
    assert not _fold(doc, "LoRaHAM Chat").has_attr("open")


def test_the_badges_read_the_row_states(tmp_path, monkeypatch):
    _, doc = _level(tmp_path, monkeypatch)
    def badges(title):
        return [(b.text, b["class"]) for b in doc.within(_fold(doc, title)).find("span", class_="badge")]
    off, bad = "badge badge-not-installed", "badge badge-failed"
    assert badges("LoRaHAM Chat") == [("6 not satisfied", bad), ("restart pending", off), ("missing", bad),
                                      ("GUI-only — opt-in", off), ("not on this platform", off), ("missing", bad),
                                      ("missing", bad)]
    assert badges("System packages (apt)") == [("2 not satisfied", off), ("satisfied", "badge badge-running"),
                                               ("optional — missing", off), ("optional — missing", off)]


def test_a_stacks_panel_shows_the_rows_of_its_fold(tmp_path, monkeypatch):
    _s, level = _level(tmp_path, monkeypatch)
    _s, page = _level(tmp_path / "p", monkeypatch, "/stacks/chat/menu/stack-install-chat--system-dependencies")
    panel = page.by_id("stack-install-chat--system-dependencies")
    fold = [li.text for li in level.within(_fold(level, "LoRaHAM Chat")).find("li")]
    assert fold and [li.text for li in page.within(panel).find("li")] == fold


def test_the_dependency_overview_page_is_gone(tmp_path):
    assert _client(_svc(tmp_path)).get("/dependencies").status_code == 404


def test_the_apps_banner_links_the_level_and_the_card_is_gone(tmp_path, monkeypatch):
    _s, doc = _level(tmp_path, monkeypatch, "/stacks")
    assert doc.by_id("controller-install") is not None
    [banner] = [d for d in doc.find("div", class_="depnote-warn") if doc.within(d).find("a")]   # not the level's note
    assert [a["href"] for a in doc.within(banner).find("a")] == [LEVEL]
    assert "Dependency Overview" not in doc.text


@pytest.mark.parametrize("verdict", ["irrelevant", "artifact-missing"])
def test_a_provisioned_requirement_reads_as_the_binary_classifier_says(tmp_path, monkeypatch, verdict):
    """Meshtastic's managed CLI (provisioned, absent here) on the level, through the real report: a pure build tool of
    a binary install reads satisfied "not needed"; an artifact-delivered one that is gone carries its repair."""
    groups = frozenset(("spi", "gpio"))
    fake = FakeSystem(effective_group_names=groups, configured_group_names=groups,
                      paths={_MT_HDR, _MT_JSON, "/dev/spidev0.0", "/usr/bin/meshtasticd"})
    (tmp_path / _MT_SRC).mkdir(parents=True)
    svc = ControllerService(system=fake.system, paths=Paths(runtime_root=tmp_path))
    monkeypatch.setattr(ControllerService, "binary_requirement_class", lambda self, cid, req: verdict)
    doc = htmlq.parse(_client(svc).get(LEVEL).get_data(as_text=True))
    rows = doc.within(_fold(doc, "Meshtastic")).find("li")
    [cli] = [li for li in rows if "Managed Meshtastic Python CLI" in li.text]
    badge = doc.within(cli).find("span", class_="badge")[0].text
    if verdict == "irrelevant":
        assert badge == "satisfied" and _BINARY_OK in cli.text and not doc.within(cli).find("pre")
    else:
        assert badge == "missing" and svc.ARTIFACT_MISSING_NOTE in cli.text
        assert [pre.text for pre in doc.within(cli).find("pre")] == ["lhpc install meshtastic --source binary --yes"]

