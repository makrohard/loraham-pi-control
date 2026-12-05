"""permanently fix the meshtastic stack on Uputronics hardware.

Two field-verified defects, both covered here:

1. The generated `meshtasticd.yaml` claimed GPIOs that don't exist on the Uputronics RF95 board:
   `Reset` (the board has NO reset line — NC) and `Busy` (RF95 has no BUSY pin). BCM 6/13 are the
   board LEDs, which the running LoRaHAM daemon holds via lgpio, so meshtasticd's request for line 6
   failed EBUSY and aborted radio init. The base template (`LoRaHAM_Pi/meshtastic/config.yaml`) now
   declares ONLY `CS` + `IRQ`; this test proves the yaml generator preserves that corrected pin set
   (never re-injecting Reset/Busy while it applies the Webserver params).

2. The apt package's ROOT `meshtasticd.service` grabs the shared SPI radio, so the rootless stack can
   never own it. A new `absent_file` (must-not-run) requirement names its enabled wants-symlink: it is
   a RUN-TIME capability (surfaced + blocks start, never blocks install), and when the service is active
   without being enabled the run-failure path names it as the likely cause.
"""

import fnmatch
from pathlib import Path

import pytest

from lhpc.core.config import update_yaml
from lhpc.core.model import FileParam
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem, CommandResult
from lhpc.core.services import ControllerService

import repo_paths

# The enabled-service symlink the must-not-run requirement watches.
SYMLINK = "/etc/systemd/system/multi-user.target.wants/meshtasticd.service"
UNIT = "meshtasticd.service"

# The corrected Uputronics base (matches LoRaHAM_Pi/meshtastic/config.yaml): CS + IRQ only, and a
# Logging section the generator DOES drive (the web PORT is no longer a param — it is fixed at
# 9443 in the packaged base) — so a passing test proves the Lora block survives regeneration
# untouched while a real param is applied.
CORRECTED_BASE = """\
---
owner: LoRaHAM_Pi
Lora:
# 868 MHz
  Module: RF95
  CS: 7
  IRQ: 16      # DIO0

# 433 MHz
#  Module: "RF95"
#  CS: 8
#  IRQ: 25      # DIO0

Logging:
  LogLevel: info
"""


def _svc(tmp_path, paths=(), commands=None):
    fake = FakeSystem(paths=set(paths), commands=dict(commands or {}))
    return ControllerService(system=fake.system, paths=Paths(runtime_root=Path(tmp_path))), fake


def _meshtastic_comp(svc):
    return next(c for s in svc.stacks() for c in s.components if c.id == "meshtastic")


# --- 1. template regeneration produces the corrected pin set --------------------------------------

def test_template_regeneration_produces_corrected_uputronics_pins(tmp_path):
    svc, _ = _svc(tmp_path)
    comp = _meshtastic_comp(svc)
    fc = comp.config_file
    assert fc and fc.fmt == "yaml-update"
    # Regenerate exactly as the writer does: base text + this component's declared params.
    out = update_yaml(CORRECTED_BASE, fc.params, {"loglevel": "debug"}, lambda s: s)

    # The ACTIVE (uncommented) 868 block carries only the real pins ...
    active = out.split("# 433 MHz", 1)[0]
    assert "Module: RF95" in active and "CS: 7" in active and "IRQ: 16" in active
    # ... and never the phantom Reset / Busy that caused the EBUSY radio-init abort.
    assert "Reset:" not in out and "Busy:" not in out
    # The generator DID run (a real param applied), so the untouched Lora block is a real pass-through.
    assert "LogLevel: debug" in out


# The PRE-FIX base still carries the harmful pins (as HEAD 1706725 does) — used to prove the fix lives
# in lhpc: the optional-absent + omit_if_empty params must OMIT them even from a stale base.
STALE_BASE = """\
---
owner: LoRaHAM_Pi
Lora:
# 868 MHz
  Module: RF95
  CS: 7
  IRQ: 16      # DIO0
  Reset: 6
  Busy: 12
Webserver:
  Port: 0
"""


