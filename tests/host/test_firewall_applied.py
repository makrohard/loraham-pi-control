"""A21 (PLAN-FW-v4 §1, §2, §5): the gates decide on the APPLIED firewall. Once a hardware's apply ran, a start, a
Webserver Apply and the boot gate pass for every scope the applied candidate has a row for, whatever else was saved
since; source CIDRs and the direct-access tick follow the applied firewall until the next apply (his word). The applied
evidence is the helper's own snapshot + receipt: here written by the REAL helper (`op_apply` over a fake nft) at the
LHPC_FW_PATH_PREFIX layout, read by the controller through its real readers — firewall_status is never mocked."""

from __future__ import annotations

import json
import os
import re

import pytest

import settings_fixture
from lhpc.adapters.cli import main as cli
from lhpc.core import config as cfgmod
from lhpc.core import firewall as fw
from lhpc.core import firewall_helper as fh
from lhpc.core import open_network, proxy_rerender, radios
from lhpc.core import service_firewall as sf
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.service_base import ActionResult
from lhpc.core.services import ControllerService
from firewall_fixture import (
    _REAL_OWNER, NOT_COVERED, R1, R2, R3, Lab, _apply_cmds, _boot, _box, _candidate, _ep, _gate, _kiss,
    _nginx_stubs, _remote_console, _start, _Sys,
)


# --- passes: a radio added after the apply needs no apply for what the applied firewall covers (red on 085034cf) ---

def test_a_configured_radios_stack_starts_after_another_radio_is_added(tmp_path, monkeypatch):
    # red on 085034cf (evidence-v1/m4): adding r3 changed the intent, so meshtastic@r1 was refused "changes pending"
    lab = _box(tmp_path, monkeypatch, console=False)
    lab.radios((R1, R2, R3))
    svc = lab.svc()
    assert not svc.firewall_status()["config_ok"]                       # the saved intent differs: r3's rows
    for rid in ("r1", "r2"):
        assert _gate(svc, "meshtastic", rid) == (True, "", [])            # the gate itself allows it
        res = _start(svc, "meshtastic", rid)                              # and the public plan is not refused by it
        assert (res.data or {}).get("firewall_gate") != "pending", res.summary
    ok, msg, cmds = _gate(svc, "meshtastic", "r3")                        # r3 waits for its own apply
    assert not ok and msg == NOT_COVERED, msg
    assert cmds == _apply_cmds(lab)
    assert lab.apply() == fh.EXIT_OK                                      # r3's apply: one per hardware
    assert _gate(lab.svc(), "meshtastic", "r3")[0]


def test_webserver_apply_passes_after_a_radio_is_added(tmp_path, monkeypatch):
    # red on 085034cf: `webserver apply` with the console remote was refused after an unrelated radio was added
    lab = _box(tmp_path, monkeypatch)
    lab.radios((R1, R2, R3))
    svc = lab.svc()
    applied = _nginx_stubs(monkeypatch, svc)
    r = svc.webserver_apply()
    assert r.ok and applied == [1], r.summary
    assert not svc.webserver_apply_pending()


def test_the_boot_gate_keeps_the_console_remote_after_a_radio_is_added(tmp_path, monkeypatch):
    # red on 085034cf: the next boot started the console LOOPBACK-ONLY after a radio was added without an apply
    lab = _box(tmp_path, monkeypatch)
    lab.radios((R1, R2, R3))
    summary, bind = _boot(monkeypatch, lab.svc())
    assert "remote listener allowed" in summary and bind is None, summary


def test_the_deferred_apply_and_the_watchdog_complete_on_the_applied_firewall(tmp_path, monkeypatch):
    # A Webserver Apply refused before the console's apply completes once that apply ran, though r3 was added since.
    lab = Lab(tmp_path, monkeypatch, (R1, R2))
    assert lab.apply() == fh.EXIT_OK                                      # applied with the console local
    _remote_console(lab)
    svc = lab.svc()
    applied = _nginx_stubs(monkeypatch, svc)
    assert not svc.webserver_apply().ok and svc.webserver_apply_pending()
    assert svc.webserver_apply_complete_pending() is None                 # not applied yet: nothing to complete
    assert lab.apply() == fh.EXIT_OK
    lab.radios((R1, R2, R3))
    svc._invalidate_config()
    assert svc.webserver_apply_complete_pending().ok and applied == [1]


# --- passes by his contract: CIDRs and the tick follow the applied firewall --------------------------------------

@pytest.mark.parametrize("change", [
    {"kiss_bind": "192.168.178.128/25"},                                 # narrowed
    {"kiss_bind": "192.168.0.0/16"},                                     # widened
    {"kiss_bind": ""},                                                   # any source
])
def test_a_source_cidr_change_on_an_applied_row_takes_effect_with_the_apply(tmp_path, monkeypatch, change):
    lab = Lab(tmp_path, monkeypatch, (R1, R2))
    _kiss(lab.svc(), {"kiss_host": "0.0.0.0", "kiss_bind": "192.168.178.0/24"})
    assert lab.apply() == fh.EXIT_OK
    svc = lab.svc()
    _kiss(svc, change)
    assert not svc.firewall_status()["config_ok"]
    assert _gate(svc, "kiss", "r1")[0]


@pytest.mark.parametrize("tick", [True, False])
def test_a_direct_access_tick_or_untick_takes_effect_with_the_apply(tmp_path, monkeypatch, tick):
    lab = Lab(tmp_path, monkeypatch, (R1, R2))
    svc = lab.svc()
    _kiss(svc, {"kiss_host": "0.0.0.0"})
    rid = next(e["id"] for e in svc.firewall_candidate()["endpoints"] if e["id"].startswith("loraham-kiss-tnc-r1"))
    assert svc.firewall_configure(allow_endpoints=[] if tick else [rid]).ok
    assert lab.apply() == fh.EXIT_OK
    svc = lab.svc()
    assert svc.firewall_configure(allow_endpoints=[rid] if tick else []).ok
    assert not svc.firewall_status()["config_ok"] and _gate(svc, "kiss", "r1")[0]


# --- refused: what the applied firewall has no row for, or a policy it does not carry ----------------------------

@pytest.mark.parametrize("values", [
    {"kiss_port": "9002"},                                                # changed port
    {"kiss_host": "192.168.178.5"},                                       # changed bind address
    {"kiss_host": "::"},                                                  # changed family
])
def test_a_changed_listener_key_is_refused_until_its_apply(tmp_path, monkeypatch, values):
    lab = Lab(tmp_path, monkeypatch, (R1, R2))
    _kiss(lab.svc(), {"kiss_host": "0.0.0.0", "kiss_port": "9001"})
    assert lab.apply() == fh.EXIT_OK
    svc = lab.svc()
    assert _gate(svc, "kiss", "r1")[0]                                    # anchor: the applied listener passes
    _kiss(svc, values)
    ok, msg, _cmds = _gate(svc, "kiss", "r1")
    assert not ok and msg == NOT_COVERED, msg


def test_a_loopback_listener_bound_to_the_network_is_refused_until_its_apply(tmp_path, monkeypatch):
    lab = _box(tmp_path, monkeypatch, console=False)                      # kiss loopback when applied: no row
    svc = lab.svc()
    _kiss(svc, {"kiss_host": "0.0.0.0"})
    ok, msg, _cmds = _gate(svc, "kiss", "r1")
    assert not ok and msg == NOT_COVERED, msg
    assert _gate(svc, "meshtastic", "r1")[0]                              # anchor: an applied listener passes


def _firewall_extra(lab):
    cfgmod.save_firewall_config(Paths(runtime_root=lab.root), open_ports=[
        {"name": "Test", "port": "5555", "proto": "tcp", "from": "10.0.0.0/8", "on": True}])


@pytest.mark.parametrize("change", ["mode", "extra_allow", "invalid"])
def test_a_policy_the_applied_firewall_does_not_carry_waits_for_its_apply(tmp_path, monkeypatch, change):
    # mode: compatibility is never credited as secure-default; extra_allow takes effect with its apply; an invalid
    # saved candidate refuses and says why (here 150 open-port entries, over MAX_EXTRA_ALLOW: no key of any row changes)
    lab = _box(tmp_path, monkeypatch)
    svc = lab.svc()
    applied = _nginx_stubs(monkeypatch, svc)
    assert _gate(svc, "meshtastic", "r1")[0] and svc.webserver_apply().ok   # anchor
    if change == "mode":
        assert svc.firewall_configure(mode="compatibility").ok
    elif change == "extra_allow":
        _firewall_extra(lab)
    else:
        cfgmod.save_firewall_config(svc._paths, open_ports=[
            {"name": f"Wide {i}", "port": str(6000 + i), "proto": "tcp", "on": True,
             "from": ",".join(f"10.{i}.{n}.0/24" for n in range(30))} for i in range(5)])
    svc._invalidate_config()
    ok, msg, _cmds = _gate(svc, "meshtastic", "r1")
    said, _, why = msg.partition(" LHPC cannot build the rules")
    assert not ok and "changes pending" in said, msg
    assert ("extra_allow: too many entries" in why) is (change == "invalid"), msg
    r = svc.webserver_apply()
    assert not r.ok and "Firewall changes pending" in r.summary and applied == [1]


@pytest.fixture
def decide(tmp_path, monkeypatch):
    """The ONE gate decision over one launch scope, with `applied` rows as the applied evidence and `saved` rows as the
    saved candidate: the behaviour, not the row helper's signature (G1-FW-A21-RE2 NOTE)."""
    (tmp_path / "config").mkdir(exist_ok=True)
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))

    def cand(rows):
        return {"schema": fw.CANDIDATE_SCHEMA, "mode": "secure-default", "endpoints": rows, "proxy_ingress": [],
                "ap": {"enabled": False, "interface": "", "cidr": ""}, "extra_allow": []}

    def run(sc, applied, saved):
        monkeypatch.setattr(svc, "_fw_applied_candidate", lambda: cand(applied))
        return svc._fw_gate_decision(listeners=[sc], st={"candidate": cand(saved), "config_ok": False,
                                                         "live_ok": False}) == ""
    return run


def test_an_unmapped_listener_never_has_a_row(decide):
    sc = {"id": "x.tcp-1", "proto": "tcp", "family": "dual", "addr": "*", "port": 1, "band": "", "_unmapped": True}
    row = {k: sc[k] for k in ("id", "proto", "family", "addr", "port", "band")}
    assert not decide(sc, [row], [row])
    assert decide({**sc, "_unmapped": False}, [row], [row])   # anchor


