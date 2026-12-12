"""K8f S4-3 (K8F-S4-DESIGN-v4 S4b/S4c rows in service_lifecycle_ops): a start, a post-start re-run and the post-start
outcome lines are about the instance the operator named or the instance that runs, never the fallback radio of the
band. Two radios on 433 (r1, r2)."""
import dataclasses
import json
import subprocess
import sys

import pytest
import radios_fixture

from lhpc.core import commands, instances
from lhpc.core import runtime_fs
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem, Listener
from lhpc.core.services import ControllerService
from seams import seed_framing_driver


def _svc(tmp_path, r2=radios_fixture.R2, r1=radios_fixture.R1, listeners=()):
    radios_fixture.write(tmp_path, (r1, r2))                         # r1 on 433, r2 on 433 unless named
    seed_framing_driver(tmp_path)                                     # a Reticulum node built at the pins
    return ControllerService(system=FakeSystem(listeners=list(listeners)).system, paths=Paths(runtime_root=tmp_path))


def test_a_poststart_judges_the_identity_of_its_own_instance(tmp_path):
    # meshcom@r1 has its own callsign, meshcom@r2 none (no global call): a post-start re-run of meshcom@r2 is refused on
    # r2's identity with r2's remedy; meshcom@r1 passes the identity gate. red on f6c9fe2c: both judged by the band's
    # fallback instance (r1), so meshcom@r2 passed the gate
    svc = _svc(tmp_path)
    r1 = instances.parse_target(svc, "meshcom@r1", "start")[1]
    r2 = instances.parse_target(svc, "meshcom@r2", "start")[1]
    assert svc.save_config_bundle("meshcom", values={"mc_callsign": "DL9XYZ-1"}, inst=r1).ok
    res2 = svc.poststart("meshcom", apply=True, inst=r2)
    assert not res2.ok and "a callsign is required" in res2.summary, res2.summary
    assert (res2.data or {}).get("enforce_fields") == ["c_mc_callsign"]
    assert res2.next_commands and res2.next_commands[0].split()[:3] == ["lhpc", "config", "meshcom@r2"], res2.next_commands
    res1 = svc.poststart("meshcom", apply=True, inst=r1)
    assert "a callsign is required" not in res1.summary, res1.summary
    assert any("start it first (lhpc stack start meshcom@r1)" in d for d in res1.details), res1.details   # its own


def test_a_terminal_client_start_names_the_stack_instance_of_its_radio(tmp_path):
    # a direct start of voice's terminal client on r2 is refused (only a stack start generates its config); the
    # remedy is that radio's stack start. red on f6c9fe2c: "voice@<rid>" (two radios able, the instance not passed)
    svc = _svc(tmp_path)
    target, inst = instances.parse_target(svc, "loraham-voice-cli@r2", "start")[:2]
    for apply in (False, True):
        res = svc.start(target, apply=apply, inst=inst)
        assert not res.ok and res.next_commands == ["lhpc stack start voice@r2"], (apply, res.next_commands)


def _process():
    """A REAL process (start_new_session) past its exec when this returns (it said so), running until its stdin
    closes: no clock, no polling."""
    p = subprocess.Popen([sys.executable, "-c", "import sys; print('up', flush=True); sys.stdin.read()"],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, start_new_session=True)
    assert p.stdout.readline() == "up\n"
    return p


def _end(p):
    p.stdin.close(); p.wait(); p.stdout.close()


def _live_main(life, stack, comp, rid, band):
    """A REAL running main of `comp` on radio `rid` (`band`), recorded as a start records it."""
    p = _process()
    assert life.record_launch(stack, comp, p.pid, band, ident=life._capture_identity(p.pid), role="",
                              extra={"rid": rid})
    return p


def _ceased_post_record(life, stack, comp, band, binding, result):
    """A detached post-runner record bound to `binding` whose runner has exited (its outcome is final)."""
    p = _process()
    assert life.record_launch(stack, comp, p.pid, band, ident=life._capture_identity(p.pid), role="post",
                              binding=binding,
                              extra={"post_uid": f"u{p.pid}", "result_path": str(result), "log_path": str(result)})
    _end(p)


def _steps(path, label, outcome):
    runtime_fs.ensure_dir(Paths(runtime_root=path.parents[2]), path.parent)
    path.write_text(json.dumps({"steps": [{"kind": "exec", "label": label, "outcome": outcome, "rc": 0,
                                           "attempts": 3, "elapsed_s": 9.0}]}))