def test_meshtastic_reset_busy_params_are_optional_absent(tmp_path):
    # no default, no band_defaults, omit_if_empty -> the common (Uputronics) case leaves them
    # unset and the key is omitted. Kept advanced so an exotic board can still set a real pin.
    fc = _meshtastic_comp(_svc(tmp_path)[0]).config_file
    reset = next(p for p in fc.params if p.name == "reset")
    busy = next(p for p in fc.params if p.name == "busy")
    for p in (reset, busy):
        assert p.omit_if_empty and p.default == "" and p.band_defaults == () and p.advanced


def test_meshtastic_omits_reset_busy_even_from_a_stale_base(tmp_path):
    # a base that STILL carries Reset: 6 / Busy: 12 (pre-fix
    # template, or a regeneration path that bypasses the base hygiene) generates a meshtasticd.yaml with
    # NEITHER — the params remove the harmful active keys rather than writing an empty value.
    fc = _meshtastic_comp(_svc(tmp_path)[0]).config_file
    out = update_yaml(STALE_BASE, fc.params, {}, lambda s: s)
    assert "Module: RF95" in out and "CS: 7" in out and "IRQ: 16" in out
    for line in out.splitlines():
        s = line.strip()
        assert not (s.startswith("Reset:") or s.startswith("Busy:")), f"harmful pin survived: {line!r}"    # rule-10: absence over a namespace; no value is compared by its prefix


def test_meshtastic_exotic_board_can_still_set_reset(tmp_path):
    # Advanced escape hatch: a board that genuinely has the pin can set it (base line updated).
    fc = _meshtastic_comp(_svc(tmp_path)[0]).config_file
    out = update_yaml(STALE_BASE, fc.params, {"reset": "18", "busy": "20"}, lambda s: s)
    assert "Reset: 18" in out and "Busy: 20" in out


def test_exotic_board_reset_and_busy_reach_the_shipped_base(tmp_path):
    # The shipped base has NO Reset/Busy line under `Lora:` (its commented examples sit under
    # other sections), so a saved value must be ADDED to that block, never silently dropped.
    from lhpc.core.assets import asset_text
    fc = _meshtastic_comp(_svc(tmp_path)[0]).config_file
    out = update_yaml(asset_text("bases/meshtasticd.yaml"), fc.params,
                      {"reset": "18", "busy": "20"}, lambda s: s)
    lora = out.split("\nLora:\n", 1)[1].split("\nInterfaces:\n", 1)[0]
    active = [ln for ln in lora.splitlines() if ln.startswith("  ") and not ln.lstrip().startswith("#")]
    assert "  Reset: 18" in active and "  Busy: 20" in active
    everywhere = [ln.strip() for ln in out.splitlines() if not ln.lstrip().startswith("#")]
    assert everywhere.count("Reset: 18") == 1 and everywhere.count("Busy: 20") == 1


def test_an_added_key_never_splits_a_list_that_ends_its_section(tmp_path):
    # The insertion point is after the section's LAST active line, list items included: placed
    # between `Pins:` and its items it would detach them from their key.
    fc = _meshtastic_comp(_svc(tmp_path)[0]).config_file
    base = "Lora:\n  Module: RF95\n  Pins:\n    - 1\n    - 2\n# note\nLogging:\n  LogLevel: info\n"
    out = update_yaml(base, fc.params, {"reset": "18"}, lambda s: s)
    lines = out.splitlines()
    assert lines[:5] == ["Lora:", "  Module: RF95", "  Pins:", "    - 1", "    - 2"]
    assert "  Reset: 18" in lines[5:lines.index("Logging:")]