def test_a_band_agnostic_row_never_covers_a_band_whose_scope_diverged(tmp_path, monkeypatch):
    # G1-FW-A21 B1 (dropped on this proof): an applied row with band="" exists only while the scope is the same on
    # every band. Here kiss is applied with one scope on both radios' bands (433: r1, 868: r2), every row band="";
    # then the 868 band's saved scope diverges (its port): that band's listener has no applied row and is REFUSED
    # until the next apply, while the unchanged 433 band still starts.
    lab = Lab(tmp_path, monkeypatch, (R1, R2))
    for rid in ("r1", "r2"):
        _kiss(lab.svc(), {"kiss_host": "0.0.0.0", "kiss_port": "9001"}, rid=rid)
    assert lab.apply() == fh.EXIT_OK
    kiss = [e for e in lab.snapshot()["candidate"]["endpoints"] if e["id"].startswith("loraham-kiss-tnc")]
    assert len(kiss) == 2 and {e["band"] for e in kiss} == {""}         # the band-agnostic rows are in play
    svc = lab.svc()
    assert _gate(svc, "kiss", "r2")[0]                                    # anchor: before the divergence it passes
    _kiss(svc, {"kiss_port": "9002"}, rid="r2")
    ok, msg, _cmds = _gate(svc, "kiss", "r2")
    assert not ok and msg == NOT_COVERED, msg
    assert _gate(svc, "kiss", "r1")[0]
    assert lab.apply() == fh.EXIT_OK and _gate(lab.svc(), "kiss", "r2")[0]   # its apply covers it


@pytest.mark.parametrize("field, value", [("auth", "password"), ("deny_default", True), ("addr", "192.0.2.7"),
                                          ("family", "dual"), ("proto", "udp")])
def test_one_field_of_one_bands_row_not_as_applied_is_refused_until_its_apply(tmp_path, monkeypatch, field, value):
    # G1-FW-A21 B1 (strict) through the start gate: the 868 band's (r2's) kiss row differs from the applied one in ONE
    # field, so it is refused until its apply; r1 (433) still starts. The applied side is the real evidence with that
    # one field changed (auth and deny come from the manifest, so no saved setting can change them on one band).
    lab = Lab(tmp_path, monkeypatch, (R1, R2))
    for rid in ("r1", "r2"):
        _kiss(lab.svc(), {"kiss_host": "0.0.0.0"}, rid=rid)
    assert lab.apply() == fh.EXIT_OK
    svc = lab.svc()
    real = svc._fw_applied_candidate()
    assert _gate(svc, "kiss", "r2")[0] and _gate(svc, "kiss", "r1")[0]   # anchor: both covered as applied
    other = json.loads(json.dumps(real))
    next(e for e in other["endpoints"] if e["id"].startswith("loraham-kiss-tnc-r2"))[field] = value
    monkeypatch.setattr(svc, "_fw_applied_candidate", lambda: other)
    ok, msg, _cmds = _gate(svc, "kiss", "r2")
    assert not ok and msg == NOT_COVERED, msg
    assert _gate(svc, "kiss", "r1")[0]
    monkeypatch.setattr(svc, "_fw_applied_candidate", lambda: real)        # its apply: the evidence as saved
    assert _gate(svc, "kiss", "r2")[0]


BASE_SCOPE = {"id": "kiss.kc.tcp-8001", "proto": "tcp", "family": "ipv4", "addr": "*", "port": 9001,
              "allow_cidrs": [], "deny": False, "auth": "none", "loopback": False}


@pytest.mark.parametrize("field, value, covered", [
    ("port", 9002, False), ("addr", "192.0.2.7", False), ("family", "dual", False), ("auth", "password", False),
    ("deny", True, False), ("allow_cidrs", ["10.0.0.0/8"], True)])
def test_the_templates_band_agnostic_row_covers_no_band_whose_scope_diverged(decide, field, value, covered):
    # G1-FW-A21 B1 (strict, the coordinator's DEC): applied with one scope on both bands (one row band=""), then ONE
    # field of the 868 band's scope changes: through the real row builder the 868 band now has its own row, which equals
    # no applied row: refused until its apply. Only the source CIDRs follow the applied firewall (his word).
    import types
    stk = types.SimpleNamespace(id="kiss", components=())
    applied = {"endpoints": fw.endpoint_rows(stk, ("433", "868"), lambda band, inst: dict(BASE_SCOPE), set())}
    assert [e["band"] for e in applied["endpoints"]] == [""]
    saved = {"endpoints": fw.endpoint_rows(stk, ("433", "868"), lambda band, inst: {
        **BASE_SCOPE, **({field: value} if band == "868" else {})}, set())}
    def launch(band):
        e = next(r for r in saved["endpoints"] if r["band"] in (band, ""))
        return {k: e[k] for k in ("id", "proto", "family", "addr", "port")} | {"band": band}
    assert decide(launch("868"), applied["endpoints"], saved["endpoints"]) is covered
    assert decide(launch("433"), applied["endpoints"], saved["endpoints"])                  # the other band still starts


def test_another_instances_row_at_the_same_port_is_no_row(decide):
    # second read X13: the key names the endpoint id; another instance's row with the same proto/family/address/port/
    # band never serves a newcomer at that port (it would carry the old instance's CIDRs and tick)
    sc = {"id": "loraham-kiss-tnc-r3.tcp-8001", "proto": "tcp", "family": "ipv4", "addr": "*", "port": 9001, "band": ""}
    row = {**sc, "id": "loraham-kiss-tnc-r1.tcp-8001"}
    assert not decide(sc, [row], [row, {**sc}])
    assert decide(sc, [row, {**sc}], [row, {**sc}])   # anchor: its own id


def test_an_applied_row_covers_a_band_only_with_its_identical_scope(decide):
    # strict (G1-FW-A21 B1): the band LABEL is not compared (nft holds the scope's rule, not the band's); every field
    # the row carries is, except the CIDRs and the tick that follow the apply
    sc = {"id": "a.tcp-1", "proto": "tcp", "family": "ipv4", "addr": "*", "port": 1, "band": "433"}
    row = {**{k: sc[k] for k in ("id", "proto", "family", "addr", "port")}, "allow_cidrs": [], "selected": False,
           "deny_default": False, "auth": "none"}
    for band in ("433", ""):
        saved = {"endpoints": [{**row, "band": band}]}
        assert decide(sc, [{**row, "band": "868"}], saved["endpoints"])
        assert decide(sc, [{**row, "band": "868", "allow_cidrs": ["10.0.0.0/8"], "selected": True}],
                      saved["endpoints"])
        for field, value in (("auth", "password"), ("deny_default", True)):
            assert not decide(sc, [{**row, "band": "868", field: value}], saved["endpoints"])


@pytest.mark.parametrize("bind", ["192.168.178.5", "::"])
def test_the_console_on_another_address_or_family_waits_for_its_apply(tmp_path, monkeypatch, bind):
    lab = _box(tmp_path, monkeypatch)
    _remote_console(lab, bind=bind)                                       # same port 8443, another scope
    svc = lab.svc()
    _nginx_stubs(monkeypatch, svc)
    assert not svc.webserver_apply().ok
    summary, promoted = _boot(monkeypatch, svc)
    assert "LOOPBACK-ONLY" in summary and promoted == "127.0.0.1"


# --- refused, evidence: the applied evidence counts only when the helper's files prove it ------------------------

def _tamper_snapshot(lab, edit):
    snap = lab.snapshot()
    edit(snap)
    lab.write(fw.SNAPSHOT_DEST, snap)


def _tamper_receipt(lab, **over):
    with open(fw.RECEIPT_PATH) as f:
        r = json.load(f)
    lab.write(fw.RECEIPT_PATH, {**r, **over})


TAMPER = {
    "intent-hash": lambda lab: _tamper_snapshot(lab, lambda s: s["candidate"]["endpoints"].pop()),
    "model-hash": lambda lab: _tamper_snapshot(lab, lambda s: s["model"]["rules"].pop()),
    "snapshot-key-missing": lambda lab: _tamper_snapshot(lab, lambda s: s.pop("integration_rev")),
    "snapshot-old-helper": lambda lab: _tamper_snapshot(lab, lambda s: s.update(integration_rev="OLD")),
    "snapshot-old-protocol": lambda lab: _tamper_snapshot(lab, lambda s: s.update(protocol=fh.PROTOCOL_VERSION - 1)),
    "receipt-other-intent": lambda lab: _tamper_receipt(lab, intent_hash="0" * 64),
    "snapshot-invalid-json": lambda lab: lab.write(fw.SNAPSHOT_DEST, "{not json"),
    "snapshot-group-writable": lambda lab: os.chmod(fw.SNAPSHOT_DEST, 0o664),
    "receipt-other-boot": lambda lab: _tamper_receipt(lab, boot_id="another-boot"),
    "receipt-not-verified": lambda lab: _tamper_receipt(lab, verdict="mismatch"),
    "receipt-error": lambda lab: _tamper_receipt(lab, verdict="error"),
    "receipt-stale-helper": lambda lab: _tamper_receipt(lab, integration_rev="STALE-REV"),
    "journal-present": lambda lab: lab.write(fw.JOURNAL_DEST, {"op": "apply", "phase": "begin"}, 0o600),
}


@pytest.mark.parametrize("how", sorted(TAMPER))
def test_the_applied_evidence_counts_only_when_the_helpers_files_prove_it(tmp_path, monkeypatch, how):
    lab = _box(tmp_path, monkeypatch, console=False)
    lab.radios((R1, R2, R3))
    assert _gate(lab.svc(), "meshtastic", "r1")[0]                        # anchor: the evidence counts
    TAMPER[how](lab)
    ok, msg, _cmds = _gate(lab.svc(), "meshtastic", "r1")
    assert not ok, how


def test_a_snapshot_symlink_or_one_over_the_bound_is_not_evidence(tmp_path, monkeypatch):
    lab = _box(tmp_path, monkeypatch, console=False)
    lab.radios((R1, R2, R3))
    svc = lab.svc()
    assert svc._fw_applied_candidate() is not None                        # anchor
    monkeypatch.setattr(fw, "MAX_SNAPSHOT_BYTES", os.path.getsize(fw.SNAPSHOT_DEST) - 1)
    assert svc._fw_applied_candidate() is None
    monkeypatch.setattr(fw, "MAX_SNAPSHOT_BYTES", 8 * 1024 * 1024)
    real = fw.SNAPSHOT_DEST + ".real"
    os.rename(fw.SNAPSHOT_DEST, real)
    os.symlink(real, fw.SNAPSHOT_DEST)
    assert svc._fw_applied_candidate() is None


def test_a_snapshot_not_owned_by_root_is_not_evidence(tmp_path, monkeypatch):
    lab = _box(tmp_path, monkeypatch, console=False)
    svc = lab.svc()
    assert svc._fw_applied_candidate() is not None                        # anchor
    monkeypatch.setattr(sf, "_owner_is_host_root", _REAL_OWNER)          # the test user's file, read as itself
    assert svc._fw_applied_candidate() is None


def test_a_receipt_that_changed_between_the_reads_is_not_evidence(tmp_path, monkeypatch):
    lab = _box(tmp_path, monkeypatch, console=False)
    svc = lab.svc()
    assert svc._fw_applied_candidate() is not None                        # anchor
    real = sf._read_root_json

    def read(path, max_bytes):                                           # a new apply lands after the snapshot read
        out = real(path, max_bytes)
        if path == fw.SNAPSHOT_DEST:
            _tamper_receipt(lab, walltime=1.0)
        return out
    monkeypatch.setattr(sf, "_read_root_json", read)
    assert svc._fw_applied_candidate() is None


