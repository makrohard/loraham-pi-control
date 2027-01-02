"""MeshCore integration contracts: node identity, position handling, and how an
absent OPTIONAL component is reported.

The theme is the same one that made these bugs expensive on real hardware: every failure
here is SILENT. A rotated identity looks like a working node that nobody recognises; a
stale coordinate pair looks like a position; an absent optional helper looked like an
uninstalled stack.
"""

from __future__ import annotations

import threading

import pytest

from lhpc.core import meshcore_identity as mi
from lhpc.core.config import update_toml
from lhpc.core.model import ComponentStatus, FileParam, RunState
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService
from lhpc.core.status import Snapshot, StackStatus, rollup_states

# Greenwich — publicly known, obviously synthetic, and never anyone's home.
LAT, LON = "51.4779", "-0.0015"
# A 32-byte seed generated for this test file alone. NEVER copy a key off a real
# node into a test: it is that node's on-air identity, and a test file is public.
KEY = "3459f3299360660522b94692c0ab9c23ee24eca9b849175327265d67fe04b93f"

# update_toml contract tests exercise a small TOML template with a commented example key
# shape; the LIVE base is the lhpc-shipped asset (lhpc/data/bases/meshcore.toml).
TEMPLATE = """interfaces = ["loraham868"]

[interface.loraham868]
preset = "eu_uk_narrow"
txpower = 14
airtime = 10
enable_tx = true

[device.companion]
name = "NOCALL"
wifi.allow = "127.0.0.1"
# privatekey = "xxxx"
"""


def _svc(tmp_path):
    (tmp_path / "config" / "stacks").mkdir(parents=True, exist_ok=True)
    return ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))


def _generated_with_key(tmp_path, key: str) -> None:
    """The generated config holding the identity at its `[identity] key` location — the
    adoption case the candidates must keep covering (a secret file not yet minted)."""
    gen = tmp_path / "config" / "files" / "r2" / "meshcore.toml"
    gen.parent.mkdir(parents=True, exist_ok=True)
    gen.write_text(f'[identity]\nkey = "{key}"\n')


def _generated(tmp_path) -> str:
    return (tmp_path / "config" / "files" / "r2" / "meshcore.toml").read_text()


def _key_in(text: str) -> str:
    in_identity = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            in_identity = stripped == "[identity]"
            continue
        if in_identity and stripped.startswith("key"):
            return stripped.split("=", 1)[1].strip().strip('"')
    return ""


def _coords(text: str) -> list:
    return [ln for ln in text.splitlines() if ln.split("=")[0].strip() in ("lat", "lon")]


# --------------------------------------------------------------------------- identity


@pytest.mark.contract
def test_identity_is_stable_across_regeneration(tmp_path):
    # The bug guarded against: a host that mints a fresh key when its config has none, so every
    # regeneration silently changed the node's public key.
    svc = _svc(tmp_path)
    svc.write_config_files("meshcore")
    first = _key_in(_generated(tmp_path))
    assert len(first) == 64
    for _ in range(3):
        svc.write_config_files("meshcore")
        assert _key_in(_generated(tmp_path)) == first


@pytest.mark.contract
def test_identity_survives_losing_the_generated_config_and_the_source(tmp_path):
    # Rebuild/update/reinstall all replace one or both of those; the key must outlive them.
    svc = _svc(tmp_path)
    svc.write_config_files("meshcore")
    first = _key_in(_generated(tmp_path))
    (tmp_path / "config" / "files" / "r2" / "meshcore.toml").unlink()
    svc.write_config_files("meshcore")
    assert _key_in(_generated(tmp_path)) == first


@pytest.mark.contract
def test_existing_key_is_adopted_not_rotated(tmp_path):
    # A generated config that already holds the identity (no secret file yet) must keep
    # that node on the air: the key is adopted into the secret, never re-minted.
    svc = _svc(tmp_path)
    _generated_with_key(tmp_path, KEY)
    svc.write_config_files("meshcore")
    assert _key_in(_generated(tmp_path)) == KEY
    assert mi.secret_path(svc._paths, rid="r2").read_text().strip() == KEY


@pytest.mark.contract
def test_a_commented_template_key_reads_as_absent(tmp_path):
    # A commented example documents the key; it is not a key.
    svc = _svc(tmp_path)
    doc = tmp_path / "documented.toml"
    doc.write_text(TEMPLATE)
    assert mi.candidate_key(svc._paths, doc) == ""