def test_an_added_key_takes_its_sections_four_space_indent(tmp_path):
    # The inserted key copies the section's OWN child indent: at a hard-coded 2 spaces under
    # 4-space siblings it would be a YAML indentation error.
    yaml = pytest.importorskip("yaml")
    fc = _meshtastic_comp(_svc(tmp_path)[0]).config_file
    base = "Lora:\n    Module: RF95\n    CS: 7\nLogging:\n    LogLevel: info\n"
    out = update_yaml(base, fc.params, {"reset": "18"}, lambda s: s)
    assert "    Reset: 18" in out.splitlines()
    doc = yaml.safe_load(out)                    # parses at all: no mixed indent in `Lora:`
    assert set(doc) == {"Lora", "Logging"} and doc["Logging"] == {"LogLevel": "info"}
    assert doc["Lora"]["Module"] == "RF95" and doc["Lora"]["Reset"] == 18
    assert all(ln.startswith("    ") for ln in out.split("Lora:\n", 1)[1].split("Logging:", 1)[0]    # rule-10: the YAML block's indentation; the parse above checks the values
               .splitlines())


def test_an_added_key_stays_inside_a_section_a_top_level_scalar_follows(tmp_path):
    # The section ends at the next active top-level line: a missing key goes in BEFORE
    # `Enabled: true`, never after it (where it would hang under no parent / the wrong one).
    yaml = pytest.importorskip("yaml")
    fc = _meshtastic_comp(_svc(tmp_path)[0]).config_file
    base = "Lora:\n  Module: RF95\nEnabled: true\n# trailing note\n"
    out = update_yaml(base, fc.params, {"reset": "18"}, lambda s: s)
    lines = out.splitlines()
    assert lines.index("  Reset: 18") < lines.index("Enabled: true")
    doc = yaml.safe_load(out)
    assert set(doc) == {"Lora", "Enabled"} and doc["Enabled"] is True
    assert doc["Lora"]["Module"] == "RF95" and doc["Lora"]["Reset"] == 18


def test_generated_868_from_shipped_base_has_no_reset_busy(tmp_path):
    # Against the ACTUAL base lhpc ships (package data — no clone, always present, so this
    # never skips) + defaults, the active 868 block is Module/CS/IRQ with no Reset/Busy.
    from lhpc.core.assets import asset_text
    fc = _meshtastic_comp(_svc(tmp_path)[0]).config_file
    assert fc.base == "{asset}/bases/meshtasticd.yaml"
    out = update_yaml(asset_text("bases/meshtasticd.yaml"), fc.params, {}, lambda s: s)
    active = out.split("# 433 MHz", 1)[0]                      # the uncommented 868 block
    assert "Module: RF95" in active and "CS: 7" in active and "IRQ: 16" in active
    for line in active.splitlines():
        s = line.strip()
        assert not (s.startswith("Reset:") or s.startswith("Busy:"))    # rule-10: absence over a namespace; no value is compared by its prefix


# --- 2. dep-gate / overview cover the must-not-run check -------------------------------------------

def test_enabled_service_is_runtime_not_install_gated_and_blocks_start(tmp_path):
    # Symlink present => the packaged root service is ENABLED.
    svc, _ = _svc(tmp_path, paths=(SYMLINK, "/usr/bin/meshtasticd", "/dev/spidev0.0"))

    # A run-time capability: it NEVER blocks (or warns) the install gate.
    gate = svc.install_dep_gate("meshtastic")
    assert not any("meshtasticd.service" in (d["what"] or "") for d in gate["block"] + gate["warn"])

    # It DOES surface in the system-dependencies view: unsatisfied, runtime, with the disable command.
    must = [d for d in svc.system_deps("meshtastic") if "meshtasticd.service" in (d["what"] or "")]
    assert must and must[0]["runtime"] and not must[0]["satisfied"]
    assert must[0]["install"] == "sudo systemctl disable --now meshtasticd"

    # ... and the dependency-report/overview carries it too, with a copyable install_cmd.
    report = svc.deps_report("meshtastic")
    row = next(d for d in report["system"] if "meshtasticd.service" in (d.label or ""))
    assert not row.satisfied and row.runtime
    assert row.install_cmd == "sudo systemctl disable --now meshtasticd"

    # Enabled => START is blocked (fail-closed): the requirement is unsatisfied.
    miss = svc._lifecycle().missing_requirements(_meshtastic_comp(svc))
    assert any(r.absent_file == SYMLINK for r in miss)