def test_a_transitional_snapshot_counts_with_its_candidate_rows_only(tmp_path, monkeypatch):
    # The transitional apply keeps the old console ingress open in the MODEL until the cleanup apply; the gate reads
    # the candidate's rows only, so the console's old scope is not credited.
    lab = _box(tmp_path, monkeypatch)                                     # applied with the console remote
    cfgmod.save_webserver_config(Paths(runtime_root=lab.root), bind="127.0.0.1", remote_exposed=False)
    assert lab.apply() == fh.EXIT_OK
    assert lab.snapshot()["transitional"]
    svc = lab.svc()
    assert svc._fw_applied_candidate() is not None and _gate(svc, "meshtastic", "r1")[0]   # it counts
    _remote_console(lab)
    svc._invalidate_config()
    _nginx_stubs(monkeypatch, svc)
    assert not svc.webserver_apply().ok


# --- helper (§5): a failed apply never leaves a gate on the previous evidence -------------------------------------

class _FailingSys(_Sys):
    """Every load verifies against nothing: the new ruleset fails and the previous one is not restored."""

    def run(self, argv, timeout=30.0, stdin_text=None):
        out = super().run(argv, timeout, stdin_text)
        if argv[:2] == ["nft", "-f"]:
            self.listing = json.dumps({"nftables": []})
        return out


def test_a_failed_apply_refuses_through_the_journal_window_and_after_the_error_receipt(tmp_path, monkeypatch):
    lab = _box(tmp_path, monkeypatch, console=False)
    lab.radios((R1, R2, R3))
    assert _gate(lab.svc(), "meshtastic", "r1")[0]                        # anchor: the applied evidence counts
    seen = []
    real = fh.write_receipt

    def barrier(*a, **k):                                                 # the gate around the error receipt's write
        seen.append(("before", _gate(lab.svc(), "meshtastic", "r1")[0], os.path.exists(fw.JOURNAL_DEST)))
        out = real(*a, **k)
        seen.append(("after", _gate(lab.svc(), "meshtastic", "r1")[0], os.path.exists(fw.JOURNAL_DEST)))
        return out
    monkeypatch.setattr(fh, "write_receipt", barrier)
    sysx = _FailingSys()
    assert lab.apply(sysx) == fh.EXIT_FAIL
    with open(fw.RECEIPT_PATH) as f:
        assert "previous ruleset NOT restored" in json.load(f)["detail"]
    assert seen == [("before", False, True), ("after", False, True)], seen
    assert not os.path.exists(fw.JOURNAL_DEST) and not _gate(lab.svc(), "meshtastic", "r1")[0]


# --- kept: render-aware refusals, the dry run, the notice ---------------------------------------------------------

def test_a_start_refusal_names_the_script_only_when_it_was_rendered(tmp_path, monkeypatch):
    lab = _box(tmp_path, monkeypatch, console=False)
    lab.radios((R1, R2, R3))
    svc = lab.svc()
    monkeypatch.setattr(type(svc), "firewall_render",
                        lambda self: ActionResult(False, "could not render firewall scripts: EACCES"))
    ok, _msg, cmds = _gate(svc, "meshtastic", "r3", render=True)
    assert not ok and cmds == ["lhpc firewall --script"], cmds
    monkeypatch.setattr(type(svc), "firewall_render", lambda self: ActionResult(True, "regenerated"))
    ok, _msg, cmds = _gate(svc, "meshtastic", "r3", render=True)
    assert not ok and cmds == _apply_cmds(lab), cmds


def test_a_pass_on_the_applied_firewall_renders_on_the_apply_and_never_on_the_dry_run(tmp_path, monkeypatch):
    lab = _box(tmp_path, monkeypatch, console=False)
    lab.radios((R1, R2, R3))
    svc = lab.svc()
    calls = []
    monkeypatch.setattr(type(svc), "firewall_render",
                        lambda self: calls.append(1) or ActionResult(True, "regenerated"))
    assert _gate(svc, "meshtastic", "r1", render=False)[0] and calls == []
    assert _gate(svc, "meshtastic", "r1", render=True)[0] and calls == [1]   # the saved intent differs: re-render


def test_the_reapply_notice_shows_with_a_stale_helper_whatever_the_saved_intent(tmp_path, monkeypatch):
    # red on 085034cf: with the helper revision AND the candidate changed the pill reads "changes pending", and the
    # notice keyed on the pill's reason stayed silent — every box after the 0.14.0 update (new instance rows)
    lab = _box(tmp_path, monkeypatch)
    _tamper_receipt(lab, integration_rev="STALE-REV")
    lab.radios((R1, R2, R3))
    svc = lab.svc()
    note = svc.firewall_reapply_notice()
    assert note is not None and "before you reboot" in note["text"] and note["remote"]
    st = svc.firewall_status()
    assert st["reason"] == "changes-pending" and st["helper_stale"]
    _tamper_receipt(lab, integration_rev=fw.integration_rev())            # anchor: a current helper, no notice
    assert svc.firewall_reapply_notice() is None


# --- sandbox: the snapshot is trusted like the receipt, on its canonical path only --------------------------------

@pytest.mark.parametrize("unit, path, trusted", [
    ("lhpc-web.service", "canonical", True),
    ("lhpc-nginx.service", "canonical", True),
    ("x-lhpc-web.service.scope", "canonical", False),
    ("lhpc-web.service", "copy", False),
])
def test_the_snapshot_read_inside_the_managed_unit(tmp_path, monkeypatch, unit, path, trusted):
    lab = _box(tmp_path, monkeypatch, console=False)
    copy = fw.SNAPSHOT_DEST + ".copy"
    lab.write(copy, lab.snapshot())
    monkeypatch.setattr(sf, "_owner_is_host_root", _REAL_OWNER)
    monkeypatch.setattr(sf, "_read_uid_map", lambda: [(os.getuid(), os.getuid(), 1)])    # the same-ID sandbox
    monkeypatch.setattr(sf, "_overflow_uid", lambda: os.getuid())          # host root reads as the overflow uid
    monkeypatch.setattr(sf, "_own_cgroup_text", lambda: f"0::/user.slice/user@1000.service/app.slice/{unit}")
    read = sf._read_root_json(fw.SNAPSHOT_DEST if path == "canonical" else copy, fw.MAX_SNAPSHOT_BYTES)
    assert (read is not None) is trusted


# --- one-click pages (§3): the console's networks pre-open every page's allocated port -----------------------------

NET = "192.168.178.0/24"                                                  # the console's networks (_remote_console)


def _expose(svc, page, port=None, cidrs=(NET,), mode="lan"):
    port = svc._page_ports()[page] if port is None else port
    return svc.stack_web_configure_apply(page, mode=mode, port=port, cidrs=list(cidrs), confirm=True)


def _ingress(cand):
    return [(e["port"], tuple(e["allow_cidrs"])) for e in cand["proxy_ingress"]]


def test_a_page_exposed_to_the_consoles_networks_after_its_radios_apply_is_one_click(tmp_path, monkeypatch):
    # red on 085034cf (and on the decision alone): the page's own row was missing, so its Apply was refused
    lab = _box(tmp_path, monkeypatch)
    svc = lab.svc()
    applied = _nginx_stubs(monkeypatch, svc)
    r = _expose(svc, "graywolf@r1", port=8444)                            # its allocated port on the default list
    assert r.ok and applied == [1], r.summary
    assert not svc.webserver_apply_pending()


def test_the_bulk_expose_of_every_page_is_one_click_after_the_apply(tmp_path, monkeypatch):
    lab = _box(tmp_path, monkeypatch)
    svc = lab.svc()
    applied = _nginx_stubs(monkeypatch, svc)
    r = svc.stack_webs_configure_apply(mode="lan", scheme="https", access_mode="local-open-remote-auth",
                                       cidrs=[NET], confirm=True)
    assert r.ok and applied == [1], r.summary


def test_an_enabled_local_only_page_switched_to_remote_after_the_apply_is_one_click(tmp_path, monkeypatch):
    # red on 085034cf: a local page saved before the apply had no pre-opened row
    lab = Lab(tmp_path, monkeypatch, (R1, R2))
    _remote_console(lab)
    svc = lab.svc()
    assert svc.stack_web_configure("meshcom@r1", mode="local", port=8445).ok    # its allocated port
    assert lab.apply() == fh.EXIT_OK
    svc = lab.svc()
    applied = _nginx_stubs(monkeypatch, svc)
    r = _expose(svc, "meshcom@r1", port=8445)
    assert r.ok and applied == [1], r.summary


def test_a_page_exposed_to_other_networks_passes_and_its_apply_sets_them(tmp_path, monkeypatch):
    lab = _box(tmp_path, monkeypatch)
    svc = lab.svc()
    _nginx_stubs(monkeypatch, svc)
    assert _expose(svc, "graywolf@r1", cidrs=("10.0.0.0/8",)).ok
    port = svc._page_ports()["graywolf@r1"]
    assert (port, ("10.0.0.0/8",)) in _ingress(svc.firewall_candidate())   # the apply sets the page's networks
    assert not svc.firewall_status()["config_ok"]                         # "Changes pending" says so


def test_reticulums_page_keeps_its_one_firewall_row_when_its_node_changes_the_radio(tmp_path, monkeypatch):
    import radios_fixture
    from lhpc.core import webserver as _ws
    lab = Lab(tmp_path, monkeypatch, radios_fixture.BOX_H)                # r2 and r4 are its 868 radios
    _remote_console(lab)
    svc = lab.svc()
    page = next(p for p in svc._page_ports() if p.startswith("reticulum@"))
    other = "r4" if page.endswith("@r2") else "r2"
    assert svc.stack_web_configure(page, mode="lan", port=8460, cidrs=["10.1.0.0/16"], confirm=True).ok
    policy = _ws.applied_snapshot_of(svc.config().webserver, svc._stack_web_proxies())
    radios_fixture.launch_record(lab.root, "reticulum", "rns", other, "868", 200)
    rec = lab.root / "state" / "owned" / f"rns__868__200__{other}.json"
    rec.write_text(json.dumps({**json.loads(rec.read_text()), "node_owner": True}))
    svc = lab.svc()
    assert svc.web_page(f"reticulum@{other}") is not None and svc.web_page(page) is None
    assert [cidrs for port, cidrs in _ingress(svc.firewall_candidate()) if port == 8460] == [("10.1.0.0/16",)]
    now = _ws.applied_snapshot_of(svc.config().webserver, svc._stack_web_proxies())
    assert {**now, "at": 0} == {**policy, "at": 0}


def _server_block(text, port):
    return next(b for b in text.split("server {") if f":{port}" in b.split("\n", 3)[1])