@pytest.mark.safety("meshcore-identity")
def test_a_candidate_without_a_key_falls_through_to_the_next(tmp_path):
    svc = _svc(tmp_path)
    first = tmp_path / "config" / "files" / "first.toml"
    second = tmp_path / "config" / "files" / "second.toml"
    first.parent.mkdir(parents=True, exist_ok=True)
    first.write_text('[companion]\nname = "x"\n')                 # no key at all
    second.write_text(f'[identity]\nkey = "{KEY}"\n')            # the next candidate has it
    assert mi.adopt_identity(svc._paths, (first, second)) == KEY


@pytest.mark.safety("meshcore-identity")
def test_an_invalid_candidate_key_blocks_instead_of_minting(tmp_path):
    # The dangerous confusion: treating "present but malformed" as "absent" would mint a NEW
    # identity over the one the operator was trying to keep.
    svc = _svc(tmp_path)
    _generated_with_key(tmp_path, "deadbeef")
    with pytest.raises(mi.MeshCoreIdentityError):
        mi.ensure_identity(svc._paths, svc.meshcore_identity_candidates())
    assert not mi.secret_path(svc._paths).exists()


@pytest.mark.safety("meshcore-identity")
def test_a_malformed_toml_candidate_blocks_instead_of_minting(tmp_path):
    """AUDIT-FOUND: a candidate we cannot PARSE is not a candidate without a key. The
    generated config can hold the only surviving copy of the identity alongside unrelated
    TOML damage; falling through would mint a new key and then regenerate the file over the
    original — losing the identity exactly when we were trying to rescue it."""
    svc = _svc(tmp_path)
    gen = tmp_path / "config" / "files" / "r2" / "meshcore.toml"
    gen.parent.mkdir(parents=True, exist_ok=True)
    # Valid key present, but the document is broken further down.
    gen.write_text(f'[identity]\nkey = "{KEY}"\nbroken = [1,\n')
    with pytest.raises(mi.MeshCoreIdentityError):
        mi.ensure_identity(svc._paths, svc.meshcore_identity_candidates())
    assert not mi.secret_path(svc._paths).exists(), "must not mint over a damaged candidate"


@pytest.mark.safety("meshcore-identity")
def test_an_invalid_stored_secret_blocks_and_is_never_replaced(tmp_path):
    svc = _svc(tmp_path)
    sp = mi.secret_path(svc._paths)
    sp.parent.mkdir(parents=True, exist_ok=True)
    sp.write_text("not-a-key\n")
    sp.chmod(0o600)
    with pytest.raises(mi.MeshCoreIdentityError):
        mi.ensure_identity(svc._paths)
    assert sp.read_text() == "not-a-key\n"


@pytest.mark.safety("meshcore-identity")
def test_a_group_readable_secret_is_refused(tmp_path):
    svc = _svc(tmp_path)
    sp = mi.secret_path(svc._paths)
    sp.parent.mkdir(parents=True, exist_ok=True)
    sp.write_text(KEY)
    sp.chmod(0o644)
    with pytest.raises(mi.MeshCoreIdentityError):
        mi.ensure_identity(svc._paths)


@pytest.mark.safety("meshcore-identity")
def test_both_pinned_key_lengths_are_accepted(tmp_path):
    # ed25519_wrapper takes a 32-byte seed OR the 64-byte Meshcore (a,RH) key. Nothing else.
    assert mi.normalize_key(KEY) == KEY
    assert mi.normalize_key("ab" * 64) == "ab" * 64
    assert mi.normalize_key("ab" * 20) == ""
    assert mi.normalize_key("zz" * 32) == ""
    assert mi.normalize_key(None) == ""


@pytest.mark.safety("meshcore-identity")
def test_secret_and_generated_config_are_0600(tmp_path):
    svc = _svc(tmp_path)
    svc.write_config_files("meshcore")
    assert mi.secret_path(svc._paths, rid="r2").stat().st_mode & 0o777 == 0o600
    assert mi.secret_path(svc._paths, rid="r2").parent.stat().st_mode & 0o777 == 0o700
    gen = tmp_path / "config" / "files" / "r2" / "meshcore.toml"
    assert gen.stat().st_mode & 0o777 == 0o600, "the generated file carries the private key"