def test_disabled_service_satisfies_the_requirement(tmp_path):
    # No symlink => not enabled => satisfied, and start is not blocked on it.
    svc, _ = _svc(tmp_path, paths=("/usr/bin/meshtasticd", "/dev/spidev0.0"))
    must = [d for d in svc.system_deps("meshtastic") if "meshtasticd.service" in (d["what"] or "")]
    assert must and must[0]["satisfied"] and must[0]["runtime"]
    miss = svc._lifecycle().missing_requirements(_meshtastic_comp(svc))
    assert not any(r.absent_file for r in miss)


# --- 3. run-failure path renders the system-service hint -------------------------------------------

def _isactive(rc):
    return {("systemctl", "is-active", "--quiet", UNIT): CommandResult(returncode=rc, stdout="", stderr="")}


def test_run_failure_hint_names_active_system_service(tmp_path):
    # Active-but-not-enabled: the symlink is absent (start proceeds), yet the root service is running and
    # holds the radio -> the readiness-failure detail must name it with the disable copybox.
    svc, _ = _svc(tmp_path, commands=_isactive(0))
    hint = svc._conflicting_service_hint(_meshtastic_comp(svc))
    assert "meshtasticd.service" in hint and "ACTIVE" in hint
    assert "sudo systemctl disable --now meshtasticd" in hint


def test_run_failure_hint_absent_when_service_inactive_or_missing(tmp_path):
    # Inactive service -> no hint (only ever ADDS signal).
    svc_i, _ = _svc(tmp_path, commands=_isactive(3))
    assert svc_i._conflicting_service_hint(_meshtastic_comp(svc_i)) == ""
    # systemctl not found (bare FakeSystem) -> still no hint, no spurious blame.
    svc_n, _ = _svc(tmp_path)
    assert svc_n._conflicting_service_hint(_meshtastic_comp(svc_n)) == ""


# --- update_yaml omit_if_empty machinery (unit) ---------------------------------------------------

def test_update_yaml_omit_if_empty_removes_active_key_but_keeps_commented():
    base = "Lora:\n  CS: 7\n  Reset: 6\n  Busy: 12\n#  Reset: 22\n"
    reset = FileParam(name="reset", key="Reset", section="Lora", kind="int", omit_if_empty=True)
    busy = FileParam(name="busy", key="Busy", section="Lora", kind="int", omit_if_empty=True)
    out = update_yaml(base, [reset, busy], {}, lambda s: s)          # unset -> omit
    assert "CS: 7" in out
    assert not any(ln.strip().startswith("Reset:") for ln in out.splitlines())    # rule-10: absence over a namespace; no value is compared by its prefix; active dropped
    assert not any(ln.strip().startswith("Busy:") for ln in out.splitlines())    # rule-10: absence over a namespace; no value is compared by its prefix
    assert "#  Reset: 22" in out                                    # commented example preserved


def test_update_yaml_omit_if_empty_set_value_is_written():
    base = "Lora:\n  CS: 7\n  Reset: 6\n"
    reset = FileParam(name="reset", key="Reset", section="Lora", kind="int", omit_if_empty=True)
    out = update_yaml(base, [reset], {"reset": "18"}, lambda s: s)
    assert "Reset: 18" in out


def test_update_yaml_non_omit_blank_leaves_base_as_is():
    # Regression: a NON-omit param left blank keeps the base value (unchanged legacy behavior).
    base = "Lora:\n  CS: 7\n"
    cs = FileParam(name="cs", key="CS", section="Lora", kind="int", default="")
    out = update_yaml(base, [cs], {}, lambda s: s)
    assert "CS: 7" in out


# --- packaged base: no clone needed, read straight from lhpc package data --------------------