def test_a_page_reusing_another_pages_port_passes_and_nginx_enforces_its_own_networks(tmp_path, monkeypatch):
    # his contract (§1.3, §9): the firewall keeps page A's networks at P until the apply; nginx enforces B's
    from lhpc.core import webserver as _ws
    lab = _box(tmp_path, monkeypatch)
    svc = lab.svc()
    _nginx_stubs(monkeypatch, svc)
    port = svc._page_ports()["graywolf@r1"]
    assert _expose(svc, "graywolf@r1", cidrs=("10.1.0.0/16",)).ok
    assert lab.apply() == fh.EXIT_OK
    svc = lab.svc()
    _nginx_stubs(monkeypatch, svc)
    assert svc.stack_web_configure("graywolf@r1", mode="local", port=port + 100).ok
    assert _expose(svc, "meshcom@r1", port=port, cidrs=("10.2.0.0/16",)).ok      # passes on A's row at P
    assert (port, ("10.1.0.0/16",)) in _ingress(lab.snapshot()["candidate"])     # the firewall: A's networks
    text = _ws.render_nginx_config(svc._paths, svc.config().webserver, svc._stack_web_proxies())
    block = _server_block(text, port)
    assert "allow 10.2.0.0/16;" in block and "10.1.0.0/16" not in block and "deny all;" in block


def _script_candidate(svc):
    import re
    text = open(svc._paths.under("config/files/firewall/firewall-apply.sh")).read()
    return json.loads(re.search(r"<<'LHPC_EOF_CANDIDATE'\n(.*?)\nLHPC_EOF_CANDIDATE", text, re.S).group(1))


def test_one_apply_after_the_update_is_enough_when_pages_are_re_entered(tmp_path, monkeypatch):
    # B2 #5 (A5, NOTE-STEP6-FW-v1 §4): red on 409869a2 (the decision alone) and on 085034cf — the update's reconcile
    # rendered the script, the operator re-entered a page (the upgrade step), ran the ONE apply (TRANSITIONAL: a 0.13.x
    # page the update does not carry), and `webserver apply` refused "Firewall changes pending" (H1: the saved intent
    # changed after the render). Now the re-entered page at its allocated port (meshcom@r1: 8445 on the default list)
    # with the console's networks is its pre-opened row: the intent the script carries is the saved one.
    lab = Lab(tmp_path, monkeypatch, (R1, R2))
    _remote_console(lab)
    paths = Paths(runtime_root=lab.root)
    cfgmod.save_stackweb_config(paths, "meshtastic@r1", mode="lan", port=9100, allowed_cidrs=(NET,))
    with monkeypatch.context() as m:
        m.setattr(fh, "integration_rev", lambda: "OLD-HELPER")             # 0.13.x applied it
        assert lab.apply() == fh.EXIT_OK
    cfgmod.save_stackweb_config(paths, "meshtastic@r1", port=0)             # the update does not carry that page
    svc = lab.svc()
    os.makedirs(svc._paths.under("state"), exist_ok=True)
    svc._fw_mark_post_update()
    svc.firewall_post_update_reconcile()                                  # the restarted console renders
    cfgmod.save_stackweb_config(paths, "meshcom@r1", mode="lan", port=8445, allowed_cidrs=(NET,))   # re-entered
    assert lab.apply(cand=_script_candidate(lab.svc())) == fh.EXIT_OK     # the ONE apply of the rendered script
    assert lab.snapshot()["transitional"]
    svc = lab.svc()
    applied = _nginx_stubs(monkeypatch, svc)
    st = svc.firewall_status()
    r = svc.webserver_apply()
    assert r.ok and applied == [1], (r.summary, {k: st[k] for k in ("config_ok", "live_ok", "transitional")})
    # anchor: a real intent change after the apply still refuses (the gate is not weakened)
    cfgmod.save_stackweb_config(paths, "graywolf@r1", mode="lan", port=9200, allowed_cidrs=(NET,))
    svc._invalidate_config()
    r = svc.webserver_apply()
    assert not r.ok and "Firewall changes pending" in r.summary and applied == [1]


def test_page_ports_are_unique_and_stable_and_avoid_the_console_and_every_listener(tmp_path, monkeypatch):
    from lhpc.core import listeners
    lab = Lab(tmp_path, monkeypatch, (R1, R2))
    svc = lab.svc()
    before = svc._page_ports()
    assert (before["graywolf@r1"], before["meshcom@r1"]) == (8444, 8445)  # the literals the one-click tests use
    _kiss(svc, {"kiss_port": str(before["meshcom@r1"])})                  # a listener takes a page's default
    ports = svc._page_ports()
    owned = set(listeners.stack_listeners(svc))
    assert before["meshcom@r1"] in owned and ports["meshcom@r1"] != before["meshcom@r1"]
    assert len(set(ports.values())) == len(ports)                         # no two pages share a port
    assert not set(ports.values()) & ({svc.config().webserver.port} | owned)
    for page, port in ports.items():                                      # saving at the allocation moves nobody
        assert svc.stack_web_configure(page, mode="local", port=port).ok
        assert svc._page_ports() == ports, page


@pytest.mark.parametrize("console", [65534, 65535])
def test_page_ports_never_take_a_taken_port_at_the_top_of_the_range(tmp_path, monkeypatch, console):
    # G1-FW-A21 B2: red on 8614a8c8, where an exhausted walk clamped every page to 65535 (the console's,
    # or one shared by all pages); the allocation never returns a taken port
    lab = Lab(tmp_path, monkeypatch, (R1, R2))
    cfgmod.save_webserver_config(Paths(runtime_root=lab.root), bind="0.0.0.0", port=console, remote_exposed=True,
                                 allowed_cidrs=[NET])
    svc = lab.svc()
    ports = svc._page_ports()
    assert len(ports) == len(svc._page_positions()) and len(set(ports.values())) == len(ports)
    assert console not in ports.values() and all(1024 <= p <= 65535 for p in ports.values())


def test_a_hand_edited_page_port_on_a_listener_port_is_never_preopened(tmp_path, monkeypatch):
    # G1-FW-A21 B2: the save refuses a page port another owner listens on; a hand edit does not, and then the
    # firewall must not open that listener's port to the console's networks
    from lhpc.core import listeners
    lab = Lab(tmp_path, monkeypatch, (R1, R2))
    _remote_console(lab)
    svc = lab.svc()
    owned = sorted(listeners.stack_listeners(svc))[0]
    cfgmod.save_stackweb_config(svc._paths, "meshcom@r1", mode="local", port=owned)    # no validation: a hand edit
    svc._invalidate_config()
    rows = _ingress(svc.firewall_candidate())
    assert owned not in [p for p, _c in rows]
    assert (svc._page_ports()["graywolf@r1"], (NET,)) in rows             # anchor: the other pages stay pre-opened


@pytest.mark.parametrize("bind, cidrs", [("0.0.0.0", []), ("0.0.0.0", ["0.0.0.0/0"])],
                         ids=["no-allowlist", "whole-internet"])   # an IPv6-only list: the console's save refuses it
def test_a_console_without_ipv4_networks_preopens_nothing(tmp_path, monkeypatch, bind, cidrs):
    # G1-FW-A21 B3: red on 8614a8c8, where the IPv4 filter of such a list left [] and the rows opened every
    # page to ANY source; an empty list never means "any" off an AP box
    lab = Lab(tmp_path, monkeypatch, (R1, R2))
    cfgmod.save_webserver_config(Paths(runtime_root=lab.root), bind=bind, port=8443, remote_exposed=True,
                                 allowed_cidrs=cidrs)
    svc = lab.svc()
    ports = set(svc._page_ports().values())
    rows = svc.firewall_candidate()["proxy_ingress"]
    assert [r for r in rows if r["port"] in ports] == []
    assert [r["port"] for r in rows] == [8443]                            # anchor: the console's own row stays


def _conflicts_box(tmp_path, monkeypatch):
    lab = Lab(tmp_path, monkeypatch, (R1, R2))
    _remote_console(lab)
    return lab, lab.svc()


@pytest.mark.parametrize("case", ["console", "shared", "listener-later"])
def test_a_saved_page_port_conflict_is_never_preopened_and_is_shown(tmp_path, monkeypatch, case):
    # G1-FW-A21 B2 (the coordinator's DEC): no silent keep. A saved page port on the console's port, one two pages
    # share, or a valid one a listener took later (hand edits: each save refuses them) is not pre-opened and is
    # named "port conflict: <why>" in the Firewall panel
    lab, svc = _conflicts_box(tmp_path, monkeypatch)
    port = svc._page_ports()["meshcom@r1"]
    if case == "console":
        port = 8443
        cfgmod.save_stackweb_config(svc._paths, "meshcom@r1", mode="local", port=port)
    elif case == "shared":
        cfgmod.save_stackweb_config(svc._paths, "meshcom@r1", mode="local", port=port)
        cfgmod.save_stackweb_config(svc._paths, "graywolf@r1", mode="local", port=port)
    else:
        assert svc.stack_web_configure("meshcom@r1", mode="local", port=port).ok      # valid when saved
        _kiss(svc, {"kiss_port": str(port)})                              # a listener takes it afterwards
    svc._invalidate_config()
    rows = [p for p, _c in _ingress(svc.firewall_candidate())]
    assert port not in rows or (case == "console" and rows.count(port) == 1)   # the console keeps only its own row
    lines = svc.firewall_settings_view()["port_conflicts"]
    why = {"console": "meshcom@r1: it is the console's port", "shared": "graywolf@r1, meshcom@r1: the pages share it",
           "listener-later": "meshcom@r1: kiss@r1/loraham-kiss-tnc listens on it"}[case]
    assert len(lines) == 1 and f"page port {port} of {why}" in lines[0] and "not pre-opened" in lines[0] \
        and "existing rules may still allow" in lines[0] and "save the page on another port" in lines[0], lines
    assert (svc._page_ports()["graywolf@r1"] if case != "shared" else svc._page_ports()["meshtastic@r1"]) in rows


def test_lhpc_firewall_prints_each_page_port_conflict(tmp_path, monkeypatch, capsys):
    from lhpc.adapters.cli.main import main
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    assert main(["bootstrap", "--yes"]) == 0
    cfgmod.save_stackweb_config(Paths(runtime_root=tmp_path), "meshcom@r1", mode="local", port=8443)
    capsys.readouterr()
    assert main(["firewall"]) == 0
    out = capsys.readouterr().out
    assert "WARN  port conflict: page port 8443 of meshcom@r1: it is the console's port" in out
    assert "Firewall:" in out                                             # anchor: the status still prints


def test_preopened_rows_only_while_the_console_is_remote_and_one_row_per_page(tmp_path, monkeypatch):
    lab = Lab(tmp_path, monkeypatch, (R1, R2))
    svc = lab.svc()
    assert _ingress(svc.firewall_candidate()) == []                       # console local: nothing pre-opened
    _remote_console(lab)
    svc._invalidate_config()
    ports = svc._page_ports()
    rows = _ingress(svc.firewall_candidate())
    assert sorted(rows) == sorted([(8443, (NET,))] + [(p, (NET,)) for p in ports.values()])
    assert svc.stack_web_configure("graywolf@r1", mode="lan", port=ports["graywolf@r1"], cidrs=["10.0.0.0/8"],
                                   confirm=True).ok
    rows = _ingress(svc.firewall_candidate())
    assert [r for r in rows if r[0] == ports["graywolf@r1"]] == [(ports["graywolf@r1"], ("10.0.0.0/8",))]