@pytest.mark.safety("meshcore-identity")
def test_lhpc_never_emits_the_key(tmp_path):
    # Not "no key in any log" — historical upstream logs already contain keys and LHPC
    # cannot rewrite them. What LHPC controls is its OWN output.
    svc = _svc(tmp_path)
    writes = svc.write_config_files("meshcore")
    key = _key_in(_generated(tmp_path))
    blobs = [w.detail or "" for w in writes] + [w.summary if hasattr(w, "summary") else ""
                                                for w in writes]
    blobs.append(svc.status("meshcore").summary)
    blobs += list(svc.status("meshcore").details or ())
    blobs.append(str(svc.config_view("meshcore")))
    for blob in blobs:
        assert key not in blob


@pytest.mark.safety("meshcore-identity")
def test_concurrent_first_use_yields_one_key(tmp_path):
    # Target-exclusive creation, not an atomic replace: a rename-over would let both racers
    # "succeed" and silently discard one identity.
    svc = _svc(tmp_path)
    seen, barrier = [], threading.Barrier(4)

    def go():
        barrier.wait()
        seen.append(mi.ensure_identity(svc._paths))

    threads = [threading.Thread(target=go) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(set(seen)) == 1
    assert seen[0] == mi.secret_path(svc._paths).read_text().strip()


@pytest.mark.safety("meshcore-identity")
def test_adopt_never_mints(tmp_path):
    # Updating or uninstalling a MeshCore that was never used must not create a key.
    svc = _svc(tmp_path)
    assert mi.adopt_identity(svc._paths, svc.meshcore_identity_candidates()) == ""
    assert not mi.secret_path(svc._paths).exists()


@pytest.mark.safety("meshcore-identity")
def test_read_only_operations_create_no_key(tmp_path):
    svc = _svc(tmp_path)
    # a node name, so the dry-run start reaches its plan instead of the identity refusal
    assert svc.save_config_bundle("meshcore", values={"file_node_name": "TestNode"}).ok
    assert svc.status("meshcore").ok
    assert svc.start("meshcore", apply=False).ok
    r = svc.source_check("meshcore")
    assert not r.ok and r.data["counts"]["up_to_date"] == r.data["counts"]["behind"] == 0  # nothing installed
    assert svc.update("meshcore", apply=False).ok
    assert svc.uninstall("meshcore", apply=False).ok
    assert svc.clean("meshcore", apply=False).ok
    assert not mi.secret_path(svc._paths, rid="r2").exists()


@pytest.mark.safety("meshcore-identity")
def test_clean_purge_removes_the_identity_so_a_reinstall_is_a_new_node(tmp_path):
    # "Purge is purge" (maintainer, 2026-09-27): the key goes from config/secrets AND from the
    # generated config, so nothing is left for a reinstall to adopt the old identity from.
    svc = _svc(tmp_path)
    _generated_with_key(tmp_path, KEY)
    mi.ensure_identity(svc._paths, svc.meshcore_identity_candidates(), rid="r2")     # meshcore@r2's key (868)
    assert mi.secret_path(svc._paths, rid="r2").exists()
    res = svc.clean("meshcore", apply=True, purge=True)
    assert res.ok, res.details
    assert not mi.secret_path(svc._paths, rid="r2").exists()
    assert mi.adopt_identity(svc._paths, svc.meshcore_identity_candidates()) == ""


@pytest.mark.safety("meshcore-identity")
def test_uninstall_adopts_the_key_before_removing_the_source(tmp_path):
    svc = _svc(tmp_path)
    _generated_with_key(tmp_path, KEY)
    assert svc.uninstall("meshcore", apply=True).ok
    assert mi.secret_path(svc._paths, rid="r2").read_text().strip() == KEY


@pytest.mark.safety("meshcore-identity")
def test_a_destructive_op_refuses_on_an_invalid_key_rather_than_destroying_it(tmp_path):
    svc = _svc(tmp_path)
    gen = tmp_path / "config" / "files" / "r2" / "meshcore.toml"
    gen.parent.mkdir(parents=True, exist_ok=True)
    gen.write_text('[identity]\nkey = "nope"\n')
    res = svc.uninstall("meshcore", apply=True)
    assert not res.ok
    assert gen.exists(), "the file holding the (broken) identity must still be there"


# --------------------------------------------------------------------------- update_toml


@pytest.mark.contract
def test_a_set_key_absent_from_the_template_is_inserted():
    lat = FileParam(name="lat", key="lat", section="device.companion", kind="float",
                    hidden=True, omit_if_empty=True)
    out = update_toml(TEMPLATE, [lat], {"lat": LAT}, lambda s: s)
    assert f"lat = {LAT}" in out


@pytest.mark.contract
def test_an_empty_omit_if_empty_param_removes_a_stale_key_but_keeps_comments():
    # The live box had lat/lon hand-added to the template. Leaving them would keep
    # publishing a position after GPS was switched off.
    stale = TEMPLATE.replace('name = "NOCALL"', f'name = "NOCALL"\nlat = {LAT}\nlon = {LON}')
    lat = FileParam(name="lat", key="lat", section="device.companion", kind="float",
                    hidden=True, omit_if_empty=True)
    lon = FileParam(name="lon", key="lon", section="device.companion", kind="float",
                    hidden=True, omit_if_empty=True)
    out = update_toml(stale, [lat, lon], {"lat": "", "lon": ""}, lambda s: s)
    assert _coords(out) == []
    assert "# privatekey" in out, "a commented example is documentation, not a stale value"


@pytest.mark.contract
def test_a_missing_target_section_is_an_error():
    p = FileParam(name="lat", key="lat", section="device.companion", kind="float")
    with pytest.raises(ValueError, match="no section"):
        update_toml("[other]\na = 1\n", [p], {"lat": LAT}, lambda s: s)


@pytest.mark.contract
def test_the_result_is_validated_before_it_is_returned():
    p = FileParam(name="name", key="name", section="device.companion", kind="str")
    with pytest.raises(ValueError):
        update_toml('[device.companion]\nname = "x"\nbroken = [1,\n',
                    [p], {"name": "y"}, lambda s: s)


@pytest.mark.contract
def test_a_blank_ordinary_param_still_leaves_the_base_alone():
    # `frequency` blank means "let the preset own it" — not "delete the line".
    p = FileParam(name="txpower", key="txpower", section="interface.loraham868", kind="int")
    out = update_toml(TEMPLATE, [p], {"txpower": ""}, lambda s: s)
    assert "txpower = 14" in out


# --------------------------------------------------------------------------- position


def _tpv(lat=51.4779, lon=-0.0015, mode=3) -> bytes:
    """One gpsd TPV line. `mode` 0/1 means "no fix" — the case that must NOT read as a
    position, because gpsd emits it happily with lat/lon still present."""
    return (b'{"class":"TPV","mode":%d,"lat":%s,"lon":%s}\n'
            % (mode, str(lat).encode(), str(lon).encode()))


@pytest.mark.contract
def test_fixed_position_reaches_the_generated_config(tmp_path):
    svc = _svc(tmp_path)
    assert svc.set_gps(source="fixed", fixed_lat=LAT, fixed_lon=LON).ok
    pos, note = svc.meshcore_position("meshcore")
    # Normalised to a TOML-safe decimal, not the saved string (see the leading-zero case).
    assert note == ""
    assert (float(pos["lat"]), float(pos["lon"])) == (float(LAT), float(LON))
    svc.write_config_files("meshcore", position=pos)
    import tomllib
    doc = tomllib.loads(_generated(tmp_path))
    assert doc["gps"]["lat"] == pytest.approx(float(LAT))
    assert doc["gps"]["lon"] == pytest.approx(float(LON))


@pytest.mark.contract
def test_use_gps_off_omits_coordinates_and_clears_a_stale_pair(tmp_path):
    svc = _svc(tmp_path)
    # A previous generation left a stale pair in the generated file.
    gen = tmp_path / "config" / "files" / "r2" / "meshcore.toml"
    gen.parent.mkdir(parents=True, exist_ok=True)
    assert svc.set_gps(source="fixed", fixed_lat=LAT, fixed_lon=LON).ok
    svc.write_config_files("meshcore", position={"lat": LAT, "lon": LON})
    assert _coords(_generated(tmp_path)) != []
    assert svc.save_stack_config("meshcore", {"use_gps": "off"}).ok
    pos, note = svc.meshcore_position("meshcore")
    assert (pos, note) == ({}, "")
    svc.write_config_files("meshcore", position=pos)
    assert _coords(_generated(tmp_path)) == []


@pytest.mark.safety("meshcore-position")
def test_saved_and_override_coordinates_are_ignored(tmp_path):
    # Controller-owned: only the resolved global plan may put a position on the air.
    svc = _svc(tmp_path)
    assert svc.set_gps(source="off").ok
    assert svc.save_stack_config("meshcore", {"file_lat": "99.9", "file_lon": "88.8"}).ok
    pos, _ = svc.meshcore_position("meshcore")
    svc.write_config_files("meshcore", position=pos,
                           overrides={"lat": "12.3", "lon": "45.6"})
    assert _coords(_generated(tmp_path)) == []


def test_start_plan_takes_the_position_decision_like_the_apply(tmp_path, monkeypatch):
    # CR1-7: an unusable position refused the apply only; the plan said "ok". Both now take it
    # at the same point — before the firewall gate, which refuses here too.
    svc = _svc(tmp_path)
    assert svc.save_config_bundle("meshcore", values={"file_node_name": "TestNode"}).ok
    monkeypatch.setattr(svc, "meshcore_position",
                        lambda t, inst=None: (None, "the global position source is not usable: x"))
    monkeypatch.setattr(svc, "firewall_gate_stack_start",
                        lambda *a, **k: (False, "Firewall changes pending", []))
    plan = svc.start("meshcore", apply=False)
    applied = svc.start("meshcore", apply=True)
    assert plan.ok is False and applied.ok is False
    assert plan.summary == applied.summary
    assert "not usable" in plan.summary
    assert "lhpc status meshcore" in plan.next_commands


@pytest.mark.contract
def test_a_live_gpsd_source_is_served_by_the_bridge_not_a_snapshot(tmp_path, fake_gpsd):
    """A live source feeds the node continuously, so its position follows the box. Writing
    a snapshot as well would leave a stale pair for it to revert to the moment the feed
    aged out — defeating the staleness clearing on both sides."""
    srv = fake_gpsd(json_lines=[_tpv()])
    svc = _svc(tmp_path)
    assert svc.set_gps(source="gpsd", host="127.0.0.1", port=srv.port).ok
    assert svc.meshcore_position("meshcore") == ({}, "")


@pytest.mark.contract
def test_a_live_source_runs_the_meshcore_gps_bridge(tmp_path, fake_gpsd):
    srv = fake_gpsd(json_lines=[_tpv()])
    svc = _svc(tmp_path)
    assert svc.set_gps(source="gpsd", host="127.0.0.1", port=srv.port).ok
    order = [c.id for _s, c in (svc._run_order("meshcore") or ())]
    assert "meshcore-gps" in order


@pytest.mark.contract
def test_a_fixed_source_runs_no_bridge(tmp_path):
    """Static coordinates need no feed to keep alive."""
    svc = _svc(tmp_path)
    assert svc.set_gps(source="fixed", fixed_lat=LAT, fixed_lon=LON).ok
    order = [c.id for _s, c in (svc._run_order("meshcore") or ())]
    assert "meshcore-gps" not in order


@pytest.mark.contract
def test_use_gps_off_runs_no_bridge_and_writes_no_device(tmp_path, fake_gpsd):
    srv = fake_gpsd(json_lines=[_tpv()])
    svc = _svc(tmp_path)
    assert svc.set_gps(source="gpsd", host="127.0.0.1", port=srv.port).ok
    assert svc.save_stack_config("meshcore", {"use_gps": "off"}).ok
    order = [c.id for _s, c in (svc._run_order("meshcore") or ())]
    assert "meshcore-gps" not in order
    svc.write_config_files("meshcore", position={})
    assert "position.sock" not in _generated(tmp_path)


@pytest.mark.contract
def test_a_live_source_writes_the_bridge_position_socket(tmp_path, fake_gpsd):
    """A live source is consumed through the bridge's position feed; the generated
    config must point at that socket, never at the real receiver."""
    srv = fake_gpsd(json_lines=[_tpv()])
    svc = _svc(tmp_path)
    assert svc.set_gps(source="gpsd", host="127.0.0.1", port=srv.port).ok
    svc.write_config_files("meshcore", position={})
    text = _generated(tmp_path)
    assert "socket" in text
    assert "state/r2/gps/meshcore/position.sock" in text            # K7: meshcore@r2's own feed (was the shared one)
    assert "position.sock" in text


@pytest.mark.parametrize("lat,lon", [("007.6", "51.4779"), ("51.4779", "007.6"),
                                     ("5.", "0.5"), (".5", "-.25"), ("051.4779", "0")])
def test_a_valid_fixed_position_never_produces_invalid_toml(tmp_path, lat, lon):
    # REVIEW-FOUND: `[gps]` validates coordinates with float(), which accepts forms TOML
    # rejects — a European `fixed_lon = "007.6"` is a perfectly good position and an invalid
    # TOML number. Written through verbatim it failed config generation with an opaque
    # "generated TOML is invalid" and blocked every MeshCore start.
    svc = _svc(tmp_path)
    res = svc.set_gps(source="fixed", fixed_lat=lat, fixed_lon=lon)
    assert res.ok, res.summary                    # every case is a valid position
    pos, note = svc.meshcore_position("meshcore")
    assert pos, note
    writes = svc.write_config_files("meshcore", position=pos)
    assert [w.status for w in writes] == ["written"], [w.detail for w in writes]
    import tomllib
    doc = tomllib.loads(_generated(tmp_path))
    assert doc["gps"]["lat"] == pytest.approx(float(lat))
    assert doc["gps"]["lon"] == pytest.approx(float(lon))


@pytest.mark.safety("meshcore-identity")
def test_an_unreadable_candidate_blocks_rather_than_minting_over_it(tmp_path):
    # REVIEW-FOUND: treating an unreadable candidate (symlinked leaf, swapped parent) as
    # "no key" falls through to minting — the exact silent rotation this module prevents.
    svc = _svc(tmp_path)
    gen = tmp_path / "config" / "files" / "r2" / "meshcore.toml"
    gen.parent.mkdir(parents=True, exist_ok=True)
    real = tmp_path / "elsewhere.toml"
    real.write_text(f'[identity]\nkey = "{KEY}"\n')
    gen.symlink_to(real)                                  # read_bytes is O_NOFOLLOW
    with pytest.raises(mi.MeshCoreIdentityError):
        mi.ensure_identity(svc._paths, svc.meshcore_identity_candidates())
    assert not mi.secret_path(svc._paths).exists()


@pytest.mark.safety("meshcore-identity")
def test_the_published_key_file_is_never_visible_half_written(tmp_path):
    # REVIEW-FOUND: creating the target first and writing into it afterwards leaves a window
    # where the racing loser reads an EMPTY file and reports a corrupt identity.
    from lhpc.core import runtime_fs
    p = tmp_path / "config" / "secrets" / "probe.key"
    runtime_fs.create_exclusive_bytes(svc_paths := Paths(runtime_root=tmp_path), p, b"x" * 64)
    assert p.read_bytes() == b"x" * 64
    with pytest.raises(FileExistsError):
        runtime_fs.create_exclusive_bytes(svc_paths, p, b"y" * 64)
    assert p.read_bytes() == b"x" * 64, "the loser must never overwrite the winner"
    assert not [q for q in p.parent.iterdir() if q.name.startswith(".")], "no temp left behind"    # rule-10: absence over a namespace; no value is compared by its prefix


@pytest.mark.safety("meshcore-position")
def test_other_stacks_are_untouched(tmp_path, fake_gpsd):
    srv = fake_gpsd(silent=True)
    svc = _svc(tmp_path)
    assert svc.set_gps(source="gpsd", host="127.0.0.1", port=srv.port).ok
    assert svc.meshcore_position("meshtastic") == ({}, "")


@pytest.mark.safety("meshcore-position")
def test_a_dry_run_start_does_no_gps_io(tmp_path, fake_gpsd):
    srv = fake_gpsd(json_lines=[_tpv()])
    svc = _svc(tmp_path)
    assert svc.set_gps(source="gpsd", host="127.0.0.1", port=srv.port).ok
    # a node name, so the dry run reaches the position step instead of the identity refusal
    assert svc.save_config_bundle("meshcore", values={"file_node_name": "TestNode"}).ok
    assert svc.start("meshcore", apply=False).ok
    assert srv.connections == 0


# --------------------------------------------------------------------------- optional


def _snapshot(svc, states: dict):
    mc = next(s for s in svc.stacks() if s.id == "meshcore")
    snap = Snapshot(runtime_root_exists=True)
    ss = StackStatus(stack=mc)
    for comp in mc.components:
        ss.components[comp.id] = ComponentStatus(
            comp.id, run_state=states.get(comp.id, RunState.NOT_APPLICABLE))
    snap.stacks.append(ss)
    return snap, ss


@pytest.mark.contract
def test_an_absent_optional_component_does_not_sink_the_stack_badge(tmp_path):
    # Live find: the whole stack rolled up "not-installed" although the node was
    # installed and merely stopped — only the never-cloned optional GUI was missing.
    svc = _svc(tmp_path)
    snap, ss = _snapshot(svc, {"meshcore-node": RunState.STOPPED,
                               "meshcore-webui": RunState.NOT_INSTALLED,
                               "meshcore-cli": RunState.STOPPED})
    assert rollup_states(snap)["meshcore"] == "stopped"
    assert ss.components["meshcore-webui"].run_state is RunState.NOT_INSTALLED, \
        "the component itself must stay truthful"


@pytest.mark.contract
def test_a_missing_mandatory_component_still_sinks_the_badge(tmp_path):
    svc = _svc(tmp_path)
    snap, _ = _snapshot(svc, {"meshcore-node": RunState.NOT_INSTALLED,
                              "meshcore-webui": RunState.NOT_INSTALLED,
                              "meshcore-cli": RunState.STOPPED})
    assert rollup_states(snap)["meshcore"] == "not-installed"


@pytest.mark.safety("optional-visibility")
@pytest.mark.parametrize("state", [RunState.FAILED, RunState.DEGRADED])
def test_an_installed_optional_component_is_never_hidden(tmp_path, state):
    # Only NEVER-INSTALLED optionals are excused. A broken one that IS installed is news.
    svc = _svc(tmp_path)
    snap, _ = _snapshot(svc, {"meshcore-node": RunState.RUNNING,
                              "meshcore-webui": state,
                              "meshcore-cli": RunState.STOPPED})
    assert rollup_states(snap)["meshcore"] == state.value


@pytest.mark.contract
def test_building_a_stack_skips_an_absent_optional_component(tmp_path):
    # Before: Popen got a cwd that does not exist -> rc 127, "Build FAILED".
    # The build-DEPENDENCY preflight fires first on a bare runtime, so seed that one checkout to
    # reach the missing-SOURCE preflight this test is about; without it the build refused earlier
    # and the assertion below was satisfied by a summary that never mentioned any component.
    svc = _svc(tmp_path)
    (tmp_path / "src" / "openhop-repeater").mkdir(parents=True)
    res = svc.build("meshcore", apply=True)
    assert not res.ok and "meshcore-node is not installed" in res.summary
    assert "meshcore-webui" not in res.summary, \
        "an absent OPTIONAL component is skipped, never a reason to refuse the stack"


@pytest.mark.contract
def test_building_an_absent_component_by_name_is_refused_as_not_installed(tmp_path):
    svc = _svc(tmp_path)
    res = svc.build("meshcore-webui", apply=True)
    assert not res.ok
    assert "not installed" in res.summary


@pytest.mark.contract
def test_source_check_does_not_fail_a_stack_for_an_absent_optional(tmp_path):
    svc = _svc(tmp_path)
    res = svc.source_check("meshcore")
    assert "meshcore-webui" in " ".join(res.details or ()), \
        "the skipped component stays visible in the result"
    assert "meshcore-webui" in (res.data or {}).get("excused", [])


# --------------------------------------------------------------------------- daemon


@pytest.mark.contract
def test_meshcore_daemon_defaults_match_what_the_pin_applies():
    # The pinned presets all apply POWER=14 / PREAMBLE=16; declaring 20/8 made the daemon
    # start on values the app immediately overwrote.
    from lhpc.core import daemon_params
    assert daemon_params.default_value("meshcore", "868", "POWER") == "14"
    assert daemon_params.default_value("meshcore", "868", "PREAMBLE") == "16"


def test_the_plugins_switch_renders_into_the_repeater_table(tmp_path):
    """The dashboard's plugin manager is a Repeater-group setting, strict on|off, default on:
    the generated meshcore.toml carries `plugins = "on"` under [repeater], and the saved value
    follows it. The host validates the literal; LHPC never writes anything else."""
    svc = _svc(tmp_path)
    svc.write_config_files("meshcore")
    gen = _generated(tmp_path)
    rep = gen.split("[repeater]", 1)[1]
    assert '\nplugins = "on"\n' in rep
    fld = next(f for f in svc.config_param_fields("meshcore") if f["name"] == "plugins")
    res = svc.save_config_bundle("meshcore", values={f"file_{fld['key']}": "off"}, band="")
    assert res.ok, res.summary
    svc.write_config_files("meshcore")
    assert '\nplugins = "off"\n' in _generated(tmp_path).split("[repeater]", 1)[1]


# --- meshcore-cli builds against a pinned dependency closure --------------------------------------

# What `pip install .` of meshcore-cli 6d8dade (v1.6.20-2) resolved in a clean venv (Python 3.11 and 3.13, the
# 3.11-only typing_extensions included) — recorded by hand when the constraints file was generated.
# The file must pin every one of them, or pip is free to pick that package's newest release.
MESHCORE_CLI_RESOLVED = {
    "bleak", "certifi", "charset-normalizer", "dbus-fast", "idna", "ifaddr", "meshcore", "prompt-toolkit",
    "pycayennelpp", "pycryptodome", "pyserial", "pyserial-asyncio-fast", "requests",
    "typing-extensions", "urllib3", "wcwidth", "zeroconf",
}


def _pins(name):
    from lhpc.core.assets import asset_path
    out = {}
    for line in asset_path(name).read_text().splitlines():
        if line.strip() and not line.startswith("#"):
            pkg, sep, ver = line.partition("==")
            assert sep and ver.strip(), f"{name}: not an exact pin: {line!r}"
            out[pkg.strip().lower().replace("_", "-")] = ver.strip()
    return out


def test_meshcore_cli_builds_against_its_constraints_closure(tmp_path):
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    comp = next(c for s in svc.stacks() for c in s.components if c.id == "meshcore-cli")
    pip = next(s["argv"] for s in comp.build_steps if s["argv"][0] == ".venv/bin/pip")
    assert pip == [".venv/bin/pip", "install", "--prefer-binary",
                   "-c", "{asset}/meshcore-cli-constraints.txt", "."]
    pins = _pins("meshcore-cli-constraints.txt")
    assert MESHCORE_CLI_RESOLVED <= set(pins), MESHCORE_CLI_RESOLVED - set(pins)
    # One cached dbus-fast wheel serves both MeshCore venvs.
    assert pins["dbus-fast"] == _pins("meshcore-webui-constraints.txt")["dbus-fast"]


def test_the_meshcore_build_installs_pinned_radio_packages(tmp_path):
    # openHop needs both to drive an SX1262 itself; its core names them only in an extra.
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    comp = next(c for s in svc.stacks() for c in s.components if c.id == "meshcore-node")
    pip = next(s["argv"] for s in comp.build_steps
               if "{asset}/openhop-repeater-constraints.txt" in s["argv"])
    assert pip[:4] == [".venv/bin/pip", "install", "-c", "{asset}/openhop-repeater-constraints.txt"]
    asked = {a.lower().replace("_", "-") for a in pip[4:]}
    assert {"python-periphery", "pyusb"} <= asked
    assert asked <= set(_pins("openhop-repeater-constraints.txt"))


def test_manual_command_carries_saved_settings(tmp_path):
    # The copy-paste command of an interactive component comes from the SAME spec as a start: the
    # saved Settings, not the manifest defaults (it printed `-p 5000` and no `-D` after a save).
    svc = _svc(tmp_path)
    assert svc.save_config_bundle("meshcore", values={"port": "5005", "debug": "true"}).ok
    cmd = svc.manual_start_command(svc.stack("meshcore").component("meshcore-cli"))
    cmd = cmd.split("&&", 1)[1].split(";", 1)[0].split()      # the meshcli argv itself
    assert cmd[cmd.index("-p") + 1] == "5005"
    assert "-D" in cmd


def test_g1_k4b_2_two_instances_never_adopt_one_shared_base_key(tmp_path):
    # A base a runtime file can hold a key (an operator's pinned template); it is one file for every radio, so an
    # instance adopts only its own generated file: meshcore@r2 and meshcore@r4 mint two keys, neither the base's.
    import radios_fixture
    from lhpc.core import manifest, radios
    from lhpc.core.commands import Instance
    src = manifest.default_manifest_path().read_text()
    assert src.count('base = "{asset}/bases/meshcore.toml"') == 1
    man = tmp_path / "manifest.toml"
    man.write_text(src.replace('base = "{asset}/bases/meshcore.toml"', 'base = "{runtime}/config/pinned-meshcore.toml"'))
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    shipped = (manifest.default_manifest_path().parent / "bases" / "meshcore.toml").read_text()
    assert shipped.count("[identity]\n") == 1
    (tmp_path / "config" / "pinned-meshcore.toml").write_text(shipped.replace("[identity]\n", f'[identity]\nkey = "{KEY}"\n'))
    radios_fixture.write(tmp_path, (radios.Radio("r2", "a", "uputronics", "868", ce="ce0"),
                                    radios.Radio("r4", "b", "uputronics", "868", ce="ce1")))
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path), manifest_path=man)
    base = tmp_path / "config" / "pinned-meshcore.toml"
    assert base not in svc.meshcore_identity_candidates(Instance("r2")) + svc.meshcore_identity_candidates(Instance("r4"))
    for rid in ("r2", "r4"):
        assert all(w.status == "written" for w in svc.write_config_files("meshcore", "868", inst=Instance(rid)))
    keys = {rid: mi.secret_path(svc._paths, rid=rid).read_text().strip() for rid in ("r2", "r4")}
    assert keys["r2"] != keys["r4"] and KEY not in keys.values(), keys