def test_meshtastic_config_base_ships_with_lhpc_and_needs_no_hardware_clone(tmp_path):
    # The yaml template ships WITH lhpc, so a fresh install never clones the LoRaHAM_Pi hardware
    # repo (schematics/photos/pySX127x) just to read one file. The component DOES declare a source
    # now — upstream meshtastic/firmware, cloned to BUILD the server-only daemon, which is a
    # different thing entirely from cloning a hardware repo for a config file.
    comp = _meshtastic_comp(_svc(tmp_path)[0])
    assert comp.config_file.base == "{asset}/bases/meshtasticd.yaml"
    assert "LoRaHAM_Pi" not in (comp.source.remote if comp.source else "")
    assert comp.source is not None and comp.source.remote.endswith("meshtastic/firmware.git")


def test_packaged_base_is_shipped_and_readable():
    # The base must resolve from package data (wheel-safe path), not a repo checkout.
    from lhpc.core.assets import asset_text
    text = asset_text("bases/meshtasticd.yaml")
    assert "Module: RF95" in text and "CS: 7" in text
    assert "SHIPPED WITH lhpc" in text                  # provenance/edit guidance for operators


def test_packaged_base_is_declared_package_data():
    # A `data/*.toml` glob alone would ship the manifest but silently DROP the base, so an
    # installed wheel would fail config generation with a missing asset.
    import tomllib
    pj = tomllib.loads((repo_paths.REPO / "pyproject.toml").read_text())
    globs = pj["tool"]["setuptools"]["package-data"]["lhpc"]
    assert any(fnmatch.fnmatch("data/bases/meshtasticd.yaml", g) for g in globs), globs


def test_asset_base_generates_without_any_source(tmp_path):
    # End-to-end: config generation succeeds for a component with NO source dir on disk.
    svc, _ = _svc(tmp_path)
    written = svc.write_config_files("meshtastic", "868")
    row = next(w for w in written if w.component == "meshtastic")
    assert row.status == "written", (row.status, row.detail)
    text = (tmp_path / "config" / "files" / "r2" / "meshtasticd.yaml").read_text()
    active = text.split("# 433 MHz", 1)[0]
    assert "Module: RF95" in active
    assert not any(ln.strip().startswith(("Reset:", "Busy:")) for ln in active.splitlines())    # rule-10: absence over a namespace; no value is compared by its prefix


def test_asset_policy_rejected_for_generated_destination(tmp_path):
    # {asset} is READ-ONLY package data: valid as a base, never as a write destination.
    svc, _ = _svc(tmp_path)
    comp = _meshtastic_comp(svc)
    dest = svc._resolve_config_dest(comp, "{asset}/bases/meshtasticd.yaml", for_base=False)
    assert dest.status == "failed" and "read-only" in dest.detail
    ok = svc._resolve_config_dest(comp, "{asset}/bases/meshtasticd.yaml", for_base=True)
    assert ok.status == "ok" and ok.policy == "asset"


def test_asset_base_traversal_rejected(tmp_path):
    svc, _ = _svc(tmp_path)
    comp = _meshtastic_comp(svc)
    bad = svc._resolve_config_dest(comp, "{asset}/../secrets.example.toml", for_base=True)
    assert bad.status == "failed"


# --- F2/F7: the packaged base is the AUTHORITATIVE hardware config ----------------------------

def test_generated_yaml_never_references_an_overlay_config_directory(tmp_path):
    # meshtasticd loads YAML fragments from a ConfigDirectory AFTER the -c file, so a leftover
    # packaged example there would silently override the CS/IRQ/module/web settings lhpc
    # generates. The base must not point at one, and neither must the generated file.
    from lhpc.core.assets import asset_text
    base = asset_text("bases/meshtasticd.yaml")
    svc, _ = _svc(tmp_path)
    svc.write_config_files("meshtastic", "868")
    generated = (tmp_path / "config" / "files" / "r2" / "meshtasticd.yaml").read_text()
    for text, what in ((base, "packaged base"), (generated, "generated yaml")):
        active = [ln for ln in text.splitlines()
                  if "ConfigDirectory" in ln and not ln.lstrip().startswith("#")]
        assert active == [], f"{what} declares an overlay directory: {active}"
        assert "/etc/meshtasticd/config.d" not in text, what