def test_preopened_rows_are_unscoped_on_an_ap_box(tmp_path, monkeypatch):
    lab = Lab(tmp_path, monkeypatch, (R1, R2))
    _remote_console(lab)
    svc = lab.svc()
    assert svc.firewall_configure(ap_enabled=True, ap_interface="wlan0", ap_cidr="10.42.0.0/24").ok
    rows = _ingress(svc.firewall_candidate())
    assert len(rows) == 1 + len(svc._page_ports()) and all(c == () for _p, c in rows)


def test_the_console_removal_narrowing_holds_with_preopened_rows(tmp_path, monkeypatch):
    # kept: closing the console passes on the receipt alone (no applied evidence) while a page stays exposed
    lab = _box(tmp_path, monkeypatch)
    svc = lab.svc()
    _nginx_stubs(monkeypatch, svc)
    assert _expose(svc, "graywolf@r1", cidrs=("10.0.0.0/8",)).ok
    assert lab.apply() == fh.EXIT_OK
    cfgmod.save_webserver_config(Paths(runtime_root=lab.root), bind="127.0.0.1", remote_exposed=False)
    svc = lab.svc()
    monkeypatch.setattr(svc, "_fw_applied_candidate", lambda: None)       # the receipt's branch, on its own
    monkeypatch.setattr("lhpc.core.webserver.listener_addresses", lambda system, port: ["0.0.0.0"])
    assert svc._narrowing_is_console_removal_only()
    assert svc.firewall_gate_activation(svc._prospective_nginx_ports())[0]



# --- a stack settings file that does not read: no page is pre-opened, nothing else waits on it -------------------
# (the save refusals: tests/web/test_stackweb_default_ports.py; the settings save: test_listener_ports_per_instance.py)

UNREADABLE = pytest.mark.parametrize("body, error", [
    (b"node_name = \n", r"Invalid value \(at line 1, column 13\)"),
    (b"\xff\n", "'utf-8' codec can't decode byte 0xff in position 0: invalid start byte")], ids=["malformed", "not-utf-8"])


def _unreadable(root, body):
    """meshtastic@r2's settings file written as `body`; the start of the line that names it."""
    bad = root / "config/stacks/meshtastic@r2.toml"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_bytes(body)
    return rf"the stack listeners are unknown: {re.escape(str(bad))}: "


def _script_ingress(lab):
    """The proxy-ingress ports of the candidate the rendered apply script carries."""
    text = (lab.root / "config/files/firewall/firewall-apply.sh").read_text()
    cand = json.loads(re.search(r"<<'LHPC_EOF_CANDIDATE'\n(.*?)\nLHPC_EOF_CANDIDATE\n", text, re.S).group(1))
    return [e["port"] for e in cand["proxy_ingress"]]


@UNREADABLE
def test_no_page_is_preopened_while_a_stack_file_does_not_read_and_the_script_still_renders(tmp_path, monkeypatch,
                                                                                            body, error):
    lab = _box(tmp_path, monkeypatch)
    assert len(_ingress(lab.svc().firewall_candidate())) > 1                 # anchor: the pages are pre-opened
    _unreadable(lab.root, body)
    svc = lab.svc()
    assert _ingress(svc.firewall_candidate()) == [(8443, (NET,))]            # the console's row only
    assert svc.firewall_render().ok and _script_ingress(lab) == [8443]


@UNREADABLE
def test_an_exposed_page_keeps_its_row_while_a_stack_file_does_not_read(tmp_path, monkeypatch, body, error):
    lab = _box(tmp_path, monkeypatch)
    svc = lab.svc()
    _nginx_stubs(monkeypatch, svc)
    port = svc._page_ports()["graywolf@r1"]
    assert _expose(svc, "graywolf@r1", cidrs=("10.0.0.0/8",)).ok
    _unreadable(lab.root, body)
    assert sorted(_ingress(lab.svc().firewall_candidate())) == [(8443, (NET,)), (port, ("10.0.0.0/8",))]


@UNREADABLE
def test_the_firewall_view_names_a_stack_file_that_does_not_read(tmp_path, monkeypatch, capsys, body, error):
    from lhpc.adapters.cli.main import main
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    assert main(["bootstrap", "--yes"]) == 0
    why = _unreadable(tmp_path, body) + error + " — no page port is pre-opened until that file reads"
    lines = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path)).firewall_settings_view()[
        "port_conflicts"]
    assert len(lines) == 1 and re.fullmatch(why, lines[0]), lines
    capsys.readouterr()
    assert main(["firewall"]) == 0
    assert [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("WARN")] == [f"WARN  {lines[0]}"]


@UNREADABLE
def test_the_firewall_command_names_the_file_the_rules_cannot_be_built_without(tmp_path, monkeypatch, capsys, body,
                                                                                error):
    # red before: kiss@r1's port and address come from its settings file, so the view raised where the status did not
    from lhpc.adapters.cli.main import main
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    assert main(["bootstrap", "--yes"]) == 0
    assert main(["firewall", "--mode", "compatibility"]) == 0
    bad = tmp_path / "config/stacks/kiss@r1.toml"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_bytes(body)
    capsys.readouterr()
    assert main(["firewall"]) == 0
    out = capsys.readouterr().out
    why = rf"cannot build the rules from the saved settings: {re.escape(str(bad))}: {error}\. Fix that first"
    assert re.search(why, out), out
    assert "mode: compatibility" in out                                       # the saved mode is known all the same
    assert "WARN" not in out                                          # the cause once, not again as a port conflict
    assert main(["firewall", "open-port", "list"]) == 0                        # its rows are in another file


@UNREADABLE
def test_webserver_apply_passes_while_a_stack_file_does_not_read(tmp_path, monkeypatch, body, error):
    lab = _box(tmp_path, monkeypatch)
    _unreadable(lab.root, body)
    svc = lab.svc()
    applied = _nginx_stubs(monkeypatch, svc)
    r = svc.webserver_apply()
    assert r.ok and applied == [1], r.summary


@UNREADABLE
def test_other_stacks_start_while_a_stack_file_does_not_read(tmp_path, monkeypatch, body, error):
    lab = _box(tmp_path, monkeypatch)
    _kiss(lab.svc(), {"kiss_host": "0.0.0.0"})                             # a network listener of another stack
    assert lab.apply() == fh.EXIT_OK
    _unreadable(lab.root, body)
    svc = lab.svc()
    assert (_gate(svc, "kiss", "r1"), _gate(svc, "meshtastic", "r1")) == ((True, "", []), (True, "", []))


@UNREADABLE
def test_the_boot_gate_keeps_the_console_remote_while_a_stack_file_does_not_read(tmp_path, monkeypatch, body, error):
    lab = _box(tmp_path, monkeypatch)
    _unreadable(lab.root, body)
    summary, bind = _boot(monkeypatch, lab.svc())
    assert "remote listener allowed" in summary and bind is None, summary


@UNREADABLE
def test_the_firewall_reads_changes_pending_while_a_stack_file_does_not_read(tmp_path, monkeypatch, body, error):
    # the saved candidate lacks the pre-opened page rows the applied one has (an apply now would close them)
    lab = _box(tmp_path, monkeypatch)
    assert lab.svc().firewall_status()["config_ok"]                          # anchor: as applied
    _unreadable(lab.root, body)
    assert not lab.svc().firewall_status()["config_ok"]


@settings_fixture.HOW
@pytest.mark.parametrize("verified", [True, False])
def test_nginx_starts_on_settings_that_do_not_read_only_behind_verified_rules(tmp_path, monkeypatch, how, verified):
    # it starts with the config of the last Apply, here a remote console; no other one is written over that
    lab = _box(tmp_path, monkeypatch)
    settings_fixture.spoil(lab.root, how)
    if not verified:
        TAMPER["receipt-other-boot"](lab)
    written = []
    monkeypatch.setattr(fw, "BOOT_GATE_WAIT_S", 0)
    monkeypatch.setattr("lhpc.core.webserver.stage_and_validate", lambda *a: (written.append(a), (True, "", "s"))[1])
    monkeypatch.setattr("lhpc.core.webserver.promote_config", lambda paths: None)
    r = lab.svc().firewall_boot_gate()
    assert r.ok is verified and written == [], r.summary
    assert verified or settings_fixture.LINE in r.summary


@pytest.mark.parametrize("remote, link, starts", [(False, False, True), (True, False, False), (False, True, False)],
                         ids=["this box", "the network", "a link in its place"])
def test_on_settings_that_do_not_read_the_config_on_the_disk_says_whom_nginx_would_serve(
        tmp_path, monkeypatch, remote, link, starts):
    # the rules are not verified: a console for this box only starts all the same, as it answers only through nginx
    from lhpc.core import webserver
    lab = _box(tmp_path, monkeypatch, console=remote)
    svc = lab.svc()
    conf = svc._paths.under(*webserver.NGINX_CONF)
    conf.parent.mkdir(parents=True, exist_ok=True)
    conf.write_text(webserver.render_nginx_config(svc._paths, svc.config().webserver, svc._stack_web_proxies()))
    if link:
        conf.symlink_to(conf.rename(conf.with_name("elsewhere.conf")))
    (lab.root / "config" / "local.toml").open("a").close()                    # a box with no saved setting has no file
    settings_fixture.spoil(lab.root)
    TAMPER["receipt-stale-helper"](lab)
    monkeypatch.setattr(fw, "BOOT_GATE_WAIT_S", 0)
    assert lab.svc().firewall_boot_gate().ok is starts


# --- caps and bounds (§4): a full 64-radio list fits, a snapshot the reader could not read is never written --------

def _full_list(lab, long_cidrs):
    """64 radios, every knob listener exposed on each, every page remote (evidence-caps-v1/m7, v3/m9)."""
    from lhpc.core.commands import Instance
    rows = [R1, R2] + [radios.Radio(f"r{i}", f"n{i}", "ch341-rfm98pw-433" if i % 2 else "pinedio-usb-1262",
                                    "433" if i % 2 else "868", usb_serial=f"S{i:04d}XYZW") for i in range(3, 65)]
    lab.radios(rows)
    paths = Paths(runtime_root=lab.root)
    nets = (lambda n: [f"172.{16 + j % 16}.{n % 256}.{(n * 7 + j) % 256}/32" for j in range(32)]) if long_cidrs \
        else (lambda n: [NET])
    for r in rows:
        n = int(r.id[1:])
        cfgmod.update_stack_config(paths, "kiss", {"kiss_host": "0.0.0.0", "kiss_bind": ",".join(nets(n))},
                                   inst=Instance(r.id))
        cfgmod.update_stack_config(paths, "meshcom", {"bind": "0.0.0.0"}, inst=Instance(r.id))
        cfgmod.update_stack_config(paths, "meshcore", {"meshcore_allow": ",".join(nets(n + 100))}, inst=Instance(r.id))
    cfgmod.save_webserver_config(paths, bind="0.0.0.0", remote_exposed=True,
                                 allowed_cidrs=[f"10.{i}.0.0/16" for i in range(32)] if long_cidrs else [NET])
    for n, page in enumerate(lab.svc().web_pages()):
        cfgmod.save_stackweb_config(paths, page.page_id, mode="lan", port=30000 + n, allowed_cidrs=tuple(nets(n + 200)))
    return lab.svc()