@pytest.mark.needs_session
@pytest.mark.parametrize("r2", [radios_fixture.R2, radios_fixture.R2_868], ids=["one-band", "two-bands"])
def test_post_start_outcomes_of_two_instances_are_each_their_own(tmp_path, set_call, r2):
    # meshtastic runs on r1 (433) and on r2 (433, or 868), each with its own verified main, a required (synchronous)
    # outcome and a detached outcome (r1's required step applied, r2's failed): both instances' outcomes are shown,
    # each re-apply naming its own instance; on two bands each block is read on its instance's band. red on
    # f6c9fe2c: one binding of any radio (rid None) judged both, so r2's required block and r2's detached outcome
    # (bound to r2's main) were dropped, and the re-apply line read "meshtastic@<rid>"
    svc = _svc(tmp_path, r2)
    set_call(svc)
    life = svc._lifecycle()
    stack = svc.stack("meshtastic")
    comp = stack.component("meshtastic")
    bands = {"r1": "433", "r2": r2.band}
    procs = [_live_main(life, stack, comp, rid, bands[rid]) for rid in ("r1", "r2")]
    try:
        for rid in ("r1", "r2"):
            binding = life._binding_for(comp.id, bands[rid], instances.copy_of(svc, "meshtastic", rid)[0])
            assert binding is not None, rid
            req = life.paths.under("state", "post", life.required_result_leaf(binding))
            runtime_fs.ensure_dir(life.paths, req.parent)
            req.write_text(json.dumps({"v": 1, "meta": {"comp": comp.id, "band": bands[rid], "role": "required"},
                                       "binding": binding, "done": True,
                                       "steps": [{"kind": "exec", "label": f"region-{rid}",
                                                  "outcome": "ok" if rid == "r1" else "failed",
                                                  "rc": 0, "attempts": 1, "elapsed_s": 1.0}]}))
            det = life.paths.under("state", "post", f"detached-{rid}.json")
            _steps(det, f"owner-{rid}", "exhausted")
            _ceased_post_record(life, stack, comp, bands[rid], binding, det)
        lines = svc._post_start_outcomes(comp.id)
        region = [ln for ln in lines if "region-" in ln]
        assert len(region) == 2 and region[0] == "post-start: region-r1 applied after 1.0s", lines
        assert region[1] == ("post-start: region-r2 FAILED (exit 0) after 1.0s — see the post-start log; re-apply with: "
                             "lhpc stack poststart meshtastic@r2"), lines
        for rid in ("r1", "r2"):
            assert any(f"owner-{rid} NOT applied" in ln and ln.endswith(f"lhpc stack poststart meshtastic@{rid}")
                       for ln in lines), (rid, lines)
    finally:
        for p in procs:
            _end(p)


@pytest.mark.needs_session
def test_a_post_record_whose_main_two_instances_claim_is_shown_for_neither(tmp_path, set_call):
    # one live main recorded for meshtastic@r1 AND @r2 (a duplicated record): both bindings are that main, so a detached
    # post record bound to it belongs to no ONE instance and is not shown, never under r1's name. red on e0ae538e (the
    # first match, r1, was taken: "re-apply with: lhpc stack poststart meshtastic@r1")
    svc = _svc(tmp_path)
    set_call(svc)
    life = svc._lifecycle()
    stack = svc.stack("meshtastic")
    comp = stack.component("meshtastic")
    p = _live_main(life, stack, comp, "r1", "433")
    try:
        assert life.record_launch(stack, comp, p.pid, "433", ident=life._capture_identity(p.pid), role="",
                                  extra={"rid": "r2"})
        b1, b2 = (life._binding_for(comp.id, "433", instances.copy_of(svc, "meshtastic", r)[0]) for r in ("r1", "r2"))
        assert b1 is not None and (b1["main_pid"], b1["main_starttime"]) == (b2["main_pid"], b2["main_starttime"])
        det = life.paths.under("state", "post", "detached-dup.json")
        _steps(det, "owner-dup", "exhausted")
        _ceased_post_record(life, stack, comp, "433", b2, det)
        lines = svc._post_start_outcomes(comp.id)
        assert not [ln for ln in lines if "owner-dup" in ln], lines
    finally:
        _end(p)