def test_packaged_base_is_the_authoritative_hardware_config(tmp_path):
    # Every hardware key the radio depends on comes from the base we ship — not from an
    # operator-editable overlay and not from the apt package's examples.
    svc, _ = _svc(tmp_path)
    svc.write_config_files("meshtastic", "868")
    generated = (tmp_path / "config" / "files" / "r2" / "meshtasticd.yaml").read_text()
    active = generated.split("# 433 MHz", 1)[0]
    assert "Module: RF95" in active and "CS: 7" in active and "IRQ: 16" in active
    assert not any(ln.strip().startswith(("Reset:", "Busy:")) for ln in active.splitlines())    # rule-10: absence over a namespace; no value is compared by its prefix


def test_web_port_is_the_endpoints_and_never_operator_settable(tmp_path):
    # F7, DEC-W384cs: the port the yaml writes is the component endpoint's (the dashboard link, the stackweb nginx
    # upstream and the exposure audit derive from it); a SETTABLE param would move only the yaml, so `web_port` is a
    # hidden derived row ({port:9443}: r2 writes 9576), never a Config-page field.
    svc, _ = _svc(tmp_path)
    comp = _meshtastic_comp(svc)
    web = next(p for p in comp.config_file.params if p.name == "web_port")
    assert web.hidden and web.default_template == "{port:9443}"
    svc.write_config_files("meshtastic", "868")
    generated = (tmp_path / "config" / "files" / "r2" / "meshtasticd.yaml").read_text()
    assert "Port: 9576" in generated                  # meshtastic on 868 is meshtastic@r2: 9443 + 133
    assert "Port: 443 " not in generated and "Port: 443\n" not in generated
    ep = [e.address_template for e in comp.endpoints if e.scheme == "https"]
    assert ep == ["127.0.0.1:{port:9443}"], ep    # config and declaration share the one template


@pytest.mark.parametrize("setup, band, cs, irq", [
    ("uputronics-x", "868", "8", "25"),      # crossed: 868 sits on CE0
    ("uputronics-x", "433", "7", "16"),
    ("uputronics", "868", "7", "16"),        # straight: CE1 868, as the band defaults
    ("loraham", "868", "7", "16"),
    ("loraham", "433", "8", "25"),
    ("unset", "868", "7", "16"),             # no board chosen: the band defaults
])
@pytest.mark.no_default_hardware
def test_meshtastics_pins_follow_the_hardware_setup(tmp_path, setup, band, cs, irq):
    """The CS/IRQ default is the board's pin for the band's radio (K6: its hardware-list row's model variant, as
    `lhpc hardware <setup>` writes it), not the band's: on Uputronics' crossed setup the band default (868 -> CE1)
    drove the 433 module."""
    from lhpc.core import radio_start
    svc, _ = _svc(tmp_path)
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    assert radio_start.setup_radios(svc._paths, setup)[0]
    svc._invalidate_config()
    vals = svc.file_config_values("meshtastic", band)
    assert (vals["cs"], vals["irq"]) == (cs, irq)


def test_preset_defaults_name_the_daemons_preset_pins():
    """The manifest's preset_defaults restate the daemon's pins (hardware_profile.cpp at the pin:
    uputronics-ce0 CS 8 / IRQ 25, uputronics-ce1 CS 7 / IRQ 16); every key is a preset LHPC can launch."""
    from lhpc.core.config import HW_PRESETS
    fp = {p.name: p for p in _meshtastic_comp(_svc(Path("/nonexistent"))[0]).config_file.params}
    assert dict(fp["cs"].preset_defaults) == {"uputronics-ce0": "8", "uputronics-ce1": "7"}
    assert dict(fp["irq"].preset_defaults) == {"uputronics-ce0": "25", "uputronics-ce1": "16"}
    assert set(dict(fp["cs"].preset_defaults)) <= HW_PRESETS