@pytest.mark.parametrize("long_cidrs", [False, True], ids=["m7-one-network", "m9-32-networks"])
def test_a_full_64_radio_list_applies_within_every_bound(tmp_path, monkeypatch, long_cidrs):
    # red on 085034cf (evidence-caps-v1/m7): 256 endpoint rows / 226 ingress were refused over the 128 / 32 caps;
    # 320 rows since the Meshtastic daemon bridge (one more deny listener per radio, plan MT v6 §3.2)
    lab = Lab(tmp_path, monkeypatch, (R1, R2))
    svc = _full_list(lab, long_cidrs)
    cand = svc.firewall_candidate()
    assert (len(cand["endpoints"]), len(cand["proxy_ingress"])) == (320, 226)
    assert fw.validate_candidate(cand) == [] and fh.validate_candidate(cand) == []
    assert len(json.dumps(cand).encode()) <= fh.MAX_CANDIDATE_BYTES
    assert lab.apply() == fh.EXIT_OK
    assert os.path.getsize(fw.SNAPSHOT_DEST) <= fw.MAX_SNAPSHOT_BYTES
    assert lab.svc()._fw_applied_candidate() is not None                 # its reader reads it back
    assert _gate(lab.svc(), "kiss", "r64")[0]


@pytest.mark.parametrize("key, cap", [("endpoints", "MAX_ENDPOINTS"), ("proxy_ingress", "MAX_PROXY_INGRESS")])
def test_one_row_over_a_cap_is_refused_by_name_on_both_sides(key, cap):
    row = (lambda i: _ep(id=f"x{i}.tcp-1", port=1 + i)) if key == "endpoints" else \
        (lambda i: {"proto": "tcp", "family": "ipv4", "addr": "*", "port": 1 + i, "allow_cidrs": []})
    at = _candidate(**{key: [row(i) for i in range(getattr(fw, cap))]})
    over = _candidate(**{key: [row(i) for i in range(getattr(fw, cap) + 1)]})
    assert fw.validate_candidate(at) == [] and fh.validate_candidate(at) == []
    assert fw.validate_candidate(over) == [f"{key}: too many entries (max {getattr(fw, cap)})"]
    assert fh.validate_candidate(over) == [f"{key}: too many entries (max {getattr(fh, cap)})"]


def test_the_bounds_are_one_value_on_both_sides():
    assert (fw.MAX_ENDPOINTS, fw.MAX_PROXY_INGRESS, fw.MAX_SNAPSHOT_BYTES) == \
        (fh.MAX_ENDPOINTS, fh.MAX_PROXY_INGRESS, fh.MAX_SNAPSHOT_BYTES) == (512, 512, 8 * 1024 * 1024)
    assert fh.MAX_CANDIDATE_BYTES == 1024 * 1024


def test_a_snapshot_over_the_bound_is_refused_before_any_live_change(tmp_path, monkeypatch, capsys):
    lab = _box(tmp_path, monkeypatch)
    before = {p: open(p).read() for p in (fw.SNAPSHOT_DEST, fw.RECEIPT_PATH)}
    lab.radios((R1, R2, R3))
    monkeypatch.setattr(fh, "MAX_SNAPSHOT_BYTES", len(json.dumps(lab.snapshot(), sort_keys=True)) + 1)
    sysx = _Sys()
    assert lab.apply(sysx) == fh.EXIT_CANDIDATE
    out = capsys.readouterr().out                                         # refused: over the limit, no live load
    assert "candidate refused" in out and f"over the {fh.MAX_SNAPSHOT_BYTES}-byte limit" in out
    assert "no live firewall rules were changed for this candidate" in out
    assert not any(c[:2] == ["nft", "-f"] for c in sysx.calls)            # nothing loaded
    assert not os.path.exists(fw.JOURNAL_DEST)
    assert {p: open(p).read() for p in before} == before                  # the applied evidence is untouched


def test_a_journal_over_the_bound_is_refused_before_any_live_change(tmp_path, monkeypatch, capsys):
    # second read X10: the journal carries the old snapshot, so it can pass the bound by its framing while the new
    # snapshot fits; the same candidate again gives a new snapshot of the old one's size
    lab = _box(tmp_path, monkeypatch)
    before = {p: open(p).read() for p in (fw.SNAPSHOT_DEST, fw.RECEIPT_PATH)}
    monkeypatch.setattr(fh, "MAX_SNAPSHOT_BYTES", len(json.dumps(lab.snapshot(), sort_keys=True)) + 16)
    sysx = _Sys()
    assert lab.apply(sysx) == fh.EXIT_CANDIDATE
    assert "the journal would be" in capsys.readouterr().out
    assert not any(c[:2] == ["nft", "-f"] for c in sysx.calls) and not os.path.exists(fw.JOURNAL_DEST)
    assert {p: open(p).read() for p in before} == before


# --- gate 2 (G2-FW-CODE ff9df944): the reader, the partial refusal, the fallback, the success order ----------------

@pytest.mark.parametrize("which", ["SNAPSHOT_DEST", "RECEIPT_PATH"])
def test_a_fifo_at_the_snapshot_or_the_receipt_never_hangs_a_gate(tmp_path, monkeypatch, which):
    # G2 B1: red on 254d9e10, where the reader's open() of a FIFO with no writer blocked the gate (no deadline reached)
    import threading
    lab = _box(tmp_path, monkeypatch, console=False)
    lab.radios((R1, R2, R3))
    path = getattr(fw, which)
    os.remove(path)
    os.mkfifo(path, 0o644)
    out = []
    t = threading.Thread(target=lambda: out.append(_gate(lab.svc(), "meshtastic", "r1")), daemon=True)
    t.start()
    t.join(30)
    try:
        hung = t.is_alive()                                               # judged BEFORE any writer can release it
        assert not hung and out, "the gate hung on a FIFO"
        assert not out[0][0]                                              # not a regular file: no evidence, refused
    finally:                                                              # then release a reader stuck in open()
        try:
            os.close(os.open(path, os.O_WRONLY | os.O_NONBLOCK))
        except OSError:
            pass


def test_a_snapshot_that_grew_after_its_fstat_is_not_evidence(tmp_path, monkeypatch):
    # G2 B2: red on 254d9e10, where the bound was the fstat size only: a complete object followed by whitespace past
    # the bound was read (bound + 1 bytes) and parsed
    lab = _box(tmp_path, monkeypatch, console=False)
    text = json.dumps(lab.snapshot(), sort_keys=True)
    lab.write(fw.SNAPSHOT_DEST, text + " " * 100)
    monkeypatch.setattr(fw, "MAX_SNAPSHOT_BYTES", len(text) + 10)
    real = os.fstat

    def fstat(fd):                                                        # the size seen before it grew
        st = real(fd)
        return type("S", (), {"st_mode": st.st_mode, "st_uid": st.st_uid, "st_size": len(text)})()
    svc = lab.svc()
    monkeypatch.setattr(sf.os, "fstat", fstat)
    assert svc._fw_applied_candidate() is None
    lab.write(fw.SNAPSHOT_DEST, text)                                     # anchor: within the bound it is evidence
    assert svc._fw_applied_candidate() is not None


def test_the_partial_install_start_refusal_names_the_script_only_when_it_was_rendered(tmp_path, monkeypatch):
    # G2 B3: red on 254d9e10, where it named `sudo bash .../firewall-apply.sh` without rendering it
    lab = _box(tmp_path, monkeypatch, console=False)
    lab.write(fw.JOURNAL_DEST, {"op": "apply", "phase": "begin"}, 0o600)  # an interrupted apply: partial
    svc = lab.svc()
    assert svc._fw_integration_state() == "partial"
    monkeypatch.setattr(type(svc), "firewall_render",
                        lambda self: ActionResult(False, "could not render firewall scripts: EACCES"))
    ok, msg, cmds = _gate(svc, "meshtastic", "r1", render=True)
    assert not ok and "partially installed" in msg and cmds == ["lhpc firewall --script"], cmds
    ok, _msg, cmds = _gate(svc, "meshtastic", "r1", render=False)        # the dry run writes none
    assert not ok and cmds == _apply_cmds(lab), cmds
    monkeypatch.setattr(type(svc), "firewall_render", lambda self: ActionResult(True, "regenerated"))
    ok, _msg, cmds = _gate(svc, "meshtastic", "r1", render=True)
    assert not ok and cmds == _apply_cmds(lab), cmds


def test_a_journal_beside_every_installed_file_reads_as_an_incomplete_operation(tmp_path, monkeypatch):
    """An apply keeps its journal while it works: with every required file there the status says an operation is
    incomplete, not that setup is required; the gate stays closed. A missing file is setup again, journal or not."""
    lab = _box(tmp_path, monkeypatch, console=False)
    lab.write(fw.JOURNAL_DEST, {"op": "apply", "phase": "begin"}, 0o600)
    st = lab.svc().firewall_status()
    assert "Operation incomplete" in st["line"] and "setup required" not in st["line"], st["line"]
    assert st["operation_pending"] and not st["installed"] and st["reason"] == "setup-required", st
    os.unlink(fw.HELPER_DEST)                                             # a required file missing
    st = lab.svc().firewall_status()
    assert "setup required" in st["line"] and not st["operation_pending"] and not st["installed"], st
    os.unlink(fw.JOURNAL_DEST)                                            # and no journal: the same line
    st = lab.svc().firewall_status()
    assert "setup required" in st["line"] and not st["operation_pending"] and not st["installed"], st


def test_an_error_receipt_published_after_the_status_read_refuses(tmp_path, monkeypatch):
    # G2 NOTE a: red on 254d9e10, where the fallback kept the green status read before an apply failed and voided
    # the evidence; the fallback now reads the receipt after the evidence
    lab = _box(tmp_path, monkeypatch, console=False)
    svc = lab.svc()
    assert _gate(svc, "meshtastic", "r1")[0]                              # anchor: green
    real = svc._fw_applied_candidate

    def failed_meanwhile():                                               # an apply fails between the two reads
        _tamper_receipt(lab, verdict="error")
        return real()
    monkeypatch.setattr(svc, "_fw_applied_candidate", failed_meanwhile)
    assert not _gate(svc, "meshtastic", "r1")[0]