def test_the_reticulum_internet_verdict_of_a_start_is_its_own_instances(tmp_path):
    # reticulum@r1 has the Internet interface off, @r2 on with a network name and no passphrase: a start of r2 is
    # refused on r2's own settings, r1 plans. red on f6c9fe2c: both judged by the band's fallback instance (r1, off).
    # Two SPI boards on 868: Reticulum runs on 868 only.
    from lhpc.core import radios
    from lhpc.core import reticulum_interfaces as ri
    svc = _svc(tmp_path, r1=radios.Radio("r1", "a", "uputronics", "868", ce="ce0"),
               r2=radios.Radio("r2", "b", "uputronics", "868", ce="ce1"))
    r1 = instances.parse_target(svc, "reticulum@r1", "start")[1]
    r2 = instances.parse_target(svc, "reticulum@r2", "start")[1]
    assert svc.save_config_bundle("reticulum", values={
        "file_internet_enabled": "yes", "file_internet_host": "hub.example.org", "file_internet_port": "4965",
        "file_internet_ifac_netname": "private"}, inst=r2).ok
    res2 = svc.start("reticulum", apply=False, inst=r2)
    assert not res2.ok and (res2.data or {}).get("reason") == ri.REASON_IFAC_KEY_MISSING, res2.summary
    res1 = svc.start("reticulum", apply=False, inst=r1)
    assert res1.ok, res1.summary


@pytest.mark.parametrize("r2_main, shown", [((999, 1), []), ((111, 5), ["r2"])], ids=["r2-bound-elsewhere", "r2-bound"])
def test_a_running_instance_without_a_verified_main_owns_no_post_record(tmp_path, monkeypatch, r2_main, shown):
    # G1-K8F-S4-3-RE B1 (DEC-W409n: measured not present, pinned): meshtastic runs on r1 and r2 (a known set), r1 has
    # no verified main (no binding), r2 one; a ceased post record bound to main (111, 5). r2 bound to another main: the
    # record is shown for nobody, never as r1's; r2 bound to it: shown as r2's, not discarded beside r1's None
    from lhpc.core.lifecycle import Lifecycle
    svc = _svc(tmp_path)
    r1, r2 = (instances.copy_of(svc, "meshtastic", r)[0] for r in ("r1", "r2"))
    monkeypatch.setattr(instances, "running_insts", lambda s, sid: [r1, r2])
    binds = {"r1": None, "r2": {"main_launch_id": "l2", "main_pid": r2_main[0], "main_starttime": r2_main[1]}}
    monkeypatch.setattr(Lifecycle, "_binding_for", lambda self, comp_id, band, inst=None: binds[inst.rid] if inst else None)
    result = tmp_path / "result.json"
    _steps_at(result, "owner", "exhausted")
    rec = {"band": "433", "main_pid": 111, "main_starttime": 5, "result_path": str(result), "stack": "meshtastic"}
    monkeypatch.setattr(Lifecycle, "owned_records",
                        lambda self, comp_id, band=None, role="", rid=None: [rec] if role == "post" else [])
    monkeypatch.setattr(Lifecycle, "_original_ceased", lambda self, r: True)
    lines = [ln for ln in svc._post_start_outcomes("meshtastic") if "owner NOT applied" in ln]
    assert [ln.rsplit("meshtastic@", 1)[1] for ln in lines] == shown, lines


def _steps_at(path, label, outcome):
    path.write_text(json.dumps({"steps": [{"kind": "exec", "label": label, "outcome": outcome, "rc": 0,
                                           "attempts": 1, "elapsed_s": 1.0}]}))