def test_preset_defaults_is_a_file_param_key_only():
    """A pin lives in an app's config file; CI's check_preset_pins walks file params, so a run param
    must not carry preset_defaults unchecked: the manifest refuses it as an unknown key."""
    from lhpc.core.manifest import ManifestError, _parse_param
    with pytest.raises(ManifestError, match="preset_defaults"):
        _parse_param({"name": "cs", "kind": "int", "preset_defaults": {"uputronics-ce0": "8"}}, "c")


# --- backend spi renders what 0.14.4 rendered (plan MT v6 §3.1, T1) -------------------------------------------------

# meshtasticd.yaml as 389920cd (0.14.4) rendered it for meshtastic@r1 (433) and @r2 (868) on the LoRaHAM list, soft and
# kernel chip selects, default settings, its runtime root written as <runtime>.
SPI_389920CD = Path(__file__).with_name("meshtasticd_spi_389920cd.json")


@pytest.mark.parametrize("saved", [None, "spi"], ids=["unsaved", "saved-spi"])
@pytest.mark.parametrize("name", ["r1-433-soft", "r1-433-kernel", "r2-868-soft", "r2-868-kernel"])
def test_the_spi_backend_renders_the_0_14_4_yaml_byte_for_byte(tmp_path, monkeypatch, name, saved):
    import json

    import radios_fixture
    from lhpc.core import instances, spi_mode
    rid, _band, mode = name.split("-")
    monkeypatch.setattr(spi_mode, "live_mode", lambda dt=None: mode)
    radios_fixture.write(tmp_path)
    if saved:
        radios_fixture.reticulum_backend(tmp_path, [rid], saved, sid="meshtastic")
    svc, _ = _svc(tmp_path)
    inst = instances.copy_of(svc, "meshtastic", rid)[0]
    assert all(w.status == "written" for w in svc.write_config_files("meshtastic", inst.band, inst=inst))
    got = (tmp_path / "config" / "files" / rid / "meshtasticd.yaml").read_text().replace(str(tmp_path), "<runtime>")
    assert got == json.loads(SPI_389920CD.read_text())[name]


def test_with_a_machine_id_r2s_spi_yaml_differs_from_0_14_4_by_its_mac_line_only(tmp_path, monkeypatch):
    # plan MT v6 §3.7 (M2d): r2 gets its own node number; r1's file stays 0.14.4's
    import json

    import radios_fixture
    from lhpc.core import instances, spi_mode
    monkeypatch.setattr(spi_mode, "live_mode", lambda dt=None: "soft")
    radios_fixture.write(tmp_path)
    bluetooth = {"/sys/class/bluetooth/hci0"}      # a Pi with a uputronics HAT has Bluetooth: r1 keeps its MAC
    svc = ControllerService(system=FakeSystem(files={"/etc/machine-id": "abc\n"}, paths=bluetooth).system,
                            paths=Paths(runtime_root=Path(tmp_path)))
    golden = json.loads(SPI_389920CD.read_text())
    for rid, name in (("r1", "r1-433-soft"), ("r2", "r2-868-soft")):
        inst = instances.copy_of(svc, "meshtastic", rid)[0]
        assert all(w.status == "written" for w in svc.write_config_files("meshtastic", inst.band, inst=inst))
        got = (tmp_path / "config" / "files" / rid / "meshtasticd.yaml").read_text().replace(str(tmp_path), "<runtime>")
        # r2: the base's commented example becomes the active key, and the added APIPort follows the section's last
        # active key, now that one (update_yaml), so it moves below it
        want = golden[name] if rid == "r1" else golden[name].replace("  APIPort: 4536\n", "", 1).replace(
            "#  MACAddress: AA:BB:CC:DD:EE:FF\n", "  MACAddress: 02:40:5B:B4:09:D3\n  APIPort: 4536\n")   # sha256("abc" + "r2")[:5]
        assert got == want, rid