def test_a_successful_apply_writes_its_receipt_before_it_removes_the_journal(tmp_path, monkeypatch, capsys):
    # The receipt comes before the journal removal: a receipt write that fails leaves the journal, so the
    # integration reads partial and recover() finishes the apply
    lab = _box(tmp_path, monkeypatch, console=False)
    lab.radios((R1, R2, R3))
    seen, real = [], fh.write_receipt

    def barrier(sysx, verdict, *a, **k):
        if verdict == "verified":
            seen.append((os.path.exists(fw.JOURNAL_DEST), lab.svc()._fw_integration_state()))
            raise OSError("the receipt write failed")
        return real(sysx, verdict, *a, **k)
    monkeypatch.setattr(fh, "write_receipt", barrier)
    assert lab.apply() == fh.EXIT_INTERNAL             # one line naming the cause, no traceback
    assert "the receipt write failed" in capsys.readouterr().out
    assert seen == [(True, "partial")], seen
    assert os.path.exists(fw.JOURNAL_DEST) and not _gate(lab.svc(), "meshtastic", "r3")[0]


def test_the_activation_decides_through_the_one_decision(tmp_path, monkeypatch):
    # G2 NOTE d: red on 254d9e10, whose activation passed on config_ok + live_ok without asking the decision
    lab = _box(tmp_path, monkeypatch)
    svc = lab.svc()
    assert svc.firewall_status()["config_ok"] and svc.firewall_gate_activation({8443})[0]
    monkeypatch.setattr(svc, "_fw_nginx_decision", lambda st=None: "pending")
    monkeypatch.setattr(type(svc), "firewall_render", lambda self: ActionResult(True, "regenerated"))
    assert not svc.firewall_gate_activation({8443})[0]


def test_the_bounds_and_the_model_hash_have_one_definition():
    # G2 NOTE c: the controller takes them from the packaged helper
    assert (fw.MAX_ENDPOINTS, fw.MAX_PROXY_INGRESS, fw.MAX_SNAPSHOT_BYTES) == \
        (fh.MAX_ENDPOINTS, fh.MAX_PROXY_INGRESS, fh.MAX_SNAPSHOT_BYTES)
    assert fw.model_hash is fh.model_hash


def test_applied_evidence_from_before_open_ports_reads_pending(tmp_path, monkeypatch):
    # An apply of an older LHPC (candidate schema 1: `ssh_ports`, entries without `port_end`) never
    # credits the saved open ports: the change waits for its apply, no crash.
    (tmp_path / "config").mkdir(exist_ok=True)
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    saved = svc.firewall_candidate()
    old = dict(saved, schema=1, ssh_ports=[22], extra_allow=[
        {k: v for k, v in e.items() if k != "port_end"} for e in saved["extra_allow"]])
    monkeypatch.setattr(svc, "_fw_applied_candidate", lambda: old)
    assert saved["extra_allow"]                                           # anchor: the SSH row's entries
    assert svc._fw_gate_decision(listeners=[], st={"candidate": saved, "config_ok": True,
                                                   "live_ok": True}) == "pending"


def test_kiss_with_an_open_allow_list_needs_one_apply_after_the_update(tmp_path, monkeypatch):
    lab = _box(tmp_path, monkeypatch)                                     # applied without a KISS row, as before 0.16.14
    svc = lab.svc()
    _kiss(svc, {"kiss_bind": "192.168.178.0/24"})
    for sid in ("kiss", "graywolf"):
        assert _gate(svc, sid, "r1")[:2] == (False, NOT_COVERED)
    assert _gate(svc, "meshtastic", "r1")[0]
    assert lab.apply() == fh.EXIT_OK
    assert all(_gate(lab.svc(), sid, "r1")[0] for sid in ("kiss", "graywolf"))


# --- a network that is new to the console: nginx lets it in at once, the firewall with its next apply -----------------

OLD, NEW = "192.168.178.0/24", "192.168.7.0/24"


def _join(lab, monkeypatch, cidr=NEW, works=True):
    """What a ticked join of `cidr` stores of the opening, and whether LHPC counts as open there. Without `works` nginx does
    not take the settings."""
    svc = lab.svc()
    _nginx_stubs(monkeypatch, svc)
    if not works:
        monkeypatch.setattr(svc, "_webserver_apply_after_gate", lambda *_: ActionResult(False, "nginx said no"))
    monkeypatch.setattr(open_network, "why_not", lambda *_a: "")          # nginx runs the saved settings
    opened = svc._net_open_console(out := {"cidr": cidr, "address": cidr.replace("0/24", "50/24")}, [])
    return opened, out


def test_lhpc_is_not_open_to_a_network_that_the_firewall_in_force_keeps_out(tmp_path, monkeypatch):
    lab = _box(tmp_path, monkeypatch)                                     # no request socket: only the command applies
    opened, out = _join(lab, monkeypatch)
    assert NEW in lab.svc().config().webserver.allowed_cidrs              # saved, and the gate let the Apply pass
    assert not opened and out["console"] == "pending" and out["firewall_cmd"] == _apply_cmds(lab)[0]
    assert NEW in out["console_detail"] and "before the firewall is applied" in out["console_detail"]
    st = lab.svc().firewall_status()
    assert (st["config_ok"], st["live_ok"]) == (False, False)             # live: the rules of the saved settings, no others
    assert _join(lab, monkeypatch, OLD)[0]                                # its own network: nothing else changes
    assert lab.apply() == fh.EXIT_OK
    opened, out = _join(lab, monkeypatch)
    assert opened and out["console"] == "applied" and "firewall_cmd" not in out


def test_a_network_that_nginx_let_in_before_is_not_open_either_while_the_firewall_keeps_it_out(tmp_path, monkeypatch):
    lab = _box(tmp_path, monkeypatch)
    _join(lab, monkeypatch)                                               # saved
    monkeypatch.setattr(proxy_rerender, "confirmed", lambda *_a: True)      # nginx runs the saved settings
    opened, out = _join(lab, monkeypatch, works=False)
    assert not opened and out["console"] == "pending" and out["firewall_cmd"] == _apply_cmds(lab)[0]      # that alone opens it
    assert lab.apply() == fh.EXIT_OK and _join(lab, monkeypatch, works=False)[0]


@pytest.mark.parametrize("change, lets_in", [
    ({"console": []}, True), ({"console": [NEW]}, True), ({"console": ["192.168.0.0/16"]}, True), ({"console": [OLD]}, False),
    ({"mode": "compatibility"}, True), ({"off": True}, True), (None, False)],
    ids=["every address", "that network", "a wider one", "another one", "compatibility", "off", "not verified"])
def test_the_firewall_in_force_decides_who_is_let_in(tmp_path, monkeypatch, change, lets_in):
    lab = _box(tmp_path, monkeypatch)
    cand = lab.svc().firewall_candidate()
    if change is None:
        os.unlink(fw.RECEIPT_PATH)
    elif "console" in change:
        [row] = [e for e in cand["proxy_ingress"] if e["port"] == 8443]
        assert row["allow_cidrs"] == [OLD]
        row["allow_cidrs"] = change["console"]
        assert lab.apply(cand=cand) == fh.EXIT_OK
    else:
        assert lab.apply(cand={**cand, **change}) == fh.EXIT_OK
    cfgmod.save_webserver_config(lab.svc()._paths, allowed_cidrs=[OLD, NEW])
    assert open_network.firewall_lets_in(lab.svc(), NEW) is lets_in


@pytest.mark.parametrize("page, port, lets_in", [([OLD], 8451, True), ([OLD, NEW], 8451, False), ([OLD, NEW], 8499, False)],
                         ids=["closed to it", "opened to it", "opened on a port without a rule"])
def test_a_page_counts_only_when_it_is_opened_to_that_network(tmp_path, monkeypatch, page, port, lets_in):
    lab = _box(tmp_path, monkeypatch, rows=(R1, R2, R3))
    paths = lab.svc()._paths
    cfgmod.save_webserver_config(paths, allowed_cidrs=[OLD, NEW])
    cfgmod.save_stackweb_config(paths, "graywolf@r1", port=8451, mode="lan", allowed_cidrs=[OLD])
    assert lab.apply() == fh.EXIT_OK
    cfgmod.save_stackweb_config(paths, "graywolf@r1", port=port, mode="lan", allowed_cidrs=page)
    lab.radios((R1, R2))                                                  # another change that waits for its apply
    assert not lab.svc().firewall_status()["config_ok"] and open_network.firewall_lets_in(lab.svc(), NEW) is lets_in


EVERYONE, DEVICE, HALVES = "0.0.0.0/0", "192.168.178.9/32", ("192.168.7.0/25", "192.168.7.128/25")


def test_a_network_that_nothing_is_open_to_is_no_matter_of_the_firewall(tmp_path, monkeypatch):
    """So a look at it that fails says nothing."""
    svc = _box(tmp_path, monkeypatch).svc()
    monkeypatch.setattr(proxy_rerender, "confirmed", lambda *_a: True)
    monkeypatch.setattr(svc, "firewall_status", lambda: 1 / 0)
    told = open_network.open_there(svc, NEW)
    assert told["open"] == "" and not told.get("kept_out")


def _lists(lab, console, page=None):
    cfgmod.save_webserver_config(lab.svc()._paths, allowed_cidrs=console)
    if page:
        cfgmod.save_stackweb_config(lab.svc()._paths, "graywolf@r1", port=8451, mode="lan", allowed_cidrs=page)


WAITS = "before the firewall is applied"
UNCHECKED = f"cannot confirm that the firewall lets {NEW} in"


@pytest.mark.parametrize("console, page", [([EVERYONE, OLD], None), ([EVERYONE, DEVICE], None), ([OLD, NEW], [EVERYONE, OLD]), ([OLD], [EVERYONE, OLD])],
                         ids=["the console", "beside a device", "a page", "a page, the console is closed"])
@pytest.mark.parametrize("verified", [True, False], ids=["verified", "not verified"])
def test_everyone_beside_another_network_does_not_open_the_firewall_to_a_new_one(tmp_path, monkeypatch, console, page, verified):
    """nginx reads such a list as everyone, the firewall as the rest alone. Its apply does not help then, so no command is
    named that nothing would come of. The new network in the place of everyone does."""
    lab = _box(tmp_path, monkeypatch)
    _lists(lab, console, page)
    assert lab.apply() == fh.EXIT_OK and lab.svc().firewall_status()["live_ok"]
    if not verified:                                                      # as after an update that brings another helper
        os.unlink(fw.RECEIPT_PATH)
    opened, out = _join(lab, monkeypatch)
    assert not opened and out["console"] == "refused" and "firewall_cmd" not in out
    assert UNCHECKED in out["console_detail"] and EVERYONE in out["console_detail"]
    _lists(lab, *([NEW if c == EVERYONE else c for c in cidrs] for cidrs in (console, page) if cidrs))
    assert lab.apply() == fh.EXIT_OK
    opened, out = _join(lab, monkeypatch)
    assert opened is (console != [OLD]) and out["console"] == ("applied" if opened else "pending")      # that one is added by the join
    assert opened or lab.apply() == fh.EXIT_OK and _join(lab, monkeypatch)[0]