@pytest.mark.needs_session
def test_a_poststart_rerun_on_one_radio_keeps_the_other_radios_result(tmp_path, set_call):
    # intended: `lhpc stack poststart meshtastic@r2` re-runs r2's post-start only: r1's required-result file and its
    # "NOT applied ... re-apply with" status line stay. red on b8da243c: the re-run's runner cancel took the binding
    # of the first verified main of ANY radio on the band (r1's record lists first) and deleted r1's result file
    ports = (4403, 9443, 4536, 9576)                                 # r1's and r2's API and web ports: both RUNNING
    svc = _svc(tmp_path, listeners=[Listener("ipv4", "0.0.0.0", p, p) for p in ports]
               + [Listener("ipv4", "127.0.0.1", p, p + 1) for p in ports])
    set_call(svc)
    life = svc._lifecycle()
    stack = svc.stack("meshtastic")
    comp = stack.component("meshtastic")
    # records list by file name `<comp>__<band>__<pid>__<nonce>`: r1 gets the smaller pid string, so it lists first
    procs = sorted((_process(), _process()), key=lambda p: str(p.pid))
    result = {}
    try:
        for rid, p in zip(("r1", "r2"), procs, strict=True):
            assert life.record_launch(stack, comp, p.pid, "433", ident=life._capture_identity(p.pid), role="",
                                      extra={"rid": rid})
            binding = life._binding_for(comp.id, "433", instances.copy_of(svc, "meshtastic", rid)[0])
            assert binding is not None, rid
            result[rid] = life.paths.under("state", "post", life.required_result_leaf(binding))
            runtime_fs.ensure_dir(life.paths, result[rid].parent)
            result[rid].write_text(json.dumps({"v": 1, "meta": {"comp": comp.id, "band": "433", "role": "required"},
                                               "binding": binding, "done": True,
                                               "steps": [{"kind": "exec", "label": f"region-{rid}",
                                                          "outcome": "exhausted", "rc": 0, "attempts": 3,
                                                          "elapsed_s": 9.0}]}))
        before = [ln.strip() for ln in svc.status("meshtastic").details if "region-r1" in ln]
        assert len(before) == 1 and "NOT applied" in before[0] and before[0].endswith("meshtastic@r1"), before
        target, r2 = instances.parse_target(svc, "meshtastic@r2", "start")[:2]
        assert svc.save_config_bundle("meshtastic", values={"node_name": "Node R2", "node_short": "NR2"}, inst=r2).ok
        res = svc.poststart(target, apply=True, inst=r2)
        assert procs[0].poll() is None and procs[1].poll() is None, res.details
        assert [(r.component, r.action) for r in res.results] == [("meshtastic", "poststart")], res.details  # r2's re-run ran
        assert not result["r2"].exists(), res.details                    # and dropped r2's own old result
        assert result["r1"].exists(), res.details
        assert [ln.strip() for ln in svc.status("meshtastic").details if "region-r1" in ln] == before, res.details
    finally:
        for p in procs:
            _end(p)


def _post_runner(life, stack, comp, band, rid):
    """A REAL live detached post-start runner of `comp` on radio `rid`, bound to that radio's verified main and
    recorded as spawn_post_start records it (its rid included)."""
    binding = life._binding_for(comp.id, band, commands.Instance(rid))
    assert binding is not None, rid
    p = _process()
    result = life.paths.under("state", "post", f"runner-{rid}.json")
    assert life.record_launch(stack, comp, p.pid, band, ident=life._capture_identity(p.pid), role="post",
                              binding=binding, extra={"post_uid": f"u{p.pid}", "result_path": str(result),
                                                      "log_path": str(result), "rid": rid})
    return p


@pytest.mark.needs_session
@pytest.mark.parametrize("act", ["stop", "start", "arm-failure"])
def test_one_radios_stop_start_or_failed_arm_leaves_the_other_radios_post_runner(tmp_path, monkeypatch, act):
    # intended: r1 and r2 each run a verified main and a live detached post-start runner; a stop of r2's instance,
    # a new launch on r2 (its preflight cancel) and a failed arm of r2's new runner each cancel r2's runners only:
    # r1's runner keeps running and keeps its record. red on b8da243c: the runner cancel took every post record of
    # the band (no rid), so r1's runner was SIGTERMed
    svc = _svc(tmp_path)
    life = svc._lifecycle()
    stack = svc.stack("meshtastic")
    comp = stack.component("meshtastic")
    r2 = instances.parse_target(svc, "meshtastic@r2", "start")[1]
    procs = []
    try:
        for rid in ("r1", "r2"):
            procs += [_live_main(life, stack, comp, rid, "433"), _post_runner(life, stack, comp, "433", rid)]
        r1_runner = procs[1]
        if act == "stop":
            life.stop(comp, band="433", rid="r2")
        elif act == "start":                                         # a launch that exits at once: only its preflight
            life.start(stack, dataclasses.replace(comp, run_argv=(sys.executable, "-c", "pass"), resources=()),
                       {}, "433", inst=r2)
        else:
            def boom(fd):
                raise OSError("EPIPE")
            monkeypatch.setattr(life, "_arm", boom)
            life.spawn_post_start(stack, dataclasses.replace(comp, post_steps=(
                {"kind": "tcp_send", "port": 9, "data": "A\n", "optional": True},)), {}, "433", inst=r2)
        assert r1_runner.poll() is None, act
        post = {r.get("rid"): r["pid"] for r in life.owned_records(comp.id, "433", role="post")}
        assert post == {"r1": r1_runner.pid}, (act, post)             # r1's runner kept, r2's own cancelled
    finally:
        for p in procs:
            _end(p)
