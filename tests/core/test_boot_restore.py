"""Boot auto-restore, step 1: boot-aware, collision-safe ownership (lifecycle layer).

Covers the audit-mandated lifecycle cases: nonce'd launch ids (pid reuse can neither overwrite
nor mis-prune records), the reserved v1 field set constructed last, boot-id-aware cessation and
verification (foreign boot with an identical numeric starttime; unreadable current boot id stays
conservative), compare-before-delete pruning, scope threading, and the single schema-versioned
ownership inventory (schema v1 only, integrity diagnostics, directory states).
"""

import json
import re
import subprocess

import pytest
import radios_fixture

from lhpc.core import lifecycle as lifecycle_mod
from lhpc.core import radios
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService

pytestmark = pytest.mark.needs_session


def _svc(tmp_path):
    return ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))


def _life(tmp_path):
    return _svc(tmp_path)._lifecycle()


def _spawn():
    p = subprocess.Popen(["sleep", "60"], start_new_session=True,  # wallclock: a real long-lived process
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return p


def _stack_comp(svc, stack_id="kiss"):
    st = next(s for s in svc.stacks() if s.id == stack_id)
    comp = next(c for c in st.components if c.id == st.main)
    return st, comp


def _write_record(tmp_path, rec, name=None):
    d = tmp_path / "state" / "owned"
    d.mkdir(parents=True, exist_ok=True)
    name = name or f"{rec['launch_id']}.json"
    (d / name).write_text(json.dumps(rec))
    return d / name


def _rec(pid=999999, starttime="123", **over):
    """A schema-v1 ownership record; `boot_id` defaults to "" (unstamped: the boot id was
    unreadable when it was written), so staleness is proven by process identity."""
    rec = {"launch_id": f"c__x__{pid}", "stack": "kiss", "component": "loraham-kiss-tnc",
           "band": "", "pid": pid, "role": "", "launched_at": 1000,
           "starttime": starttime, "pgid": pid, "sid": pid,
           "version": 1, "requested_target": "kiss", "start_scope": "stack", "boot_id": ""}
    rec.update(over)
    return rec


# --- record_launch: nonce, reserved fields, scope, boot id --------------------------------------

def test_record_launch_writes_v1_reserved_fields_and_nonce(tmp_path):
    svc = _svc(tmp_path)
    life = svc._lifecycle()
    st, comp = _stack_comp(svc)
    proc = _spawn()
    try:
        assert life.record_launch(st, comp, proc.pid, band="433",
                                  requested_target="kiss", start_scope="stack",
                                  extra={"stack": "EVIL", "boot_id": "EVIL",
                                         "launch_id": "EVIL"})
        recs = life.owned_records(comp.id, role="")
        assert len(recs) == 1
        rec = recs[0]
        # reserved fields constructed LAST: the malicious extra could not override them
        assert rec["version"] == 1 and rec["stack"] == st.id
        assert rec["requested_target"] == "kiss" and rec["start_scope"] == "stack"
        assert rec["boot_id"] == lifecycle_mod.current_boot_id() != "EVIL"
        # nonce'd id: deterministic prefix + 32 hex chars
        prefix = f"{comp.id}__433__{proc.pid}__"
        assert re.fullmatch(re.escape(prefix) + r"[0-9a-f]{32}", rec["launch_id"]), rec["launch_id"]
    finally:
        proc.kill(); proc.wait()


def test_same_component_band_pid_relaunch_never_overwrites(tmp_path):
    # The old deterministic filename made a pid-reuse relaunch OVERWRITE the prior record;
    # with the nonce both records coexist.
    svc = _svc(tmp_path)
    life = svc._lifecycle()
    st, comp = _stack_comp(svc)
    proc = _spawn()
    try:
        assert life.record_launch(st, comp, proc.pid, band="433")
        assert life.record_launch(st, comp, proc.pid, band="433")
        assert len(life.owned_records(comp.id, role="")) == 2
    finally:
        proc.kill(); proc.wait()


# --- compare-before-delete ----------------------------------------------------------------------

def test_remove_record_leaves_a_replaced_record(tmp_path):
    life = _life(tmp_path)
    old = _rec()
    path = _write_record(tmp_path, old)
    # the same path now holds a DIFFERENT (newer) record
    newer = dict(old, launch_id="c__x__other")
    path.write_text(json.dumps(newer))
    stale_view = dict(old, _path=str(path))
    assert life._remove_record(stale_view) is False      # refused: not the expected record
    assert path.exists()


def test_remove_record_removes_the_exact_record(tmp_path):
    life = _life(tmp_path)
    rec = _rec()
    path = _write_record(tmp_path, rec)
    assert life._remove_record(dict(rec, _path=str(path))) is True
    assert not path.exists()


# --- boot-id rules ------------------------------------------------------------------------------

def test_foreign_boot_identical_starttime_is_ceased(tmp_path, monkeypatch):
    # A live pid with a coincidentally identical numeric starttime, but a FOREIGN boot id,
    # must be provably ceased (it cannot have survived the reboot).
    life = _life(tmp_path)
    proc = _spawn()
    try:
        ident = life._proc_identity(proc.pid)
        rec = _rec(pid=proc.pid, starttime=str(ident["starttime"]),
                  boot_id="00000000-dead-beef-0000-000000000000")
        monkeypatch.setattr(lifecycle_mod, "current_boot_id", lambda: "11111111-live-0000-0000-000000000000")
        assert life._original_ceased(rec) is True
        ok, why = life.verify_owned(rec)
        assert ok is False and "previous boot" in why
    finally:
        proc.kill(); proc.wait()


def test_verify_owned_rejects_foreign_boot(tmp_path, monkeypatch):
    life = _life(tmp_path)
    proc = _spawn()
    try:
        ident = life._proc_identity(proc.pid)
        rec = _rec(pid=proc.pid, starttime=str(ident["starttime"]),
                  pgid=ident["pgid"], sid=ident["sid"], boot_id="aaaa")
        monkeypatch.setattr(lifecycle_mod, "current_boot_id", lambda: "bbbb")
        ok, why = life.verify_owned(rec)
        assert ok is False and "previous boot" in why
    finally:
        proc.kill(); proc.wait()


def test_unreadable_boot_id_preserves_ownership(tmp_path, monkeypatch):
    # An unreadable CURRENT boot id must never disown a possibly-live process: with the reader
    # returning "", the foreign-boot rule cannot fire and ordinary identity verification rules.
    life = _life(tmp_path)
    proc = _spawn()
    try:
        ident = life._proc_identity(proc.pid)
        rec = _rec(pid=proc.pid, starttime=str(ident["starttime"]),
                  pgid=ident["pgid"], sid=ident["sid"], boot_id="aaaa")
        monkeypatch.setattr(lifecycle_mod, "current_boot_id", lambda: "")
        ok, _why = life.verify_owned(rec)
        assert ok is True                                # still owned — nothing proven foreign
        assert life._original_ceased(rec) is False
    finally:
        proc.kill(); proc.wait()


def test_unstamped_record_keeps_stale_detection(tmp_path):
    life = _life(tmp_path)
    rec = _rec(pid=999999)                               # dead pid, empty boot_id
    assert life._original_ceased(rec) is True            # proven gone via /proc


# --- inventory: schema versions, diagnostics, directory states ----------------------------------

def test_inventory_missing_dir_is_valid_empty(tmp_path):
    valid, issues, state = _life(tmp_path).owned_inventory()
    assert (valid, issues, state) == ([], [], "missing")


def test_inventory_stamped_and_unstamped_records_valid(tmp_path):
    life = _life(tmp_path)
    _write_record(tmp_path, _rec())
    v1 = _rec(pid=4242, boot_id="b")
    v1["launch_id"] = "c__x__4242__deadbeef"
    _write_record(tmp_path, v1)
    valid, issues, state = life.owned_inventory()
    assert state == "ok" and not issues and len(valid) == 2
    assert all("_path" in r for r in valid)


@pytest.mark.parametrize("mutate,reason", [
    (lambda r: r.update(version=99), "unknown record version"),
    (lambda r: r.pop("version"), "unknown record version"),   # no version field: not a v1 record
    (lambda r: r.pop("pid"), "missing field"),
    (lambda r: r.update(pid="12"), "invalid pid"),
    (lambda r: r.pop("boot_id"), "v1 field"),            # without a reserved extra
])
def test_inventory_flags_malformed_records(tmp_path, mutate, reason):
    life = _life(tmp_path)
    bad = _rec()
    mutate(bad)
    _write_record(tmp_path, bad, name=f"{bad.get('launch_id', 'x')}.json")
    good = _rec(pid=777)
    good["launch_id"] = "c__x__777"
    _write_record(tmp_path, good)
    valid, issues, state = life.owned_inventory()
    assert state == "ok"
    assert len(valid) == 1 and valid[0]["pid"] == 777    # unrelated valid record survives
    assert len(issues) == 1 and reason in issues[0]["reason"]


def test_inventory_filename_mismatch_is_integrity_issue(tmp_path):
    life = _life(tmp_path)
    rec = _rec()
    _write_record(tmp_path, rec, name="not-the-launch-id.json")
    valid, issues, _state = life.owned_inventory()
    assert not valid and issues and "filename" in issues[0]["reason"]


def test_owned_records_filters_the_shared_inventory(tmp_path):
    life = _life(tmp_path)
    _write_record(tmp_path, _rec())                       # kiss tnc, band ""
    other = _rec(pid=555)
    other.update(launch_id="d__433__555", component="loraham-kiss-serial", band="433")
    _write_record(tmp_path, other)
    recs = life.owned_records("loraham-kiss-tnc", role="")
    assert len(recs) == 1 and recs[0]["component"] == "loraham-kiss-tnc"
    assert life.owned_records("loraham-kiss-serial", band="868", role="") == []
    assert len(life.owned_records("loraham-kiss-serial", band="433", role="")) == 1


# --- scope threading through a real service start ----------------------------------------------

def test_direct_component_start_records_component_scope(tmp_path, monkeypatch, set_call):
    # The SAME public operation stamps its original target/scope on every launch it causes;
    # a direct main-component start is scope "component", a stack start scope "stack".
    reply = b"STATUS RADIO=READY TX=0 TXMODE=MANAGED CADWAIT=1500 CADRSSI=-90\n"
    radios_fixture.write(tmp_path)                                    # stage L5: the TNC is r1's client
    fake = FakeSystem(unix_replies=radios_fixture.by_radio({"/tmp/loraconf-r1.sock": reply}))   # daemon serving
    (tmp_path / "src" / "loraham-kiss-tnc").mkdir(parents=True)       # kiss installed
    svc = ControllerService(system=fake.system, paths=Paths(runtime_root=tmp_path))
    set_call(svc)
    captured = {}
    monkeypatch.setattr(ControllerService, "is_built", lambda self, comp: True)
    monkeypatch.setattr(ControllerService, "_build_complete", lambda self, comp: True)   # U8: the start reads it
    monkeypatch.setattr(lifecycle_mod.Lifecycle, "missing_requirements",
                        lambda self, comp: [])
    monkeypatch.setattr(
        lifecycle_mod.Lifecycle, "start",
        lambda self, stack, comp, params=None, band="", *, requested_target="",
               start_scope="", inst=None, daemon=None:
        (captured.setdefault(comp.id, []).append((requested_target, start_scope)) or
         lifecycle_mod.StartLaunch(True, "")))
    assert not svc.start("loraham-kiss-tnc", apply=True).ok  # the stubbed spawn opens no endpoint: unverified
    assert captured.get("loraham-kiss-tnc") == [("loraham-kiss-tnc", "component")]
    captured.clear()
    assert not svc.start("kiss", apply=True).ok  # the stubbed spawn opens no endpoint: unverified
    assert captured.get("loraham-kiss-tnc") == [("kiss", "stack")]


# ================================================================================================
# Steps 2-8: journal, config, planner, driver, CLI, banner, web
# ================================================================================================

from lhpc.core import boot_restore as br  # noqa: E402
from lhpc.core import service_boot_restore as sbr  # noqa: E402
from lhpc.core.boot_restore import Evidence, StackMeta  # noqa: E402
from lhpc.core.service_base import ActionResult  # noqa: E402


def _v1(pid=999999, stack="kiss", comp="loraham-kiss-tnc", band="433", boot="OLDBOOT",
        nonce="ab" * 16, **over):
    rec = {"launch_id": f"{comp}__{band or 'x'}__{pid}__{nonce}", "stack": stack,
           "component": comp, "band": band, "pid": pid, "role": "", "launched_at": 1000,
           "version": 1, "requested_target": stack, "start_scope": "stack", "boot_id": boot,
           "starttime": "123", "pgid": pid, "sid": pid,
           **({"rid": radios_fixture.RID[band]} if band in radios_fixture.RID else {})}   # stage L5: its radio
    rec.update(over)
    return rec


def _drv(tmp_path, monkeypatch, *, cur_boot="CURBOOT", enabled=True, web=(True, "")):
    """A driver-ready service: boot id + config switch + web gate under test control; the r1/r2 hardware list."""
    if not (tmp_path / "config" / "radios.toml").exists():
        radios_fixture.write(tmp_path)
    svc = _svc(tmp_path)
    monkeypatch.setattr(sbr, "current_boot_id", lambda: cur_boot)
    monkeypatch.setattr(ControllerService, "_web_integration_proven", lambda self: web)
    monkeypatch.setattr(ControllerService, "boot_restore_enabled",
                        lambda self: (enabled, "" if enabled else "disabled by [boot] restore"))
    return svc


def _stub_start(record, *, ok=True, call_hook=True, summary="started"):
    def stub(self, target, apply=False, stop_owners=False, band="", auto_install_ctx=None, *,
             _before_start_locked=None, _operator=True, position=None, position_note="", inst=None):
        # the REAL start() signature (no per-launch params): a call the service
        # could not make fails here too, instead of being swallowed by a permissive stub
        record.append({"target": target, "band": band})
        if call_hook and _before_start_locked is not None:
            refusal = _before_start_locked()
            if refusal is not None:
                return refusal
        return ActionResult(ok, summary)
    return stub


def _journal_on_disk(tmp_path):
    p = tmp_path / "state" / "boot-restore.json"
    return json.loads(p.read_text()) if p.exists() else None


# --- journal module -----------------------------------------------------------------------------

def test_journal_round_trip(tmp_path):
    svc = _svc(tmp_path)
    item = br.new_item("i1", "stack", target="kiss", band="433", evidence_ids=("a",))
    j = br.new_journal(boot_id="B", pid=42, process_start_time=7, items=[item])
    assert br.write_journal(svc._paths, j) is True
    loaded, state = br.load_journal(svc._paths)
    assert state == "valid" and loaded == j


def test_journal_absent(tmp_path):
    assert br.load_journal(_svc(tmp_path)._paths) == (None, "absent")


@pytest.mark.parametrize("mutate,why", [
    (lambda j: j.update(version=2), "unknown journal version"),
    (lambda j: j.update(run_id=""), "run_id missing"),
    (lambda j: j.update(pid=True), "pid invalid"),
    (lambda j: j.update(state="odd"), "unknown run state"),
    (lambda j: j["items"].append(dict(j["items"][0])), "duplicate item id"),
    (lambda j: j["items"][0].update(kind="x"), "unknown item kind"),
    (lambda j: j["items"][0].update(state="x"), "unknown item state"),
    (lambda j: j["items"][0].update(bands=["999"]), "item bands invalid"),
    (lambda j: j["items"][0].update(evidence_ids=[""]), "item evidence_ids invalid"),
])
def test_journal_validation_rejects(mutate, why):
    j = br.new_journal(boot_id="B", pid=42, process_start_time=7,
                       items=[br.new_item("i1", "stack", target="kiss")])
    mutate(j)
    assert why in br.validate_journal(j)


def test_write_journal_refuses_invalid(tmp_path):
    svc = _svc(tmp_path)
    assert br.write_journal(svc._paths, {"version": 1}) is False
    assert not (tmp_path / "state" / "boot-restore.json").exists()


def test_load_journal_malformed_is_unsafe(tmp_path):
    svc = _svc(tmp_path)
    p = tmp_path / "state" / "boot-restore.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("{nope")
    _j, state = br.load_journal(svc._paths)
    assert state.startswith("unsafe:")  # rule-10: a state 'unsafe: <why>'; its kind is the lead, the why is wording


def test_unpruned_consumed_selection():
    mk = lambda state, ev, prune: dict(br.new_item(f"{state}{prune}", "stack", target="t",
                                                   evidence_ids=ev), state=state, prune=prune)
    j = br.new_journal(boot_id="B", pid=1, process_start_time=1, items=[])
    pending = mk("pending", ("e1",), None)
    no_ev = dict(br.new_item("noev", "stack", target="t"), state="failed")
    pruned = mk("succeeded", ("e2",), {"ok": True})
    unpruned = mk("failed", ("e3",), {"ok": False, "left": ["e3"]})
    never_pruned = mk("cancelled", ("e4",), None)
    j["items"] = [pending, no_ev, pruned, unpruned, never_pruned]
    assert br.unpruned_consumed(j) == [unpruned, never_pruned]


# --- config: fail-closed switch ------------------------------------------------------------------

def test_boot_config_default_on(tmp_path):
    assert _svc(tmp_path).boot_restore_enabled() == (True, "")


@pytest.mark.parametrize("toml_text,reason_fragment", [
    pytest.param("[boot]\nrestore = false\n", "disabled", id="explicit-off"),
    pytest.param('[boot]\nrestore = "true"\n', "non-boolean", id="non-bool-fails-closed"),
    # A local.toml that cannot be parsed loses the operator's switch — the autonomous starter
    # must NOT fall back to the default-ON (plan §3; every other consumer stays fail-soft).
    pytest.param("this is { not toml", "fail closed", id="malformed-toml-fails-closed"),
])
def test_boot_config_off_or_fails_closed(tmp_path, toml_text, reason_fragment):
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    (tmp_path / "config" / "local.toml").write_text(toml_text)
    on, reason = _svc(tmp_path).boot_restore_enabled()
    assert on is False and reason_fragment in reason


def test_set_boot_restore_round_trip(tmp_path):
    svc = _svc(tmp_path)
    assert svc.set_boot_restore(False).ok
    assert svc.boot_restore_enabled()[0] is False
    assert svc.set_boot_restore(True).ok
    assert svc.boot_restore_enabled() == (True, "")


def test_set_boot_restore_rejects_non_bool(tmp_path):
    assert _svc(tmp_path).set_boot_restore("on").ok is False


# --- pure planner -------------------------------------------------------------------------------

_KISS = StackMeta(stack_id="kiss", main="loraham-kiss-tnc", interactive_main=False,
                  declared_bands=(), fixed_band="433")
_SWITCH = StackMeta(stack_id="kiss", main="loraham-kiss-tnc", interactive_main=False,
                    declared_bands=("433", "868"), fixed_band="")


def _ev(**over):
    base = dict(launch_id="L1", stack="kiss", component="loraham-kiss-tnc", band="433",
                launched_at=1000.0, start_scope="stack", requested_target="kiss")
    base.update(over)
    return Evidence(**base)


def test_planner_one_item_and_daemon_last():
    metas = {"kiss": _KISS,
             "daemon": StackMeta(stack_id="daemon", main="loraham-daemon",
                                 interactive_main=False, declared_bands=(), fixed_band="")}
    plan = br.derive_plan(
        [_ev(),
         _ev(launch_id="D1", stack="daemon", component="loraham-daemon", band="868"),
         _ev(launch_id="D2", stack="daemon", component="loraham-daemon", band="433")],
        metas, "daemon")
    assert [i["kind"] for i in plan.items] == ["stack", "daemon-reconcile"]
    assert plan.items[0]["target"] == "kiss" and plan.items[0]["band"] == "433"
    assert plan.items[1]["bands"] == ["433", "868"]
    assert sorted(plan.items[1]["evidence_ids"]) == ["D1", "D2"]


def test_planner_component_scope_never_widens():
    plan = br.derive_plan([_ev(start_scope="component", requested_target="loraham-kiss-tnc")],
                          {"kiss": _KISS}, "daemon")
    assert not plan.items
    assert "never widened" in plan.skipped[0]["reason"]


def test_planner_unknown_and_missing_main_skip():
    plan = br.derive_plan(
        [_ev(stack="removed-stack"),
         _ev(launch_id="L3", stack="kiss", component="not-the-main")],
        {"kiss": _KISS}, "daemon")
    assert not plan.items
    reasons = {s["stack"]: s["reason"] for s in plan.skipped}
    assert "unknown stack" in reasons["removed-stack"]     # e.g. a stack the manifest dropped
    assert "no main-component evidence" in reasons["kiss"]


_CHAT_METAS = {
    "chat": StackMeta(stack_id="chat", main="loraham-chat", interactive_main=True,
                      declared_bands=(), fixed_band="433"),
    "daemon": StackMeta(stack_id="daemon", main="loraham-daemon", interactive_main=False,
                        declared_bands=(), fixed_band="")}


def test_planner_restores_an_interactive_main_from_the_daemon_its_start_ensured():
    # chat's main is never spawned: its start left only the daemon's record, under the stack.
    plan = br.derive_plan(
        [_ev(launch_id="L2", stack="chat", component="loraham-daemon", requested_target="chat")],
        _CHAT_METAS, "daemon")
    assert plan.skipped == []
    assert [(i["kind"], i["target"], i["band"]) for i in plan.items] == [("stack", "chat", "433")]


def test_planner_restores_an_interactive_main_from_no_other_record():
    # Fail closed: a record of another component under the stack is not a start of chat.
    plan = br.derive_plan(
        [_ev(launch_id="L2", stack="chat", component="not-the-main", requested_target="chat")],
        _CHAT_METAS, "daemon")
    assert plan.items == []
    assert "no main-component evidence" in plan.skipped[0]["reason"]


def test_planner_conflicting_bands_on_two_records_skip():
    plan = br.derive_plan([_ev(), _ev(launch_id="L2", band="868", launched_at=1001.0)],
                          {"kiss": _SWITCH}, "daemon")
    assert not plan.items and "different bands" in plan.skipped[0]["reason"]


@pytest.mark.parametrize("ev_band,expect_band,why_part", [
    # the ownership record's band (K6, 13.12.5 and U7: no marker is read)
    ("433", "433", ""),
    # switchable with NO band source: never guess
    ("", "", "no valid band source"),
    # recorded band not declared by the stack
    ("999", "", "not declared"),
])
def test_planner_band_matrix_switchable(ev_band, expect_band, why_part):
    band, why = br._band_candidates(_ev(band=ev_band), _SWITCH)
    assert band == expect_band
    assert why_part in why


def test_planner_fixed_band_rules():
    # fixed-band stack: manifest band rules; recorded band must be empty or equal
    assert br._band_candidates(_ev(band=""), _KISS) == ("433", "")
    assert br._band_candidates(_ev(band="433"), _KISS) == ("433", "")
    band, why = br._band_candidates(_ev(band="868"), _KISS)
    assert band == "" and "contradicts manifest band" in why


def test_planner_orders_by_start_time():
    metas = {"kiss": _KISS,
             "meshcom": StackMeta(stack_id="meshcom", main="meshcom-qemu",
                                  interactive_main=False, declared_bands=(), fixed_band="433")}
    plan = br.derive_plan(
        [_ev(launched_at=2000.0),
         _ev(launch_id="M1", stack="meshcom", component="meshcom-qemu", launched_at=1500.0,
             requested_target="meshcom")],
        metas, "daemon")
    # U7: the records' launched_at decides (meshcom 1500 before kiss 2000)
    assert [i["target"] for i in plan.items] == ["meshcom", "kiss"]


# --- driver -------------------------------------------------------------------------------------

def test_driver_full_run_restores_and_prunes(tmp_path, monkeypatch):
    svc = _drv(tmp_path, monkeypatch)
    path = _write_record(tmp_path, _v1())
    calls = []
    monkeypatch.setattr(ControllerService, "start", _stub_start(calls))
    res = svc.boot_restore_run()
    assert res.ok and res.data.get("driver_completed") is True
    assert calls == [{"target": "kiss", "band": "433"}]
    assert not path.exists()                              # evidence consumed + pruned
    j = _journal_on_disk(tmp_path)
    assert j["state"] == "done"
    assert [i["state"] for i in j["items"]] == ["succeeded"]
    assert j["items"][0]["prune"]["ok"] is True


@pytest.mark.parametrize("record, outcome", [
    ("dead", "recovered"),      # helper gone (a reboot): cleared, recorded, the restore runs
    ("live", "kept"),           # helper still running: never cleared, admission refuses
    ("pending", "kept"),        # a request the path unit services at boot: left alone
])
def test_boot_restore_recovers_a_dead_self_update_helper(tmp_path, monkeypatch, record, outcome):
    # Finding 135: a self-update helper that died left its in-flight record, and boot restore
    # refused at admission on every boot until `lhpc self-update --recover-request` ran by hand.
    import os

    from lhpc.core import selfupdate
    from lhpc.core.services import _proc_start_time
    svc = _drv(tmp_path, monkeypatch)
    (tmp_path / "state").mkdir(exist_ok=True)
    if record == "pending":
        rec = tmp_path / "state" / "selfupdate.request"
        rec.write_text("normal\n")
    else:
        pid = os.getpid() if record == "live" else 999999
        start = _proc_start_time(pid) if record == "live" else 1
        rec = tmp_path / "state" / "selfupdate.inflight"
        rec.write_text(json.dumps({"mode": "normal", "pid": pid, "start_time": start}))
    calls = []
    monkeypatch.setattr(ControllerService, "start", _stub_start(calls))
    res = svc.boot_restore_run()
    if outcome == "recovered":
        assert not rec.exists() and not res.data.get("admission_blocked")
        assert selfupdate.status_view(svc._paths)["last_apply"]["ok"] is False
        assert any("Cleared an interrupted update" in d for d in res.details)
    else:
        assert rec.exists() and res.data.get("admission_blocked")


def test_driver_failed_item_exits_completed(tmp_path, monkeypatch):
    # Failure consumes the evidence (no automatic retries) but the DRIVER completed:
    # data["driver_completed"] keeps the RemainAfterExit unit active (CLI exit 0).
    svc = _drv(tmp_path, monkeypatch)
    path = _write_record(tmp_path, _v1())
    calls = []
    monkeypatch.setattr(ControllerService, "start", _stub_start(calls, ok=False))
    res = svc.boot_restore_run()
    assert res.ok is False and res.data.get("driver_completed") is True
    assert not path.exists()                              # consumed even on failure
    j = _journal_on_disk(tmp_path)
    assert j["state"] == "failed"
    assert [i["state"] for i in j["items"]] == ["failed"]


def test_driver_hook_never_ran_leaves_item_pending(tmp_path, monkeypatch):
    # start() returned before the claim hook ran (pre-hook lock/validation failure): the item
    # must NOT be consumed — evidence intact, run truncated, no prune.
    svc = _drv(tmp_path, monkeypatch)
    path = _write_record(tmp_path, _v1())
    calls = []
    monkeypatch.setattr(ControllerService, "start", _stub_start(calls, ok=False, call_hook=False))
    res = svc.boot_restore_run()
    assert res.ok is False and res.data.get("driver_completed") is True
    assert "pending" in res.summary and "truncated" in res.summary
    assert path.exists()                                  # NOT consumed
    j = _journal_on_disk(tmp_path)
    assert [i["state"] for i in j["items"]] == ["pending"]
    assert j["items"][0]["prune"] is None


def test_driver_hook_cancels_when_evidence_removed(tmp_path, monkeypatch):
    # Operator-stop race: the evidence disappears between planning and the locked attempt. The
    # hook durably writes `cancelled` BEFORE refusing; the run finishes clean.
    svc = _drv(tmp_path, monkeypatch)
    path = _write_record(tmp_path, _v1())
    def vanish_then_hook(self, target, apply=False, params=None, stop_owners=False, band="",
                         daemon_overrides=None, file_overrides=None, auto_install_ctx=None, *,
                         _before_start_locked=None, inst=None):
        path.unlink()
        refusal = _before_start_locked()
        assert refusal is not None                        # the hook refused
        return refusal
    monkeypatch.setattr(ControllerService, "start", vanish_then_hook)
    res = svc.boot_restore_run()
    assert res.ok and res.data.get("driver_completed") is True
    j = _journal_on_disk(tmp_path)
    assert j["state"] == "done"
    assert [i["state"] for i in j["items"]] == ["cancelled"]


def test_driver_boot_id_unavailable_touches_nothing(tmp_path, monkeypatch):
    # TEMPORARY integrity failure: exit nonzero, journal byte-identical, evidence intact.
    svc = _drv(tmp_path, monkeypatch, cur_boot="")
    path = _write_record(tmp_path, _v1())
    item = br.new_item("i1", "stack", target="kiss", band="433", evidence_ids=(_v1()["launch_id"],))
    item["state"] = "failed"                              # a consumed-but-unpruned prior item
    old = br.new_journal(boot_id="OLDBOOT", pid=1, process_start_time=1, items=[item])
    assert br.write_journal(svc._paths, old)
    before = (tmp_path / "state" / "boot-restore.json").read_bytes()
    res = svc.boot_restore_run()
    assert res.ok is False and not res.data.get("driver_completed")
    assert (tmp_path / "state" / "boot-restore.json").read_bytes() == before
    assert path.exists()                                  # no deletion of ANY kind


def test_driver_malformed_journal_blocks_even_gate_retirement(tmp_path, monkeypatch):
    # A malformed journal blocks restoration AND gate-based retirement (switch off): the driver
    # cannot know what was previously consumed, so it must not delete anything.
    svc = _drv(tmp_path, monkeypatch, enabled=False)
    path = _write_record(tmp_path, _v1())
    jp = tmp_path / "state" / "boot-restore.json"
    jp.parent.mkdir(parents=True, exist_ok=True)
    jp.write_text("{nope")
    res = svc.boot_restore_run()
    assert res.ok is False and not res.data.get("driver_completed")
    assert path.exists() and jp.read_text() == "{nope"


def test_driver_recovery_prunes_consumed_evidence_first(tmp_path, monkeypatch):
    # A prior run consumed an item but could not prune its evidence. The next invocation cleans
    # it up (cleanup ONLY — never start) before replacing the journal.
    svc = _drv(tmp_path, monkeypatch)
    rec = _v1()
    path = _write_record(tmp_path, rec)
    item = br.new_item("i1", "stack", target="kiss", band="433",
                       evidence_ids=(rec["launch_id"],))
    item["state"] = "failed"
    item["prune"] = {"ok": False, "left": [rec["launch_id"]]}
    old = br.new_journal(boot_id="OLDBOOT", pid=1, process_start_time=1, items=[item])
    old["state"] = "failed"
    assert br.write_journal(svc._paths, old)
    calls = []
    monkeypatch.setattr(ControllerService, "start", _stub_start(calls))
    res = svc.boot_restore_run()
    assert res.ok and res.data.get("driver_completed") is True
    assert not calls                                      # recovery never starts anything
    assert not path.exists()                              # cleaned up
    j = _journal_on_disk(tmp_path)
    assert j["state"] == "no-plan" and j["run_id"] != old["run_id"]


def test_driver_switch_off_retires_evidence(tmp_path, monkeypatch):
    svc = _drv(tmp_path, monkeypatch, enabled=False)
    path = _write_record(tmp_path, _v1())
    calls = []
    monkeypatch.setattr(ControllerService, "start", _stub_start(calls))
    res = svc.boot_restore_run()
    assert res.ok and res.data.get("driver_completed") is True
    assert not calls and not path.exists()                # nothing started, evidence retired
    j = _journal_on_disk(tmp_path)
    assert j["state"] == "disabled" and "disabled by [boot] restore" in j["reason"]
    # a later re-enable finds no evidence -> no resurrection
    svc2 = _drv(tmp_path, monkeypatch, enabled=True)
    res2 = svc2.boot_restore_run()
    assert res2.ok and _journal_on_disk(tmp_path)["state"] == "no-plan"


def test_driver_web_gate_off_disables(tmp_path, monkeypatch):
    svc = _drv(tmp_path, monkeypatch, web=(False, "lhpc-web.service is not enabled"))
    path = _write_record(tmp_path, _v1())
    calls = []
    monkeypatch.setattr(ControllerService, "start", _stub_start(calls))
    res = svc.boot_restore_run()
    assert res.ok and not calls and not path.exists()
    j = _journal_on_disk(tmp_path)
    assert j["state"] == "disabled" and "web console integration" in j["reason"]


def test_driver_admission_refusal_consumes_nothing(tmp_path, monkeypatch):
    import contextlib
    from lhpc.core.service_base import AdmissionRefused
    svc = _drv(tmp_path, monkeypatch)
    path = _write_record(tmp_path, _v1())
    @contextlib.contextmanager
    def refused(self, op, target=""):
        raise AdmissionRefused("self-update in progress")
        yield
    monkeypatch.setattr(ControllerService, "_admission_guard", refused)
    res = svc.boot_restore_run()
    # NOT a completed run: exit must be nonzero (the RemainAfterExit unit would otherwise
    # report success and silently skip this boot's restore) — but nothing is consumed.
    assert res.ok is False and not res.data.get("driver_completed")
    assert "restart lhpc-boot-restore" in res.summary
    assert path.exists() and _journal_on_disk(tmp_path) is None


def test_driver_same_boot_records_are_not_evidence(tmp_path, monkeypatch):
    svc = _drv(tmp_path, monkeypatch)
    path = _write_record(tmp_path, _v1(boot="CURBOOT"))
    calls = []
    monkeypatch.setattr(ControllerService, "start", _stub_start(calls))
    res = svc.boot_restore_run()
    assert res.ok and not calls
    assert path.exists()                                  # same-boot record untouched
    assert _journal_on_disk(tmp_path)["state"] == "no-plan"


def test_driver_journal_unwritable_is_integrity_failure(tmp_path, monkeypatch):
    svc = _drv(tmp_path, monkeypatch)
    _write_record(tmp_path, _v1())
    monkeypatch.setattr(br, "write_journal", lambda paths, j: False)
    monkeypatch.setattr(sbr.boot_restore, "write_journal", lambda paths, j: False)
    res = svc.boot_restore_run()
    assert res.ok is False and not res.data.get("driver_completed")


# --- daemon reconciliation ----------------------------------------------------------------------

def _daemon_env(tmp_path, monkeypatch, *, kept=("433", "868"), served=(), bands=("433", "868")):
    svc = _drv(tmp_path, monkeypatch)
    for i, b in enumerate(bands):
        _write_record(tmp_path, _v1(pid=100 + i, stack="daemon", comp="loraham-daemon",
                                    band=b, nonce=f"{i:02d}" * 16))
    monkeypatch.setattr(ControllerService, "_daemon_arbitrated_bands",
                        lambda self, radio: (list(kept), {}))
    monkeypatch.setattr(ControllerService, "_daemon_claimed_bands", lambda self: list(served))
    # K8f D3 B4: a radio's daemon item asks whether ITS radio's daemon runs (the process names the radio)
    from lhpc.core import radio_daemon, radio_start
    monkeypatch.setattr(radio_start, "_daemon_procs", lambda s: [radio_daemon.DaemonProc(
        200 + i, "id", rid=radios_fixture.RID[b], band=b) for i, b in enumerate(served)])
    return svc


def test_daemon_reconcile_two_residual_bands_is_all_active(tmp_path, monkeypatch):
    svc = _daemon_env(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(ControllerService, "start", _stub_start(calls))
    res = svc.boot_restore_run()
    assert res.ok
    assert calls == [{"target": "daemon", "band": "433"}, {"target": "daemon", "band": "868"}]   # K8f: per radio


def test_daemon_reconcile_one_residual_band_is_explicit(tmp_path, monkeypatch):
    svc = _daemon_env(tmp_path, monkeypatch, served=("433",))
    calls = []
    monkeypatch.setattr(ControllerService, "start", _stub_start(calls))
    res = svc.boot_restore_run()
    assert res.ok
    assert calls == [{"target": "daemon", "band": "868"}]               # the one residual band


def test_daemon_reconcile_no_residual_succeeds_without_start(tmp_path, monkeypatch):
    svc = _daemon_env(tmp_path, monkeypatch, served=("433", "868"))
    calls = []
    monkeypatch.setattr(ControllerService, "start", _stub_start(calls))
    res = svc.boot_restore_run()
    assert res.ok and not calls
    j = _journal_on_disk(tmp_path)
    assert [i["state"] for i in j["items"]] == ["succeeded", "succeeded"]          # K8f: one item per radio
    assert all("no residual band" in i["result"]["summary"] for i in j["items"])


def test_daemon_reconcile_runs_after_client_stacks(tmp_path, monkeypatch):
    svc = _daemon_env(tmp_path, monkeypatch, bands=("433",))
    _write_record(tmp_path, _v1())                        # kiss client too
    calls = []
    monkeypatch.setattr(ControllerService, "start", _stub_start(calls))
    assert svc.boot_restore_run().ok
    assert [c["target"] for c in calls] == ["kiss", "daemon"]


# --- classifier: unstamped records --------------------------------------------------------------

def test_unstamped_stale_record_is_evidence_with_its_own_scope(tmp_path, monkeypatch):
    # An empty boot stamp proves nothing about the boot; the record is evidence only once its
    # process is provably gone, and its scope comes from its own fields (no external proof).
    svc = _drv(tmp_path, monkeypatch)
    monkeypatch.setattr(lifecycle_mod, "current_boot_id", lambda: "CURBOOT")
    _write_record(tmp_path, _rec(pid=999999, launched_at=1000))   # dead pid -> provably stale
    evidence, skipped, _issues, _state = svc._classify_boot_evidence("CURBOOT")
    assert len(evidence) == 1 and evidence[0].start_scope == "stack"
    assert evidence[0].requested_target == "kiss" and not skipped


def test_unstamped_live_record_is_not_evidence(tmp_path, monkeypatch):
    svc = _drv(tmp_path, monkeypatch)
    proc = _spawn()
    try:
        ident = svc._lifecycle()._proc_identity(proc.pid)
        _write_record(tmp_path, _rec(pid=proc.pid, starttime=str(ident["starttime"]),
                                     pgid=ident["pgid"], sid=ident["sid"]))
        evidence, _sk, _is, _st = svc._classify_boot_evidence("CURBOOT")
        assert not evidence                               # live process: leave it alone
    finally:
        proc.kill(); proc.wait()


# --- status projection --------------------------------------------------------------------------

def test_status_none_when_absent(tmp_path):
    assert _svc(tmp_path).boot_restore_status() is None


def test_status_unsafe_on_malformed(tmp_path):
    jp = tmp_path / "state" / "boot-restore.json"
    jp.parent.mkdir(parents=True, exist_ok=True)
    jp.write_text("[]")
    st = _svc(tmp_path).boot_restore_status()
    assert st["state"] == "unsafe" and "unsafe" in st["reason"]


def test_status_running_with_dead_driver_is_truncated(tmp_path):
    svc = _svc(tmp_path)
    j = br.new_journal(boot_id="B", pid=999999, process_start_time=123,
                       items=[br.new_item("i1", "stack", target="kiss",
                                          evidence_ids=("e",))])
    assert br.write_journal(svc._paths, j)
    assert svc.boot_restore_status()["state"] == "truncated"


def test_status_running_with_live_driver(tmp_path, monkeypatch):
    import os as _os
    from lhpc.core import procident
    svc = _svc(tmp_path)
    ident = procident.proc_identity(_os.getpid())
    j = br.new_journal(boot_id=lifecycle_mod.current_boot_id(), pid=_os.getpid(),
                       process_start_time=ident["starttime"],
                       items=[br.new_item("i1", "stack", target="kiss")])
    assert br.write_journal(svc._paths, j)
    assert svc.boot_restore_status()["state"] == "running"


# --- task banner --------------------------------------------------------------------------------

def _banner(svc):
    return [t for t in svc.running_tasks() if t.get("kind") == "boot-restore"]


def _banner_clock(monkeypatch, fake_clock):
    """The task banners' clock (service_maintenance's `time`) is the fake one."""
    import time
    import types
    from lhpc.core import service_maintenance
    monkeypatch.setattr(service_maintenance, "time", types.SimpleNamespace(
        time=fake_clock.time, monotonic=fake_clock.monotonic, strptime=time.strptime))


def test_banner_states(tmp_path, monkeypatch, fake_clock):
    _banner_clock(monkeypatch, fake_clock)
    svc = _svc(tmp_path)
    assert _banner(svc) == []                             # no journal -> no banner

    # truncated: a `running` journal whose recorded driver is provably dead
    j = br.new_journal(boot_id="B", pid=999999, process_start_time=1,
                       items=[br.new_item("i1", "stack", target="kiss", evidence_ids=("e",))])
    assert br.write_journal(svc._paths, j)
    (entry,) = _banner(svc)
    assert entry["state"] == "failed" and "restart lhpc-boot-restore" in entry["hint"]

    # failed items -> red with the consumed-evidence remedy
    j["state"] = "failed"
    j["items"][0]["state"] = "failed"
    j["finished_at"] = fake_clock.time()
    assert br.write_journal(svc._paths, j)
    (entry,) = _banner(svc)
    assert entry["state"] == "failed" and "lhpc stack start <stack>@<rid>" in entry["hint"]

    # done -> green within the 60s epoch, absent after
    j["state"] = "done"
    j["items"][0]["state"] = "succeeded"
    assert br.write_journal(svc._paths, j)
    (entry,) = _banner(svc)
    assert entry["state"] == "done" and "Restored 1" in entry["label"]
    j["finished_at"] = fake_clock.time() - 3600
    assert br.write_journal(svc._paths, j)
    assert _banner(svc) == []                             # old green results expire

    # unsafe journal -> unsafe banner
    (tmp_path / "state" / "boot-restore.json").write_text("{nope")
    (entry,) = _banner(svc)
    assert entry["state"] == "unsafe"


def test_banner_running_with_live_driver(tmp_path):
    import os as _os
    from lhpc.core import procident
    svc = _svc(tmp_path)
    ident = procident.proc_identity(_os.getpid())
    j = br.new_journal(boot_id=lifecycle_mod.current_boot_id(), pid=_os.getpid(),
                       process_start_time=ident["starttime"],
                       items=[br.new_item("i1", "stack", target="kiss")])
    assert br.write_journal(svc._paths, j)
    (entry,) = _banner(svc)
    assert entry["state"] == "running"
    assert entry["href"] == "/controller/logs?src=boot-restore"


# --- CLI ----------------------------------------------------------------------------------------

@pytest.mark.contract
def test_cli_autostart_show_and_toggle(tmp_path, monkeypatch, capsys):
    from lhpc.adapters.cli.main import main
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    assert main(["autostart"]) == 0
    out = capsys.readouterr().out
    assert "Boot auto-restore: ON" in out and "last result: (none)" in out
    assert main(["autostart", "off"]) == 0
    capsys.readouterr()
    assert main(["autostart"]) == 0
    assert "Boot auto-restore: OFF" in capsys.readouterr().out


def test_cli_autostart_names_the_whole_restart_command_after_a_failed_restore(tmp_path, monkeypatch, capsys):
    # a bare stack id is refused by `lhpc stack start`: the hint names the <stack>@<rid> form
    from lhpc.adapters.cli.main import main
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    j = br.new_journal(boot_id="B", pid=999999, process_start_time=1,
                       items=[br.new_item("i1", "stack", target="kiss", evidence_ids=("e",))])
    j["state"] = "failed"
    j["items"][0]["state"] = "failed"
    j["finished_at"] = 1.0
    assert br.write_journal(_svc(tmp_path)._paths, j)
    assert main(["autostart"]) == 0
    assert ("  failed stacks are NOT retried — restart them with:  lhpc stack start <stack>@<rid>"
            in capsys.readouterr().out.splitlines())


def test_cli_autostart_run_service_rejects_switch(tmp_path, monkeypatch, capsys):
    from lhpc.adapters.cli.main import main
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    monkeypatch.setenv("INVOCATION_ID", "test")            # past the plumbing gate: the argument check
    assert main(["autostart", "off", "--run-service"]) == 2
    assert "--run-service takes no arguments" in capsys.readouterr().out


def test_cli_run_service_disabled_path_exits_zero(tmp_path, monkeypatch, capsys):
    # No enabled/canonical web unit in this HOME -> gate off -> terminal `disabled`; the driver
    # COMPLETED, so the oneshot exit code is 0 and the unit stays active.
    from lhpc.adapters.cli.main import main
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("INVOCATION_ID", "test")
    assert main(["autostart", "--run-service"]) == 0
    j = _journal_on_disk(tmp_path)
    assert j["state"] == "disabled"


@pytest.mark.contract
def test_cli_run_service_unsafe_journal_exits_nonzero(tmp_path, monkeypatch, capsys):
    from lhpc.adapters.cli.main import main
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    jp = tmp_path / "state" / "boot-restore.json"
    jp.parent.mkdir(parents=True, exist_ok=True)
    jp.write_text("{nope")
    monkeypatch.setenv("INVOCATION_ID", "test")
    assert main(["autostart", "--run-service"]) == 1


# --- web ----------------------------------------------------------------------------------------

def _web_client(svc):
    from lhpc.adapters.web.app import create_app
    return create_app(service_factory=lambda: svc).test_client()


def _csrf_of(client):
    import re
    body = client.get("/stacks").get_data(as_text=True)
    m = re.search(r'name="_csrf" value="([^"]+)"', body)
    assert m, "no CSRF token on /stacks"
    return m.group(1)


@pytest.mark.contract
def test_web_toggle_round_trip(tmp_path):
    svc = _svc(tmp_path)
    c = _web_client(svc)
    body = c.get("/").get_data(as_text=True)               # System box on the dashboard
    import htmlq
    assert htmlq.parse(body).find("input", name="restore")         # the toggle's form field
    tok = _csrf_of(c)
    r = c.post("/boot-restore", data={"_csrf": tok})       # no value -> off
    assert r.status_code == 302
    assert svc.boot_restore_enabled()[0] is False
    r = c.post("/boot-restore", data={"_csrf": tok, "restore": "on"})
    assert r.status_code == 302
    assert svc.boot_restore_enabled() == (True, "")


@pytest.mark.contract
def test_web_toggle_requires_csrf(tmp_path):
    c = _web_client(_svc(tmp_path))
    assert c.post("/boot-restore", data={"restore": "on"}).status_code == 400


def test_web_log_source_never_aliases(tmp_path):
    c = _web_client(_svc(tmp_path))
    ok = c.get("/controller/logs?src=boot-restore").get_data(as_text=True)
    assert "lhpc-boot-restore.service" in ok
    # unknown src normalizes to the web console log — never an arbitrary unit/path
    other = c.get("/controller/logs?src=../../etc/passwd").get_data(as_text=True)
    assert "lhpc-web.service" in other and "passwd" not in other


# --- lock-order + scoped feed clear on the REAL start path --------------------------------------

def _serving_svc(set_call, tmp_path, monkeypatch, *, hardware=False, sockets=("/tmp/loraconf-r1.sock",)):
    """A start-capable service: daemon already serving on `sockets`, kiss installed/built."""
    reply = b"STATUS RADIO=READY TX=0 TXMODE=MANAGED CADWAIT=1500 CADRSSI=-90\n"
    radios_fixture.write(tmp_path)                                    # stage L5: the TNC is its radio's client
    fake = FakeSystem(unix_replies=radios_fixture.by_radio({s: reply for s in sockets}))
    (tmp_path / "src" / "loraham-kiss-tnc").mkdir(parents=True, exist_ok=True)
    if hardware:
        (tmp_path / "config").mkdir(parents=True, exist_ok=True)
        (tmp_path / "config" / "local.toml").write_text('[radio]\nhardware = "loraham"\n')
    svc = ControllerService(system=fake.system, paths=Paths(runtime_root=tmp_path))
    set_call(svc)
    monkeypatch.setattr(ControllerService, "is_built", lambda self, comp: True)
    monkeypatch.setattr(ControllerService, "_build_complete", lambda self, comp: True)   # U8: the start reads it
    monkeypatch.setattr(lifecycle_mod.Lifecycle, "missing_requirements", lambda self, comp: [])
    return svc


def test_daemon_all_active_start_locks_every_band(tmp_path, monkeypatch, set_call):
    # An EMPTY requested radio = serve every active band after arbitration. The lock set must
    # cover BOTH bands — the old `stack_config(...).radio` fallback under-locked a dual-band
    # serve-all start (locked 433 while both bands were launched).
    svc = _serving_svc(set_call, tmp_path, monkeypatch, hardware=True,
                      sockets=("/tmp/loraconf-r1.sock", "/tmp/loraconf-r2.sock"))
    assert set(svc.radio_bands()) == {"433", "868"}      # precondition: dual-band hardware
    assert svc._operation_bands("daemon", "", "", "start") == {"433", "868"}
    keys = svc._operation_resource_keys("daemon", "", "", "start")
    assert {"loraham.radio.r1", "loraham.radio.r2"} <= set(keys)       # stage L5 (W4-4): by the radios' ids


def test_start_feed_clear_scoped_to_operation_bands(tmp_path, monkeypatch, set_call):
    # A 433 client start clears ONLY 433 — never the other band's RX/TX window.
    svc = _serving_svc(set_call, tmp_path, monkeypatch)
    cleared = []
    monkeypatch.setattr(ControllerService, "clear_daemon_feed",
                        lambda self, b, rid="": cleared.append(b))
    monkeypatch.setattr(lifecycle_mod.Lifecycle, "start",
                        lambda self, stack, comp, params=None, band="", **kw:
                        lifecycle_mod.StartLaunch(True, ""))
    assert not svc.start("kiss", apply=True).ok         # post-start endpoint verify fails on the fake box —
    assert cleared == ["433"]             # irrelevant: the clear happened, scoped to 433 only


def test_hook_runs_after_every_lock_before_any_mutation(tmp_path, monkeypatch, set_call):
    # LOCK-ORDER REGRESSION: admission -> config-stability -> every resource lock -> HOOK ->
    # feed clear -> spawn. The hook must never run before a lock, and nothing may mutate
    # before the hook.
    import contextlib
    svc = _serving_svc(set_call, tmp_path, monkeypatch)
    events = []
    real_admission = ControllerService._admission_guard
    real_stable = ControllerService._config_stable
    real_acquire = ControllerService._acquire_key
    @contextlib.contextmanager
    def adm(self, op, target=""):
        events.append("admission")
        with real_admission(self, op, target):
            yield
    @contextlib.contextmanager
    def stable(self, exclusive=False):
        events.append("config-stable")
        with real_stable(self, exclusive):
            yield
    def acquire(self, stack, k, op, target):
        events.append(f"lock:{k}")
        return real_acquire(self, stack, k, op, target)
    monkeypatch.setattr(ControllerService, "_admission_guard", adm)
    monkeypatch.setattr(ControllerService, "_config_stable", stable)
    monkeypatch.setattr(ControllerService, "_acquire_key", acquire)
    monkeypatch.setattr(ControllerService, "clear_daemon_feed",
                        lambda self, b, rid="": events.append(f"clear:{b}"))
    monkeypatch.setattr(lifecycle_mod.Lifecycle, "start",
                        lambda self, stack, comp, params=None, band="", **kw:
                        (events.append("spawn"), lifecycle_mod.StartLaunch(True, ""))[1])
    assert not svc.start("kiss", apply=True, _before_start_locked=lambda: events.append("hook")).ok  # the stubbed spawn opens no endpoint: unverified
    assert "hook" in events and "spawn" in events
    hook_at = events.index("hook")
    assert "admission" in events[:hook_at] and "config-stable" in events[:hook_at]
    locks = [e for e in events if e.startswith("lock:claim.loraham.radio.")
             or e.startswith("lock:lifecycle.") or e.startswith("lock:source.")]
    assert locks and all(events.index(e) < hook_at for e in locks)   # every radio lock first
    assert all(events.index(e) > hook_at for e in events if e.startswith("clear:") or e == "spawn")  # rule-10: a filter over names, not a compared value


def test_hook_refusal_cancels_with_zero_side_effects(tmp_path, monkeypatch, set_call):
    svc = _serving_svc(set_call, tmp_path, monkeypatch)
    cleared, spawned = [], []
    monkeypatch.setattr(ControllerService, "clear_daemon_feed",
                        lambda self, b, rid="": cleared.append(b))
    monkeypatch.setattr(lifecycle_mod.Lifecycle, "start",
                        lambda self, stack, comp, params=None, band="", **kw:
                        (spawned.append(comp.id), lifecycle_mod.StartLaunch(True, ""))[1])
    refusal = ActionResult(False, "boot-restore item cancelled")
    res = svc.start("kiss", apply=True, _before_start_locked=lambda: refusal)
    assert res is refusal                                 # the refusal IS the result
    assert cleared == [] and spawned == []                # zero side effects


def test_crash_after_attempting_never_retries_but_pending_survives(tmp_path, monkeypatch):
    # Crash window: a prior driver died between the durable `attempting` claim and the start's
    # outcome. The item is CONSUMED (recovery prunes its evidence; never restarted); a still-
    # `pending` item's evidence survives recovery and is re-planned.
    svc = _drv(tmp_path, monkeypatch)
    consumed = _v1()                                       # kiss — was `attempting` at the crash
    survivor = _v1(pid=500, stack="meshcom", comp="meshcom-qemu", nonce="cd" * 16,
                   requested_target="meshcom")
    p_consumed = _write_record(tmp_path, consumed)
    p_survivor = _write_record(tmp_path, survivor)
    items = [dict(br.new_item("a1", "stack", target="kiss", band="433",
                              evidence_ids=(consumed["launch_id"],)), state="attempting"),
             br.new_item("p1", "stack", target="meshcom", band="433",
                         evidence_ids=(survivor["launch_id"],))]
    old = br.new_journal(boot_id="OLDBOOT", pid=1, process_start_time=1, items=items)
    assert br.write_journal(svc._paths, old)
    calls = []
    monkeypatch.setattr(ControllerService, "start", _stub_start(calls))
    res = svc.boot_restore_run()
    assert res.ok
    assert not p_consumed.exists()                         # cleaned up, never restarted
    assert not p_survivor.exists()                         # consumed by the NEW run's attempt
    assert [c["target"] for c in calls] == ["meshcom"]     # kiss NOT retried
    j = _journal_on_disk(tmp_path)
    assert j["run_id"] != old["run_id"] and j["state"] == "done"


def test_client_failure_keeps_daemon_reconciliation(tmp_path, monkeypatch):
    svc = _daemon_env(tmp_path, monkeypatch, bands=("433",))
    _write_record(tmp_path, _v1())                         # kiss client, will FAIL
    calls = []
    monkeypatch.setattr(ControllerService, "start", _stub_start(calls, ok=False))
    res = svc.boot_restore_run()
    assert res.ok is False and res.data.get("driver_completed") is True
    assert [c["target"] for c in calls] == ["kiss", "daemon"]   # reconcile still ran


def test_banner_failed_is_dismissible_truncated_is_not(tmp_path, monkeypatch, fake_clock):
    _banner_clock(monkeypatch, fake_clock)
    svc = _svc(tmp_path)
    j = br.new_journal(boot_id="B", pid=999999, process_start_time=1,
                       items=[dict(br.new_item("i1", "stack", target="kiss",
                                               evidence_ids=("e",)), state="failed")])
    j["state"] = "failed"
    j["finished_at"] = fake_clock.time()
    assert br.write_journal(svc._paths, j)
    assert svc.task_dismiss("boot-restore", j["run_id"]) is True
    assert _banner(svc) == []                              # dismissed
    # a truncated run (journal still `running`, driver dead) must NOT be dismissible —
    # its remainder is restorable via a unit restart
    j2 = br.new_journal(boot_id="B", pid=999999, process_start_time=1,
                        items=[br.new_item("i2", "stack", target="kiss",
                                           evidence_ids=("e",))])
    assert br.write_journal(svc._paths, j2)
    assert svc.task_dismiss("boot-restore", j2["run_id"]) is False
    (entry,) = _banner(svc)
    assert entry["state"] == "failed" and "restart lhpc-boot-restore" in entry["hint"]


# --- audit-round fixes --------------------------------------------------------------------------

# (the malformed-local.toml fail-closed case now lives in the parametrized
# test_boot_config_off_or_fails_closed above)


def test_hook_claim_write_failure_leaves_item_restorable(tmp_path, monkeypatch):
    # The durable `attempting` write fails -> the claim NEVER happened. The item must stay
    # `pending` on disk (restorable) and the run must exit as an integrity failure — never a
    # fabricated `cancelled` that recovery would then prune.
    svc = _drv(tmp_path, monkeypatch)
    path = _write_record(tmp_path, _v1())
    real_write = br.write_journal
    writes = {"n": 0}
    def flaky(paths, j):
        writes["n"] += 1
        if writes["n"] == 2:                       # 1st = plan journal, 2nd = the claim
            return False
        return real_write(paths, j)
    monkeypatch.setattr(br, "write_journal", flaky)
    monkeypatch.setattr(sbr.boot_restore, "write_journal", flaky)
    calls = []
    monkeypatch.setattr(ControllerService, "start", _stub_start(calls))
    res = svc.boot_restore_run()
    assert res.ok is False and not res.data.get("driver_completed")
    assert path.exists()                           # evidence NOT consumed
    j = _journal_on_disk(tmp_path)
    assert [i["state"] for i in j["items"]] == ["pending"]


def test_hook_unsafe_owned_dir_never_consumes(tmp_path, monkeypatch):
    # A transient inventory failure at claim time must not consume the item — the evidence may
    # still exist, and cancelling would let recovery delete never-attempted evidence.
    svc = _drv(tmp_path, monkeypatch)
    rec = _v1()
    _write_record(tmp_path, rec)
    owned = tmp_path / "state" / "owned"
    def sabotage_then_start(self, target, apply=False, params=None, stop_owners=False, band="",
                            daemon_overrides=None, file_overrides=None, auto_install_ctx=None, *,
                            _before_start_locked=None, inst=None):
        import shutil
        shutil.rmtree(owned)
        owned.symlink_to(tmp_path)                 # containment failure -> dir_state unsafe
        refusal = _before_start_locked()
        assert refusal is not None
        return refusal
    monkeypatch.setattr(ControllerService, "start", sabotage_then_start)
    res = svc.boot_restore_run()
    assert res.ok is False and not res.data.get("driver_completed")   # integrity failure
    j = _journal_on_disk(tmp_path)
    assert [i["state"] for i in j["items"]] == ["pending"]            # NOT consumed


def test_status_completed_run_with_pending_projects_truncated(tmp_path, monkeypatch):
    svc = _drv(tmp_path, monkeypatch)
    path = _write_record(tmp_path, _v1())
    calls = []
    monkeypatch.setattr(ControllerService, "start", _stub_start(calls, ok=False, call_hook=False))
    r = svc.boot_restore_run()
    assert not r.ok and r.data["driver_completed"]  # an item left pending, not an integrity failure
    assert path.exists()
    st = svc.boot_restore_status()
    assert st["state"] == "truncated"               # remedy: restart the unit
    (entry,) = _banner(svc)
    assert "restart lhpc-boot-restore" in entry["hint"]


def test_status_unreadable_boot_id_is_blocked_not_truncated(tmp_path, monkeypatch):
    # Round-4 contract: an unreadable CURRENT boot id short-circuits to the live `blocked`
    # projection — never `truncated` (whose restart remedy would SIGTERM a live driver) and
    # never a stale prior result.
    import os as _os
    from lhpc.core import procident
    svc = _svc(tmp_path)
    ident = procident.proc_identity(_os.getpid())
    j = br.new_journal(boot_id="THEBOOT", pid=_os.getpid(),
                       process_start_time=ident["starttime"],
                       items=[br.new_item("i1", "stack", target="kiss")])
    assert br.write_journal(svc._paths, j)
    monkeypatch.setattr(sbr, "current_boot_id", lambda: "")
    st = svc.boot_restore_status()
    assert st["state"] == "blocked" and "boot identity unavailable" in st["reason"]


def test_disabled_retirement_journal_precedes_prune(tmp_path, monkeypatch):
    # The `disabled` journal (with every cancelled item) is durable BEFORE evidence is deleted:
    # sabotage the prune and the journal must still record the cancelled items unpruned.
    svc = _drv(tmp_path, monkeypatch, enabled=False)
    path = _write_record(tmp_path, _v1())
    monkeypatch.setattr(ControllerService, "_boot_prune_evidence",
                        lambda self, ids: {"ok": False, "left": list(ids)})
    res = svc.boot_restore_run()
    assert res.ok and path.exists()                 # nothing deleted by the sabotaged prune
    j = _journal_on_disk(tmp_path)
    assert j["state"] == "disabled"
    assert [i["state"] for i in j["items"]] == ["cancelled"]
    assert br.unpruned_consumed(j)                  # recovery will finish the retirement


def test_inventory_unreadable_dir_is_unsafe_not_missing(tmp_path, monkeypatch):
    # EACCES/EIO on the owned dir must read UNSAFE (records may exist but be unreadable) —
    # a fail-open "missing" would consume items as "evidence removed" and later prune
    # still-existing evidence.
    import errno
    from lhpc.core import runtime_fs
    life = _life(tmp_path)
    _write_record(tmp_path, _rec())
    def denied(paths, d):
        raise OSError(errno.EACCES, "denied")
    monkeypatch.setattr(runtime_fs, "scandir_nofollow", denied)
    _valid, _issues, state = life.owned_inventory()
    assert state == "unsafe"


def test_web_integration_proven_real_function(tmp_path, monkeypatch):
    # The REAL gate (no monkeypatching): wants symlink + byte-exact canonical web unit -> proven.
    # This is the test that would have caught the live str-vs-Path crash on the Zero.
    from lhpc.core import updater_units as U
    home = tmp_path / "home"
    ud = home / ".config" / "systemd" / "user"
    (ud / "default.target.wants").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    root = tmp_path                                        # runtime root == tmp_path
    _r, checkout, venv = U.deployment_paths(str(root))
    svc = _svc(tmp_path)
    ok, why = svc._web_integration_proven()
    assert ok is False and "no wants symlink" in why       # nothing installed yet
    (ud / U.WEB_UNIT).write_text(U.render(U.WEB_UNIT, str(root), checkout, venv))
    (ud / "default.target.wants" / U.WEB_UNIT).symlink_to(ud / U.WEB_UNIT)
    assert svc._web_integration_proven() == (True, "")
    # a customized unit breaks the proof
    (ud / U.WEB_UNIT).write_text(U.render(U.WEB_UNIT, str(root), checkout, venv) + "# edited\n")
    ok, why = svc._web_integration_proven()
    assert ok is False and "not canonical" in why
    # a dangling/foreign wants symlink breaks it too
    (ud / U.WEB_UNIT).write_text(U.render(U.WEB_UNIT, str(root), checkout, venv))
    (ud / "default.target.wants" / U.WEB_UNIT).unlink()
    (ud / "default.target.wants" / U.WEB_UNIT).symlink_to("/dev/null")
    ok, why = svc._web_integration_proven()
    assert ok is False and "wants symlink points at" in why


def test_the_other_releases_web_unit_proves_the_console_with_a_note(tmp_path, monkeypatch):
    # The REAL gate: the other release's web unit (updater_units.render_compatible) is `compatible` —
    # proven, the reason being the units-compatible note naming the shell repair.
    from lhpc.core import updater_units as U
    home = tmp_path / "home"
    ud = home / ".config" / "systemd" / "user"
    (ud / "default.target.wants").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    _r, checkout, venv = U.deployment_paths(str(tmp_path))
    (ud / U.WEB_UNIT).write_text(U.render_compatible(U.WEB_UNIT, str(tmp_path), checkout, venv))
    (ud / "default.target.wants" / U.WEB_UNIT).symlink_to(ud / U.WEB_UNIT)
    ok, why = _svc(tmp_path)._web_integration_proven()
    assert ok is True
    assert "units-compatible:" in why and "lhpc self-update --repair-integration" in why


def test_the_0_14_6_web_unit_proves_the_console_with_a_note(tmp_path, monkeypatch):
    # 0.13.0..0.14.6's web unit holds ProtectKernelModules (0.14.7 dropped it: Ubuntu 26.04 refuses
    # it in a user unit). It is `compatible`: proven, the reason being the units-compatible note;
    # this version's web unit is proven with no note.
    from lhpc.core import updater_units as U
    home = tmp_path / "home"
    ud = home / ".config" / "systemd" / "user"
    (ud / "default.target.wants").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    text = U.render(U.WEB_UNIT, *U.deployment_paths(str(tmp_path)))
    (ud / U.WEB_UNIT).write_text(text.replace("ProtectKernelModules=true\n", ""))
    (ud / "default.target.wants" / U.WEB_UNIT).symlink_to(ud / U.WEB_UNIT)
    assert _svc(tmp_path)._web_integration_proven() == (True, "")
    pcg = "ProtectControlGroups=true\n"
    (ud / U.WEB_UNIT).write_text(text.replace(pcg, pcg + "ProtectKernelModules=true\n"))
    assert _svc(tmp_path)._web_integration_proven() == (True, U.COMPATIBLE_NOTE)


_CHANGED = ("lhpc-web.service", "lhpc-nginx.service", "lhpc-boot-restore.service")


@pytest.mark.parametrize("previous", [tuple(u for i, u in enumerate(_CHANGED) if m >> i & 1)
                                      for m in range(8)], ids=lambda p: "+".join(p) or "none")
def test_every_mix_of_the_previous_and_current_units_restores(tmp_path, monkeypatch, previous):
    # Each changed unit is either this release's or the previous release's (an interrupted repair,
    # an update not yet repaired): boot restore is proven on every mix; its note follows the web
    # unit (the per-unit gate), and the set reads `compatible` until all three are current.
    from lhpc.core import updater_units as U
    home = tmp_path / "home"
    ud = home / ".config" / "systemd" / "user"
    (ud / "default.target.wants").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    root = str(tmp_path)
    _r, checkout, venv = U.deployment_paths(root)
    for k in U.ALL_UNITS:
        render = U.render_compatible if k in previous else U.render
        (ud / k).write_text(render(k, root, checkout, venv))
    (ud / "default.target.wants" / U.WEB_UNIT).symlink_to(ud / U.WEB_UNIT)
    ok, why = _svc(tmp_path)._web_integration_proven()
    assert ok is True
    assert why == (U.COMPATIBLE_NOTE if U.WEB_UNIT in previous else "")
    assert U.integration(ud, root)["status"] == ("compatible" if previous else "ok")


def test_driver_defect_is_clean_integrity_failure(tmp_path, monkeypatch):
    # Any unexpected exception inside the driver -> clean nonzero failure, never a traceback
    # escaping to systemd as the unit's only diagnostic.
    svc = _drv(tmp_path, monkeypatch)
    monkeypatch.setattr(ControllerService, "_boot_restore_run_admitted",
                        lambda self: (_ for _ in ()).throw(TypeError("boom")))
    res = svc.boot_restore_run()
    assert res.ok is False and not res.data.get("driver_completed")
    assert "TypeError" in res.summary


# --- tri-state prune, strict prune schema, blocked projection --------------------

def test_prune_present_but_unreadable_leaf_is_not_pruned(tmp_path, monkeypatch):
    # A malformed-but-present evidence leaf must stay in `left` (blocking journal replacement) —
    # treating it as absent would let it come back readable and be restored AGAIN.
    svc = _drv(tmp_path, monkeypatch)
    rec = _v1()
    path = _write_record(tmp_path, rec)
    path.write_text("{malformed")                          # present, unreadable
    res = svc._boot_prune_evidence([rec["launch_id"]])
    assert res["ok"] is False and res["left"] == [rec["launch_id"]]
    assert path.exists()


def test_recovery_blocks_while_consumed_leaf_unreadable(tmp_path, monkeypatch):
    # Consumed item + its leaf temporarily malformed: cleanup must NOT report success, the old
    # journal must NOT be replaced, and the run must fail with an integrity result.
    svc = _drv(tmp_path, monkeypatch)
    rec = _v1()
    path = _write_record(tmp_path, rec)
    path.write_text("{malformed")
    item = dict(br.new_item("i1", "stack", target="kiss", band="433",
                            evidence_ids=(rec["launch_id"],)), state="attempting")
    old = br.new_journal(boot_id="OLDBOOT", pid=1, process_start_time=1, items=[item])
    assert br.write_journal(svc._paths, old)
    res = svc.boot_restore_run()
    assert res.ok is False and not res.data.get("driver_completed")
    assert path.exists()                                   # leaf untouched
    j = _journal_on_disk(tmp_path)
    assert j["run_id"] == old["run_id"]                    # journal NOT replaced
    assert j["state"] == "unsafe"


def test_claim_hook_unreadable_leaf_leaves_item_pending(tmp_path, monkeypatch):
    # At the locked claim boundary a present-but-unreadable leaf is a transient integrity
    # state — never an operator removal, never a durable `cancelled`.
    svc = _drv(tmp_path, monkeypatch)
    rec = _v1()
    path = _write_record(tmp_path, rec)
    def corrupt_then_hook(self, target, apply=False, params=None, stop_owners=False, band="",
                          daemon_overrides=None, file_overrides=None, auto_install_ctx=None, *,
                          _before_start_locked=None, inst=None):
        path.write_text("{malformed")
        refusal = _before_start_locked()
        assert refusal is not None
        return refusal
    monkeypatch.setattr(ControllerService, "start", corrupt_then_hook)
    res = svc.boot_restore_run()
    assert res.ok is False and not res.data.get("driver_completed")
    j = _journal_on_disk(tmp_path)
    assert [i["state"] for i in j["items"]] == ["pending"]  # NOT cancelled/consumed
    assert path.exists()


@pytest.mark.parametrize("prune,why", [
    ({"ok": True}, "item prune invalid"),                  # the decisive bare-ok case
    ({"left": []}, "item prune invalid"),                  # ok missing
    ({"ok": True, "left": [], "extra": 1}, "item prune invalid"),
    ({"ok": "yes", "left": []}, "item prune.ok invalid"),
    ({"ok": True, "left": ["not-an-evidence-id"]}, "item prune.left invalid"),
    ({"ok": True, "left": ["e1"]}, "item prune ok/left contradiction"),
    ({"ok": False, "left": []}, "item prune failure without left/reason"),
    ({"ok": False, "left": [], "reason": 7}, "item prune.reason invalid"),
])
def test_journal_prune_schema_is_strict(prune, why):
    it = dict(br.new_item("i1", "stack", target="kiss", evidence_ids=("e1",)),
              state="failed", prune=prune)
    j = br.new_journal(boot_id="B", pid=1, process_start_time=1, items=[it])
    assert why in br.validate_journal(j)


def test_status_blocked_while_boot_id_unreadable(tmp_path, monkeypatch):
    # The LIVE projection must say WHY nothing restored — never show an older result or nothing.
    svc = _svc(tmp_path)
    monkeypatch.setattr(sbr, "current_boot_id", lambda: "")
    st = svc.boot_restore_status()                          # absent journal
    assert st["state"] == "blocked" and "boot identity unavailable" in st["reason"]
    j = br.new_journal(boot_id="B", pid=1, process_start_time=1, items=[])
    j["state"] = "done"
    j["finished_at"] = 1000
    assert br.write_journal(svc._paths, j)
    st = svc.boot_restore_status()                          # prior terminal journal
    assert st["state"] == "blocked"                         # NOT the stale "done"
    # journal untouched, and the banner shows it red with the reason
    assert _journal_on_disk(tmp_path)["state"] == "done"
    (entry,) = _banner(svc)
    assert entry["state"] == "unsafe" and "boot identity unavailable" in entry["hint"]


def test_cli_autostart_shows_blocked_reason(tmp_path, monkeypatch, capsys):
    from lhpc.adapters.cli.main import main
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    monkeypatch.setattr(sbr, "current_boot_id", lambda: "")
    assert main(["autostart"]) == 0
    out = capsys.readouterr().out
    assert "restore BLOCKED" in out and "boot identity unavailable" in out


# --- operator stop intent: an explicitly stopped stack is never resurrected ---------------------

def test_operator_stop_intent_blocks_restore_and_prunes(tmp_path, monkeypatch):
    """LIVE-FOUND (voice restarting on every reboot): an UNVERIFIED stop retains the ownership
    records — correct for the live system — but after a reboot they read exactly like "was
    running at shutdown", so restore resurrected a stack the operator had stopped; each restored
    run then re-seeded the evidence, forever. A standing stop intent skips the evidence AND
    prunes the dead records, and its absence restores exactly as before."""
    svc = _drv(tmp_path, monkeypatch)
    rec = _v1()
    _write_record(tmp_path, rec)
    svc._write_stop_intent(["kiss@r1"])

    evidence, skipped, _issues, _state = svc._classify_boot_evidence("CURBOOT")
    assert not evidence
    hit = next(s for s in skipped if s["stack"] == "kiss@r1")
    assert "operator stop intent" in hit["reason"]
    # The CLASSIFIER does not prune — the caller does, past the gates, journalled (the
    # run-level test asserts the record leaves the disk). The record is still here:
    assert "prune" not in hit
    assert (tmp_path / "state" / "owned" / f"{rec['launch_id']}.json").exists()

    # Intent cleared (the operator started the stack again) -> same record restores again.
    svc._clear_stop_intent("kiss@r1")
    evidence, _sk, _is, _st = svc._classify_boot_evidence("CURBOOT")
    assert [e.stack for e in evidence] == ["kiss"]

    # A malformed intent file still counts as intent — existence is the signal; failing toward
    # restore would resurrect the stack the operator stopped.
    (tmp_path / "state" / "stop-intent" / "kiss@r1.json").write_text("not json{")
    evidence, skipped, _is, _st = svc._classify_boot_evidence("CURBOOT")
    assert not evidence


def test_an_unreadable_stop_intent_dir_restores_nothing(tmp_path, monkeypatch):
    """When the stop-intent folder itself cannot be read (EACCES/EIO; here a non-directory in its
    place, which takes the same error path), no stack can be shown to be free of an operator stop:
    nothing is restored. The evidence is skipped under its own reason — NOT the intent reason the
    caller prunes — so it is still there for the next boot."""
    svc = _drv(tmp_path, monkeypatch)
    rec = _v1()
    _write_record(tmp_path, rec)
    (tmp_path / "state" / "stop-intent").write_text("not a directory")

    evidence, skipped, _issues, _state = svc._classify_boot_evidence("CURBOOT")
    assert not evidence
    hit = next(s for s in skipped if s["stack"] == "kiss@r1")
    assert hit["reason"] != svc.INTENT_SKIP_REASON and "unreadable" in hit["reason"]
    assert hit["evidence_ids"] == [rec["launch_id"]]
    assert (tmp_path / "state" / "owned" / f"{rec['launch_id']}.json").exists()


def test_stop_writes_intent_and_start_clears_it(tmp_path, monkeypatch):
    """The lifecycle hooks: an applied stack stop leaves the tombstone (even when nothing was
    running — the operator's word stands against any stale leftovers), an applied stack start
    removes it. Component starts deliberately do not clear."""
    svc = _svc(tmp_path)
    intent = tmp_path / "state" / "stop-intent" / "kiss@r1.json"

    assert svc.stop("kiss", apply=True).ok
    assert intent.exists(), "an applied stack stop must record operator intent"
    body = json.loads(intent.read_text())
    assert body["stack"] == "kiss@r1" and body["at"] > 0

    # The applied start path clears it (impl stubbed: only the wrapper hook is under test).
    monkeypatch.setattr(ControllerService, "_start_impl",
                        lambda self, target, **kw: ActionResult(True, "stubbed"))
    assert svc.start("kiss", apply=True).ok
    assert not intent.exists(), "an applied stack start must supersede the stop intent"


def test_boot_restore_run_honors_stop_intent_end_to_end(tmp_path, monkeypatch):
    """The full run: with a standing intent the journal records the skip, nothing is started,
    and the evidence is gone from disk."""
    svc = _drv(tmp_path, monkeypatch)
    _write_record(tmp_path, _v1())
    svc._write_stop_intent(["kiss@r1"])
    calls = []
    monkeypatch.setattr(ControllerService, "start", _stub_start(calls))

    assert svc.boot_restore_run().ok
    assert not calls, "an intent-stopped stack must not be started"
    j = _journal_on_disk(tmp_path)
    assert any("operator stop intent" in s["reason"] for s in j["skipped"])
    assert not list((tmp_path / "state" / "owned").glob("*.json"))


@pytest.mark.slow
def test_stop_intent_scope_is_exactly_the_named_operator_stack_stop(tmp_path, monkeypatch):
    """REVIEW-FOUND rescoping: only a DIRECT, WHOLE-STACK operator stop tombstones — with or
    without a band (the console stops a client with its band, finding 143). A component-scoped
    stop, the daemon's per-band stop, and every internal route (`_operator=False`:
    daemon band release, cascades, owner stops, restart's stop leg, uninstall/clean,
    auto-install) must write nothing — they tombstoned the shared daemon and whole stacks the
    operator never named, and restore then pruned evidence of things legitimately running."""
    svc = _svc(tmp_path)
    intents = tmp_path / "state" / "stop-intent"

    def tombstones():
        return sorted(p.name for p in intents.glob("*.json")) if intents.exists() else []

    assert svc.stop("loraham-kiss-serial", apply=True).ok       # component target
    assert tombstones() == []
    assert svc.stop("daemon", apply=True, band="433").ok        # the daemon on one band
    assert tombstones() == []
    assert svc.stop("kiss", apply=True, _operator=False).ok     # internal route
    assert tombstones() == []
    assert svc.stop("kiss", apply=True, band="433").ok          # the console's client Stop
    assert tombstones() == ["kiss@r1.json"]
    (intents / "kiss@r1.json").unlink()
    assert svc.stop("kiss", apply=True).ok                      # the CLI's
    assert tombstones() == ["kiss@r1.json"]
    # A cascade from that console Stop is the operator's too. Stubbed: kiss's dependents.
    (intents / "kiss@r1.json").unlink()
    monkeypatch.setattr(ControllerService, "stop_dependents", lambda self, t, bands=None: (
        ["graywolf"] if t == "kiss" else []))
    assert svc.stop("kiss", apply=True, band="433", cascade=True).ok
    assert tombstones() == ["graywolf@r1.json", "kiss@r1.json"]


def test_a_refused_start_keeps_the_tombstone(tmp_path, monkeypatch):
    """REVIEW-FOUND: clearing on a FAILED start deleted the tombstone while the stack stayed
    down — the resurrect-after-reboot bug came straight back for unverified-stop leftovers."""
    svc = _svc(tmp_path)
    assert svc.stop("kiss", apply=True).ok
    intent = tmp_path / "state" / "stop-intent" / "kiss@r1.json"
    assert intent.exists()

    monkeypatch.setattr(ControllerService, "_start_impl",
                        lambda self, target, **kw: ActionResult(False, "refused by a gate"))
    assert svc.start("kiss", apply=True).ok is False
    assert intent.exists(), "a refused start must not clear operator intent"

    monkeypatch.setattr(ControllerService, "_start_impl",
                        lambda self, target, **kw: ActionResult(True, "started"))
    assert svc.start("kiss", apply=True).ok
    assert not intent.exists(), "a successful start supersedes the intent"


def test_clean_purge_removes_the_tombstone(tmp_path):
    """REVIEW-FOUND: a clean that promises a fresh slate must not leave stale intent for the
    reinstall to inherit — every reboot would skip the stack as 'operator stopped'."""
    svc = _svc(tmp_path)
    assert svc.stop("kiss", apply=True).ok
    intent = tmp_path / "state" / "stop-intent" / "kiss@r1.json"
    assert intent.exists()
    res = svc.clean("kiss", apply=True, purge=True)
    assert res.ok, res.summary
    assert not intent.exists(), "clean --purge must remove the stop tombstone"


@pytest.mark.slow
def test_round2_scoping_regressions(tmp_path, monkeypatch):
    """Round-2 review closures, each its own micro-case:
    (a) a BLOCKED daemon stop whose DEPENDENT went unverified must not tombstone the daemon;
    (b) an OPERATOR cascade tombstones its dependents (an internal one does not);
    (c) an internal start never clears an operator tombstone;
    (d) a PARTIAL start (components launched, ok=False) does clear it."""
    from lhpc.core.outcomes import CompResult, Outcome
    svc = _svc(tmp_path)
    intents = tmp_path / "state" / "stop-intent"

    # (a) target-scoped UNVERIFIED: fake a stop whose only unverified row belongs to a DEPENDENT.
    def impl_blocked(self, target, **kw):
        return ActionResult(False, "daemon left up", results=(
            CompResult(component="loraham-kiss-tnc", stack="kiss", action="stop",
                       outcome=Outcome.UNVERIFIED, summary="dependent leak"),))
    monkeypatch.setattr(ControllerService, "_stop_impl", impl_blocked)
    assert svc.stop("daemon", apply=True).ok is False
    assert not intents.exists() or not list(intents.glob("*.json")), \
        "a dependent's unverified row must not tombstone the still-running daemon"

    # (b) operator cascade: the nested dependent stop runs with the OUTER operator flag.
    seen = {}
    orig_stop = ControllerService.stop
    def impl_cascade(self, target, _operator=False, **kw):
        if target == "daemon" and "nested" not in seen:
            seen["nested"] = True
            # what _stop_impl does for a cascade dependent, with the threaded flag:
            orig_stop(self, "kiss", apply=True, release_daemon=False, _operator=_operator)
        return ActionResult(True, "ok", results=())
    monkeypatch.setattr(ControllerService, "_stop_impl", impl_cascade)
    assert svc.stop("daemon", apply=True).ok
    assert (intents / "kiss@r1.json").exists(), "operator cascade must tombstone the dependent"
    (intents / "kiss@r1.json").unlink(); (intents / "daemon.json").unlink()
    monkeypatch.undo()
    radios_fixture.write(tmp_path)          # the undo took the default list too (tests/conftest.py _default_hardware)

    # (c)+(d): tombstone kiss, then an INTERNAL start must not clear; a PARTIAL start must.
    assert svc.stop("kiss", apply=True).ok
    assert (intents / "kiss@r1.json").exists()
    monkeypatch.setattr(ControllerService, "_start_impl",
                        lambda self, target, **kw: ActionResult(True, "up"))
    assert svc.start("kiss", apply=True, _operator=False).ok
    assert (intents / "kiss@r1.json").exists(), "an internal start must not clear operator intent"
    from lhpc.core.outcomes import CompResult as _CR
    monkeypatch.setattr(ControllerService, "_start_impl",
                        lambda self, target, **kw: ActionResult(False, "manual required",
                            results=(_CR(component="loraham-kiss-tnc", stack="kiss",
                                         action="start", outcome=Outcome.STARTED,
                                         summary="launched"),)))
    assert svc.start("kiss", apply=True).ok is False
    assert not (intents / "kiss@r1.json").exists(), \
        "a PARTIAL start left the stack running — the tombstone must go"


def test_a_failed_item_keeps_each_components_reason(tmp_path, monkeypatch):
    # zero2w-ref (P12 reboot row): the restore of meshcore failed with "meshcore-node, meshcore-webui did
    # not start/verify" and nothing else. The reason ("not built — build it first") was in the
    # per-component results, which the journal dropped. Now the journal keeps it (additive: ok and
    # summary unchanged) and the restore's own result prints it, so the log carries it.
    from lhpc.core.outcomes import CompResult, Outcome
    svc = _drv(tmp_path, monkeypatch)
    _write_record(tmp_path, _v1())
    results = (CompResult(component="meshcore-gps", action="start", outcome=Outcome.VERIFIED,
                          summary="started"),
               CompResult(component="meshcore-node", action="start", outcome=Outcome.BLOCKED,
                          summary="not built — build it first (lhpc build meshcore)"))

    def stub(self, target, apply=False, stop_owners=False, band="", auto_install_ctx=None, *,
             _before_start_locked=None, _operator=True, position=None, position_note="", inst=None):
        if _before_start_locked is not None:
            refusal = _before_start_locked()
            if refusal is not None:
                return refusal
        return ActionResult(False, "Run FAILED for 'x': meshcore-node did not start/verify.",
                            results=results)
    monkeypatch.setattr(ControllerService, "start", stub)
    res = svc.boot_restore_run()
    item = _journal_on_disk(tmp_path)["items"][0]
    assert item["result"]["ok"] is False
    assert item["result"]["summary"] == "Run FAILED for 'x': meshcore-node did not start/verify."
    assert item["result"]["components"] == [
        {"component": "meshcore-node", "outcome": Outcome.BLOCKED.value,
         "reason": "not built — build it first (lhpc build meshcore)"}]
    assert any("meshcore-node" in d and "not built — build it first" in d for d in res.details), res.details


def test_a_failed_item_with_a_null_result_does_not_crash_the_summary(tmp_path, monkeypatch):
    # A damaged or hand-edited journal can hold "result": null (the item's initial value); the
    # reason lines must skip it, never raise inside the restore run.
    svc = _drv(tmp_path, monkeypatch)
    _write_record(tmp_path, _v1())
    monkeypatch.setattr(ControllerService, "start", _stub_start([], ok=False))
    real = type(svc)._boot_settle_item

    def settle(self, journal, item, res, **kw):
        real(self, journal, item, res, **kw)
        item["result"] = None
    monkeypatch.setattr(type(svc), "_boot_settle_item", settle)
    res = svc.boot_restore_run()
    assert res.data.get("driver_completed") is True and res.details == []


# ---- C11: an optional part the operator started on its own comes back after its stack ----------
_MESHCORE = StackMeta(stack_id="meshcore", main="meshcore-node", interactive_main=False,
                      declared_bands=(), fixed_band="868", restorable_parts=("meshcore-webui",))


def _mc_ev(**over):
    base = dict(launch_id="M1", stack="meshcore", component="meshcore-node", band="868",
                launched_at=1000.0, start_scope="stack", requested_target="meshcore")
    base.update(over)
    return Evidence(**base)


def _webui_ev(launch_id="W1"):
    return _mc_ev(launch_id=launch_id, component="meshcore-webui", start_scope="component",
                  requested_target="meshcore-webui")


def test_parts_the_plan_names_a_part_started_on_its_own():
    plan = br.derive_plan([_mc_ev(), _webui_ev()], {"meshcore": _MESHCORE}, "daemon")
    assert len(plan.items) == 1 and plan.items[0]["components"] == ["meshcore-webui"]
    assert sorted(plan.items[0]["evidence_ids"]) == ["M1", "W1"]    # consumed with the item


def test_parts_a_stopped_part_left_no_record_and_is_not_named():
    plan = br.derive_plan([_mc_ev()], {"meshcore": _MESHCORE}, "daemon")
    assert plan.items[0]["components"] == []


def test_parts_a_part_alone_never_widens_to_its_stack():
    plan = br.derive_plan([_webui_ev()], {"meshcore": _MESHCORE}, "daemon")
    assert not plan.items and plan.skipped[0]["reason"] == "no main-component evidence"
    node_alone = _mc_ev(start_scope="component", requested_target="meshcore-node")
    plan = br.derive_plan([node_alone, _webui_ev()], {"meshcore": _MESHCORE}, "daemon")
    assert not plan.items and "never widened" in plan.skipped[0]["reason"]


def test_parts_only_eligible_parts_and_each_once(tmp_path):
    metas = _svc(tmp_path)._boot_stack_metas()        # the real rule (optional_role), not a list here
    assert "meshcom-gps-relay" not in metas["meshcom"].restorable_parts
    relay = Evidence(launch_id="R1", stack="meshcom", component="meshcom-gps-relay", band="433",
                     launched_at=1000.0, start_scope="component",
                     requested_target="meshcom-gps-relay")
    main = Evidence(launch_id="Q1", stack="meshcom", component=metas["meshcom"].main, band="433",
                    launched_at=1000.0, start_scope="stack", requested_target="meshcom")
    plan = br.derive_plan([main, relay], metas, "daemon")
    assert plan.items[0]["components"] == []                        # the fixture is never replayed
    plan = br.derive_plan([_mc_ev(), _webui_ev("W1"), _webui_ev("W2")], metas, "daemon")
    assert plan.items[0]["components"] == ["meshcore-webui"]        # two records, one start


@pytest.mark.parametrize("components, accepted", [
    ([], True), ("absent", True),                    # "absent": a journal from before C11
    (["meshcore-webui"], True), ("meshcore-webui", False), ([""], False)])
def test_parts_journal_item_components(tmp_path, components, accepted):
    paths = _svc(tmp_path)._paths
    item = br.new_item("i1", "stack", target="meshcore", band="868", evidence_ids=("a",))
    if components == "absent":
        del item["components"]
    else:
        item["components"] = components
    j = br.new_journal(boot_id="B", pid=42, process_start_time=7, items=[item])
    br.journal_path(paths).parent.mkdir(parents=True, exist_ok=True)
    br.journal_path(paths).write_text(json.dumps(j))
    loaded, state = br.load_journal(paths)
    if accepted:
        assert (state, loaded) == ("valid", j)
    else:
        assert state.startswith("unsafe:") and loaded is None, state  # rule-10: a state 'unsafe: <why>'; its kind is the lead, the why is wording


def _parts_stub(calls, *, stack_ok=True, part_ok=True, part_result="typed"):
    """The lifecycle's shape: a part's start carries the part's own typed CompResult."""
    from lhpc.core.outcomes import CompResult, Outcome

    def stub(self, target, apply=False, stop_owners=False, band="", auto_install_ctx=None, *,
             _before_start_locked=None, _operator=True, position=None, position_note="", inst=None):
        calls.append({"target": target, "band": band})
        if _before_start_locked is not None:
            refusal = _before_start_locked()
            if refusal is not None:
                return refusal
        if target == "meshcore":
            return ActionResult(stack_ok, f"{target} {'started' if stack_ok else 'did not start'}")
        if part_result == "skipped":        # an optional GUI part without a display: accepted, ok=True
            return ActionResult(True, f"Run applied for '{target}'.", results=(CompResult(
                target, "start", Outcome.SKIPPED, stack="meshcore",
                summary="needs a graphical session; none is running on this box"),))
        if part_result == "untyped":        # no typed result for the part at all
            return ActionResult(True, f"Run applied for '{target}'.")
        return ActionResult(part_ok, f"{target} {'started' if part_ok else 'did not start: not built'}",
                            results=(CompResult(target, "start",
                                                Outcome.VERIFIED if part_ok else Outcome.FAILED,
                                                stack="meshcore",
                                                summary="" if part_ok else "not built"),))
    return stub


def _mc_records(tmp_path):
    _write_record(tmp_path, _v1(stack="meshcore", comp="meshcore-node", band="868"))
    _write_record(tmp_path, _v1(pid=999998, stack="meshcore", comp="meshcore-webui", band="868",
                                requested_target="meshcore-webui", start_scope="component"))


def test_parts_the_executor_starts_the_part_after_the_stack(tmp_path, monkeypatch):
    svc = _drv(tmp_path, monkeypatch)
    _mc_records(tmp_path)
    calls = []
    monkeypatch.setattr(ControllerService, "start", _parts_stub(calls))
    res = svc.boot_restore_run()
    assert [c["target"] for c in calls] == ["meshcore", "meshcore-webui"]
    assert calls[1]["band"] == "868"
    item = _journal_on_disk(tmp_path)["items"][0]
    assert item["state"] == "succeeded"
    assert item["result"]["parts"] == [{"component": "meshcore-webui", "outcome": "started",
                                        "reason": "meshcore-webui started"}]
    assert res.ok


def test_parts_a_failed_stack_starts_no_part(tmp_path, monkeypatch):
    svc = _drv(tmp_path, monkeypatch)
    _mc_records(tmp_path)
    calls = []
    monkeypatch.setattr(ControllerService, "start", _parts_stub(calls, stack_ok=False))
    r = svc.boot_restore_run()
    assert not r.ok and r.data["driver_completed"]  # the stack failed; the run completed
    assert [c["target"] for c in calls] == ["meshcore"]
    item = _journal_on_disk(tmp_path)["items"][0]
    assert item["state"] == "failed"
    assert item["result"]["parts"] == [{"component": "meshcore-webui", "outcome": "not started",
                                        "reason": "the stack start failed"}]
    assert item["result"]["components"] == []       # the stack's OWN failed components only


def test_parts_a_failed_part_does_not_fail_the_stack(tmp_path, monkeypatch):
    svc = _drv(tmp_path, monkeypatch)
    _mc_records(tmp_path)
    monkeypatch.setattr(ControllerService, "start", _parts_stub([], part_ok=False))
    res = svc.boot_restore_run()
    item = _journal_on_disk(tmp_path)["items"][0]
    assert item["state"] == "succeeded"
    assert item["result"]["parts"][0]["outcome"] == "failed"
    assert "not built" in item["result"]["parts"][0]["reason"]
    assert "1 optional part(s) not started" in res.summary
    assert any("part meshcore-webui failed" in d and "not built" in d for d in res.details)


@pytest.mark.parametrize("shape,outcome,why", [
    ("skipped", "skipped", "needs a graphical session"),     # ok=True, yet the part is not running
    ("untyped", "not started", "Run applied"),               # no typed result: never "started"
])
def test_parts_an_accepted_but_not_started_part_is_reported(tmp_path, monkeypatch, shape, outcome,
                                                            why):
    # Gate-1 finding: the outcome came from `r.ok`, and the lifecycle returns ok=True for an optional
    # GUI part SKIPPED for want of a display (Sideband at boot), so it was recorded "started".
    svc = _drv(tmp_path, monkeypatch)
    _mc_records(tmp_path)
    monkeypatch.setattr(ControllerService, "start", _parts_stub([], part_result=shape))
    res = svc.boot_restore_run()
    item = _journal_on_disk(tmp_path)["items"][0]
    assert item["state"] == "succeeded"                                   # the stack is running
    part = item["result"]["parts"][0]
    assert part["outcome"] == outcome and why in part["reason"], part
    assert "1 optional part(s) not started" in res.summary
    assert any(f"part meshcore-webui {outcome}" in d for d in res.details), res.details


def test_parts_all_start_before_the_one_settle_write(tmp_path, monkeypatch):
    svc = _drv(tmp_path, monkeypatch)
    _mc_records(tmp_path)
    events = []
    stub = _parts_stub(events)
    monkeypatch.setattr(ControllerService, "start", stub)
    real_prune, real_write = type(svc)._boot_prune_evidence, br.write_journal

    def prune(self, ids):
        events.append({"target": "PRUNE"})
        return real_prune(self, ids)

    def write(paths, journal):
        items = journal.get("items") or []
        if items and items[0].get("state") in ("succeeded", "failed"):
            events.append({"target": "SETTLE-WRITE",
                           "parts": (items[0].get("result") or {}).get("parts")})
        return real_write(paths, journal)
    monkeypatch.setattr(type(svc), "_boot_prune_evidence", prune)
    monkeypatch.setattr(br, "write_journal", write)
    assert svc.boot_restore_run().ok
    order = [e["target"] for e in events]
    assert order[:4] == ["meshcore", "meshcore-webui", "PRUNE", "SETTLE-WRITE"]
    assert events[3]["parts"][0]["component"] == "meshcore-webui"


# --- CO-18/CO-19: the repeater after a reboot, and the reason of a refused start -------------------

def _start_after_the_openhop_check(record):
    """start() as far as boot restore sees it: the openHop store check (`start_ensure` -> blocked())
    runs under admission BEFORE the claim hook, and its refusal returns without the hook."""
    from lhpc.core import openhop_store as ohs

    def stub(self, target, apply=False, stop_owners=False, band="", auto_install_ctx=None, *,
             _before_start_locked=None, _operator=True, position=None, position_note="", inst=None):
        record.append(target)
        why = ohs.blocked(self, inst=None) if target == "meshcore" else ""
        if why:
            return ActionResult(False, f"Cannot start {target}: {why}")
        refusal = _before_start_locked() if _before_start_locked is not None else None
        return refusal if refusal is not None else ActionResult(True, "started")
    return stub


def test_a_repeater_of_the_earlier_boot_is_restored(tmp_path, monkeypatch):
    """CO-18: the earlier boot's meshcore-node record is the restore's evidence; the
    openHop store check counted it as an unverified stop, so the restore never reached its claim."""
    svc = _drv(tmp_path, monkeypatch)
    monkeypatch.setattr(lifecycle_mod, "current_boot_id", lambda: "CURBOOT")
    _write_record(tmp_path, _v1(stack="meshcore", comp="meshcore-node", band="868"))
    calls = []
    monkeypatch.setattr(ControllerService, "start", _start_after_the_openhop_check(calls))
    res = svc.boot_restore_run()
    assert res.ok, res.summary
    assert [i["state"] for i in _journal_on_disk(tmp_path)["items"]] == ["succeeded"]


def test_a_start_refused_before_the_claim_names_its_reason(tmp_path, monkeypatch):
    """CO-19: the refusal of a start that never reached the claim hook was dropped; the run said
    only "1 pending (run truncated …)". The item keeps it, and the run's summary (round 1 F3: the
    summary itself, not only its details) and the status name it."""
    svc = _drv(tmp_path, monkeypatch)
    _write_record(tmp_path, _v1())
    calls = []
    monkeypatch.setattr(ControllerService, "start",
                        _stub_start(calls, ok=False, call_hook=False, summary="Cannot start kiss: busy"))
    res = svc.boot_restore_run()
    assert not res.ok and res.summary == ("Boot restore: 0 restored, 1 pending (run truncated — "
                                          "restart the unit to continue; kiss@r1 not attempted — "
                                          "Cannot start kiss: busy).")
    (item,) = _journal_on_disk(tmp_path)["items"]
    assert item["state"] == "pending" and item["result"] == {"ok": False,
                                                             "summary": "Cannot start kiss: busy"}
    st = svc.boot_restore_status()
    assert st["state"] == "truncated" and st["reason"] == "kiss@r1: not attempted — Cannot start kiss: busy"


# --- stage L5: items by radio (D14, D15; B4 commit 4) -------------------------------------------

@pytest.mark.parametrize("rid,rows,reason", [
    (None, None, "a band item from before 0.14.0 (W12: nothing converted)"),          # no rid: 0.13.x record
    ("R1", None, "a band item from before 0.14.0 (W12: nothing converted)"),          # not a radio id: the same
    ("r9", None, "radio r9 no longer exists"),
    ("r1", (radios.Radio("r1", "low", "loraham", "433", enabled=False),
            radios.Radio("r2", "high", "loraham", "868")), "radio r1 is disabled"),
])
def test_a_band_item_is_restored_only_on_its_enabled_radio(tmp_path, monkeypatch, rid, rows, reason):
    if rows is not None:
        radios_fixture.write(tmp_path, rows)
    svc = _drv(tmp_path, monkeypatch)
    rec = _v1()
    rec.pop("rid", None)
    if rid is not None:
        rec["rid"] = rid
    _write_record(tmp_path, rec)
    calls = []
    monkeypatch.setattr(ControllerService, "start", _stub_start(calls))
    res = svc.boot_restore_run()
    assert res.ok and calls == []                                     # nothing started
    j = _journal_on_disk(tmp_path)
    assert j["items"] == [] and [(s["stack"], s["reason"]) for s in j["skipped"]] == [(f"kiss@{br.rid_of(rid)}" if br.rid_of(rid)
                                                                                       else "kiss", reason)]
    assert j["skipped"][0]["evidence_ids"] == [rec["launch_id"]]


def test_an_item_on_its_radio_is_restored_with_its_rid(tmp_path, monkeypatch):
    svc = _drv(tmp_path, monkeypatch)
    _write_record(tmp_path, _v1())                                    # kiss on 433, r1's instance
    calls = []
    monkeypatch.setattr(ControllerService, "start", _stub_start(calls))
    assert svc.boot_restore_run().ok
    assert calls == [{"target": "kiss", "band": "433"}]
    item = _journal_on_disk(tmp_path)["items"][0]
    assert (item["target"], item["band"], item["rid"]) == ("kiss@r1", "433", "r1")


def test_two_main_records_of_one_instance_on_two_bands_are_ambiguous(tmp_path, monkeypatch):
    # K4b: two radios are two instances (each restored on its own); one instance with main records on two bands is
    # the ambiguity left, and nothing of it is started.
    svc = _drv(tmp_path, monkeypatch)
    _write_record(tmp_path, _v1())
    _write_record(tmp_path, _v1(pid=999997, nonce="cd" * 16, band="868", rid="r1"))
    calls = []
    monkeypatch.setattr(ControllerService, "start", _stub_start(calls))
    assert svc.boot_restore_run().ok and calls == []
    reasons = {s["reason"] for s in _journal_on_disk(tmp_path)["skipped"]}
    assert reasons == {"conflicting main records on different bands or radios"}


@pytest.mark.parametrize("value", ["r1", "r99", "r0", "r100", "R1", "r01", " r1", "r1\n", "", None, 1, ["r1"]])
def test_a_journal_items_rid_is_a_radio_id_or_absent(value):
    item = br.new_item("i1", "stack", target="kiss", band="433", evidence_ids=("a",))
    item["rid"] = value
    ok = isinstance(value, str) and value in ("r1", "r99")
    assert (br._validate_item(item) == "") is ok
    assert br.rid_of(value) == (value if ok else "")


def test_an_item_whose_radio_moved_band_is_refused_naming_both_bands(tmp_path, monkeypatch):
    # G2-0.14.0-1 item 3: the saved rid exists and is enabled, but it is on another band now; starting it there would
    # launch the client on another band, so the item is refused, naming why (K4b: an item starts its own radio's
    # instance, `<stack>@<rid>`; the band caller's rule, the band's first radio, is gone).
    rows, rid, reason = ((radios.Radio("r1", "low", "loraham", "868"), radios.Radio("r2", "high", "loraham", "433")),
                         "r1", "radio r1 is on 868 MHz now, not 433 MHz")
    radios_fixture.write(tmp_path, rows)
    svc = _drv(tmp_path, monkeypatch)
    rec = {**_v1(), "rid": rid}                                       # kiss on 433, the radio it ran on
    _write_record(tmp_path, rec)
    calls = []
    monkeypatch.setattr(ControllerService, "start", _stub_start(calls))
    res = svc.boot_restore_run()
    assert res.ok and calls == []                                     # nothing started on another radio
    j = _journal_on_disk(tmp_path)
    assert j["items"] == [] and [(s["stack"], s["reason"]) for s in j["skipped"]] == [(f"kiss@{rid}", reason)]


def test_a_disabled_second_radio_of_the_band_does_not_block_the_restore(tmp_path, monkeypatch):
    # G2-0.14.0-1 item 3 (its mutation check): only the band's ENABLED radios count; a disabled r2 on 433 leaves r1 the
    # band's one radio, so the saved kiss/433/r1 is restored on r1.
    radios_fixture.write(tmp_path, (radios.Radio("r1", "low", "loraham", "433"),
                                    radios.Radio("r2", "hat", "waveshare-sx1262", "433", enabled=False)))
    svc = _drv(tmp_path, monkeypatch)
    _write_record(tmp_path, _v1())                                    # kiss on 433, r1's instance
    calls = []
    monkeypatch.setattr(ControllerService, "start", _stub_start(calls))
    assert svc.boot_restore_run().ok
    assert calls == [{"target": "kiss", "band": "433"}]


def test_boot_restore_starts_only_the_unserved_radios_daemon(tmp_path, monkeypatch):
    from lhpc.core import radio_daemon as _rd
    from lhpc.core import radio_start as _rs
    # K8f S4-4a2 (G1-K8F-S4-D3 B4): restore the unserved daemon INSTANCES of the records, never a band; red on fd487a09: one band item -> start(daemon, band="433") with no instance (both radios' daemons)
    svc = _drv(tmp_path, monkeypatch)
    radios_fixture.write(tmp_path, (radios_fixture.R1, radios_fixture.R2))           # r1 + r2, both 433
    for i, rid in enumerate(("r1", "r2")):
        rec = _v1(pid=100 + i, stack="daemon", comp="loraham-daemon", band="433", nonce=f"{i:02d}" * 16)
        rec["rid"] = rid
        _write_record(tmp_path, rec)
    monkeypatch.setattr(ControllerService, "_daemon_arbitrated_bands", lambda self, radio: (["433"], {}))
    monkeypatch.setattr(ControllerService, "_daemon_claimed_bands", lambda self: ["433"])
    monkeypatch.setattr(_rs, "_daemon_procs", lambda s: [_rd.DaemonProc(300, "id", rid="r1", band="433")])
    calls = []

    def start(self, target, apply=False, stop_owners=False, band="", auto_install_ctx=None, *,
              _before_start_locked=None, _operator=True, position=None, position_note="", inst=None):
        calls.append((target, band, getattr(inst, "rid", "")))
        return (_before_start_locked() if _before_start_locked else None) or ActionResult(True, "started")
    monkeypatch.setattr(ControllerService, "start", start)
    assert svc.boot_restore_run().ok
    assert calls == [("daemon", "433", "r2")], calls



@pytest.mark.parametrize("procs, says", [
    ([("unknown", "", "")], "a daemon process that cannot be told runs (it may be daemon@r2)"),
    ([("id", "r2", "868")], "daemon@r2 runs on 868 MHz, recorded on 433")])
def test_a_radios_daemon_item_that_cannot_be_reconciled_fails_by_name_and_starts_nothing(tmp_path, monkeypatch, procs, says):
    # G1-K8F-S4-4A B1 (an untold daemon process: was "succeeded" without a start) and B2 (the radio's daemon on
    # another band than recorded: was a second start of daemon@r2 on 433); red on 09b07002
    from lhpc.core import radio_daemon as _rd
    from lhpc.core import radio_start as _rs
    svc = _drv(tmp_path, monkeypatch)
    radios_fixture.write(tmp_path, (radios_fixture.R1, radios_fixture.R2))           # r1 + r2, both 433
    rec = _v1(pid=101, stack="daemon", comp="loraham-daemon", band="433", nonce="01" * 16)
    rec["rid"] = "r2"
    _write_record(tmp_path, rec)
    monkeypatch.setattr(ControllerService, "_daemon_arbitrated_bands", lambda self, radio: (["433"], {}))
    monkeypatch.setattr(ControllerService, "_daemon_claimed_bands", lambda self: [])
    monkeypatch.setattr(_rs, "_daemon_procs", lambda s: [_rd.DaemonProc(300 + i, k, rid=r, band=b)
                                                         for i, (k, r, b) in enumerate(procs)])
    calls = []
    monkeypatch.setattr(ControllerService, "start", _stub_start(calls))
    svc.boot_restore_run()
    item = _journal_on_disk(tmp_path)["items"][0]
    assert not calls and item["state"] == "failed" and says in item["result"]["summary"], item