@pytest.mark.parametrize("console, ap_rules, box, open_", [
    ([EVERYONE], False, "applied", True), ([EVERYONE, OLD], True, "applied", True), ([EVERYONE, OLD], True, "waits", False),
    ([OLD, *HALVES], False, "applied", True), ([OLD, *HALVES], False, "waits", False), ([OLD, NEW], False, "no evidence", True)],
    ids=["everyone alone", "access point rules on", "these rules wait", "in two halves", "the halves wait", "green without evidence"])
def test_a_network_that_the_saved_lists_let_in_gets_no_word_about_a_list(tmp_path, monkeypatch, console, ap_rules, box, open_):
    lab = _box(tmp_path, monkeypatch)
    _lists(lab, console)
    if ap_rules:
        cfgmod.save_firewall_config(lab.svc()._paths, ap_enabled=True, ap_interface="wlan0", ap_cidr="10.42.0.0/24")
    assert box == "waits" or lab.apply() == fh.EXIT_OK
    if box == "no evidence":
        with open(fw.SNAPSHOT_DEST, "w") as f:
            f.write("{}")
        assert lab.svc()._fw_applied_candidate() is None and lab.svc().firewall_status()["live_ok"]
    opened, out = _join(lab, monkeypatch)
    assert opened is open_ and (open_ or WAITS in out["console_detail"])
    assert out.get("firewall_cmd") == (None if open_ else _apply_cmds(lab)[0])


@pytest.mark.parametrize("console, box, ends", [
    ([OLD, NEW], "applied", "applied"), ([OLD, NEW], "breaks off", "applied"), ([EVERYONE, OLD], "applied", "refused"),
    ([EVERYONE, OLD], "waits", "refused"), ([EVERYONE, OLD], "gate waits", "refused"), ([OLD, NEW], "another change", "pending"),
    ([OLD], "applied", "refused"), ([OLD], "gate waits", "refused"), ([OLD], "a page", "applied"), ([OLD], "unreadable", "pending")],
    ids=["as saved", "a look breaks off", "a list meanwhile", "a list, not applied", "a list, the gate waits", "another change waits",
         "taken out", "taken out, the gate waits", "a page in its place", "taken out, the settings cannot be read"])
def test_the_minute_watch_does_not_call_a_network_open_that_the_firewall_keeps_out(tmp_path, monkeypatch, console, box, ends):
    """It waits only for an apply that helps, and drops the command with the wait."""
    lab = _box(tmp_path, monkeypatch)
    _opened, out = _join(lab, monkeypatch)
    out.update(already=True, without_login=["Graywolf APRS @r1"])         # it has a login again when the watch looks

    def tick():
        svc = lab.svc()
        _nginx_stubs(monkeypatch, svc)
        for name, answer in (("_net_watched", True), ("network_view", {"outcome": out}), ("_network_authorized", True),
                             ("_net_op_lock", (None, "busy"))):
            monkeypatch.setattr(svc, name, lambda *_a, answer=answer: answer)
        svc._network_watch_tick()
        return len(applied)
    applied = []
    monkeypatch.setattr(ControllerService, "webserver_apply",
                        lambda self, automatic=False: applied.append(1) or ActionResult(True, "applied"))
    assert tick() == 0 and out["console"] == "pending"
    _lists(lab, console, [OLD, NEW] if box == "a page" else None)
    assert box in ("waits", "gate waits") or lab.apply() == fh.EXIT_OK
    if box == "gate waits":
        os.unlink(fw.RECEIPT_PATH)
        assert lab.svc()._fw_nginx_decision() == "pending"
    if box == "unreadable":
        (lab.root / "config/local.toml").write_text("[webserver")
    if box == "another change":
        cfgmod.save_firewall_config(lab.svc()._paths, mode="compatibility")
    if box == "breaks off":
        with monkeypatch.context() as m:
            m.setattr(ControllerService, "firewall_status", lambda self: 1 / 0)
            m.setattr(ControllerService, "_fw_nginx_decision", lambda self: "")
            assert tick() == 0 and out["console"] == "pending" and "firewall_cmd" in out
    assert tick() == (ends == "applied")                                  # no Apply where none can open it
    assert out["console"] == ends and ("firewall_cmd" in out) is (ends == "pending") and "next Apply" not in out["console_detail"]
    taken_out = console == [OLD] and ends == "refused"
    assert (UNCHECKED in out["console_detail"], f"do not let {NEW} in any more" in out["console_detail"]) == (ends == "refused" and not taken_out, taken_out)
    assert out["opened"] == ("" if taken_out else "Graywolf APRS @r1" if box == "a page" else "LHPC")
    assert (out["already"], out["without_login"]) == ((True, ["Graywolf APRS @r1"]) if ends == "pending" else (False, []))


def test_homes_yes_says_that_the_firewall_keeps_the_network_out(tmp_path, monkeypatch):
    lab = _box(tmp_path, monkeypatch)
    monkeypatch.setattr(open_network, "why_not", lambda *_a: "")
    monkeypatch.setattr(open_network, "here", lambda *_a: {"cidr": NEW, "ip": "192.168.7.50", "without_login": {}})

    def yes():
        svc = lab.svc()
        _nginx_stubs(monkeypatch, svc)
        return open_network.open_to(svc, NEW)
    res = yes()
    assert not res.ok and res.next_commands == _apply_cmds(lab)[:1]
    assert NEW in res.summary and WAITS in res.summary
    assert yes().summary == res.summary                                   # asked again: by now nginx lets it in
    cfgmod.save_webserver_config(lab.svc()._paths, allowed_cidrs=[OLD])
    cand = lab.svc().firewall_candidate()
    next(e for e in cand["proxy_ingress"] if e["port"] == 8443)["allow_cidrs"] = [OLD, NEW]
    assert lab.apply(cand=cand) == fh.EXIT_OK
    assert yes().ok


@pytest.mark.parametrize("console, page, before, words", [
    ([OLD, NEW], [OLD, NEW], ([OLD, NEW], [OLD]), WAITS), ([OLD, NEW], [OLD], ([OLD], [OLD]), WAITS),
    ([OLD, NEW], [EVERYONE, OLD], None, UNCHECKED), ([OLD], [EVERYONE, OLD], ([OLD], [OLD, NEW]), ""),
    ([OLD, NEW], [OLD, NEW], "not known", WAITS), ([OLD, NEW], [EVERYONE, OLD], "not known", UNCHECKED),
    ([OLD, NEW], [OLD, NEW], "breaks off", UNCHECKED), ([OLD, NEW], [OLD, NEW], None, "")],
    ids=["one page waits", "LHPC waits, the page is closed", "a page's own list", "a list that is not in force yet",
         "rules without evidence", "the same with a list", "the look breaks off", "all is applied"])
def test_who_opened_nothing_does_not_read_that_a_network_is_open_while_the_firewall_can_keep_it_out(tmp_path, monkeypatch, console, page, before, words):
    """`before`: the lists at the firewall's last apply, None for the ones of now. What nginx lets in is told apart."""
    lab = _box(tmp_path, monkeypatch)
    _lists(lab, *(before if isinstance(before, tuple) else (console, page)))
    assert lab.apply() == fh.EXIT_OK
    _lists(lab, console, page)
    if before == "not known":                                             # as after an update that brings another helper
        os.unlink(fw.RECEIPT_PATH)
    if before == "breaks off":
        monkeypatch.setattr(ControllerService, "firewall_status", lambda self: 1 / 0)
    svc = lab.svc()
    monkeypatch.setattr(proxy_rerender, "confirmed", lambda *_a: True)      # nginx runs the saved settings
    told = open_network.open_there(svc, NEW)
    assert told["already"] is (NEW in console and page != [OLD]) and told["open"]
    kept = told.get("kept_out", "")
    assert (words in kept) and bool(kept) is bool(words), kept


@pytest.mark.parametrize("console, stops, says", [
    ([EVERYONE, OLD], "", UNCHECKED), ([EVERYONE, OLD], "nginx", "nginx said no"), ([OLD, NEW], "the gate", "Saved, but")],
    ids=["a list", "a list, nginx says no", "the gate waits"])
def test_homes_yes_names_the_command_only_where_it_helps(tmp_path, monkeypatch, console, stops, says):
    """What stopped the Apply is said, when that is not the firewall."""
    lab = _box(tmp_path, monkeypatch)
    _lists(lab, console)
    assert lab.apply() == fh.EXIT_OK
    if stops == "the gate":
        os.unlink(fw.RECEIPT_PATH)
    monkeypatch.setattr(open_network, "why_not", lambda *_a: "")
    monkeypatch.setattr(open_network, "here", lambda *_a: {"cidr": NEW, "ip": "192.168.7.50", "without_login": {}})
    _nginx_stubs(monkeypatch, svc := lab.svc())
    if stops == "nginx":
        monkeypatch.setattr(svc, "_webserver_apply_after_gate", lambda *_: ActionResult(False, "nginx said no"))
    res = open_network.open_to(svc, NEW)
    assert not res.ok and bool(res.next_commands) is (stops == "the gate") and says in res.summary
    assert (EVERYONE in res.summary) is (not stops)


@pytest.mark.parametrize("named, everyone, gate, says", [
    (NEW, False, "passes", WAITS), ("", False, "passes", WAITS), ("", True, "passes", UNCHECKED), ("", True, "waits", UNCHECKED)],
    ids=["named", "not named", "not named, a list keeps it out", "a list, the gate waits"])
def test_a_second_open_in_the_terminal_does_not_say_already_open_while_the_firewall_keeps_it_out(tmp_path, monkeypatch, capsys, named, everyone, gate, says):
    """nginx lets the network in since the first one. The command is named where it helps."""
    lab = _box(tmp_path, monkeypatch)
    if everyone:
        _lists(lab, [EVERYONE, OLD])
    if gate == "waits":
        os.unlink(fw.RECEIPT_PATH)
        assert not lab.svc().firewall_gate_activation({8443})[0]
    monkeypatch.setattr(open_network, "why_not", lambda *_a: "")
    monkeypatch.setattr(open_network, "networks", lambda svc, *_a: [
        {"cidr": NEW, "name": "Club", "ip": "192.168.7.50", "opens": "LHPC", "without_login": {}, "ids": None,
         "closed": bool(open_network.closed(open_network.counted(svc), NEW))}])

    def run():
        svc = lab.svc()
        _nginx_stubs(monkeypatch, svc)
        monkeypatch.setattr(svc, "webserver_apply_pending", lambda: False)
        rc = cli._network_open(svc, named, True, False)
        return rc, capsys.readouterr().out
    for _ in "12":
        rc, out = run()
        assert rc != 0 and says in out and ("firewall-apply.sh" in out) is not everyone and "Already open" not in out
    assert lab.apply() == fh.EXIT_OK
    rc, out = run()
    assert ("Already open" in out, rc == 0) == (not everyone, not everyone)
