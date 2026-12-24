"""Workstream C — verified stop and orchestration propagation: stop truth requires
process cessation AND ready-endpoint disappearance; markers clear only on verified
stop; restart/owner-stop/cascade propagate failures."""

import pytest
import launch_band_fixture
import radios_fixture

from lhpc.core import instances, radio_start
from lhpc.core.lifecycle import Lifecycle
from lhpc.core.services import ControllerService
from lhpc.core.outcomes import CompResult, Outcome
from lhpc.core.model import Component, ComponentKind, EndpointSpec
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem, Listener
from seams import seed_framing_driver


def _life(tmp_path, **kw):
    from lhpc.core.config import Config, OperatorConfig
    return Lifecycle(Paths(runtime_root=tmp_path), (), Config(operator=OperatorConfig()),
                     FakeSystem(**kw).system)


# --- lifecycle: ready-endpoint cessation -------------------------------------

def test_ready_endpoint_gone_when_absent(tmp_path):
    comp = Component(id="c", name="c", kind=ComponentKind.SERVICE, readiness="endpoint",
                     endpoints=(EndpointSpec(kind="tcp", address="127.0.0.1:9999", ready=True),))
    gone, lingering = _life(tmp_path)._ready_endpoints_gone(comp)
    assert gone and not lingering


def test_ready_endpoint_lingering_detected(tmp_path):
    comp = Component(id="c", name="c", kind=ComponentKind.SERVICE, readiness="endpoint",
                     endpoints=(EndpointSpec(kind="tcp", address="127.0.0.1:9999", ready=True),))
    life = _life(tmp_path, listeners=[Listener(family="ipv4", ip="127.0.0.1", port=9999, inode=1)])
    gone, lingering = life._ready_endpoints_gone(comp)
    assert not gone and "127.0.0.1:9999" in lingering


# --- services: stop aggregation, markers, restart, owner-stop ----------------

class _FakeLife:
    """A lifecycle stand-in whose stop() returns a scripted outcome per component."""
    def __init__(self, outcome): self._outcome = outcome
    def owned_running(self): return {}                 # no ownership records (status reads them)
    def owned_inventory(self): return [], [], None     # (the instances' records are read too)
    def owned_records(self, comp_id, band=None, role="", rid=None): return []
    def stop(self, comp, band=None, **_scope):
        return CompResult(component=comp.id, action="stop", outcome=self._outcome,
                          summary="scripted")


def _svc(tmp_path):
    seed_framing_driver(tmp_path)                   # a Reticulum node built at the pins
    return ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))


def _patch_life(monkeypatch, svc, outcome):
    monkeypatch.setattr(type(svc), "_lifecycle", lambda self: _FakeLife(outcome))


def test_stop_unverified_keeps_markers(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    launch_band_fixture.set_launch_band(svc, "daemon", "433")
    svc.mark_shown("daemon", band="433")
    _patch_life(monkeypatch, svc, Outcome.STILL_RUNNING)
    res = svc.stop("daemon", apply=True)
    assert not res.ok
    assert svc._interactive_marker("daemon").exists()         # NOT cleared (K6: no band marker, 13.12.5)


def test_stop_verified_clears_markers(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    launch_band_fixture.set_launch_band(svc, "daemon", "433")
    svc.mark_shown("daemon", band="433")
    _patch_life(monkeypatch, svc, Outcome.STOPPED)
    res = svc.stop("daemon", apply=True)
    assert res.ok
    assert not svc._interactive_marker("daemon").exists()     # cleared after verified stop


def test_endpoint_still_present_is_non_success(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    _patch_life(monkeypatch, svc, Outcome.ENDPOINT_STILL_PRESENT)
    res = svc.stop("kiss", apply=True)
    assert not res.ok and any("endpoint_still_present" in d for d in res.details)


def test_restart_aborts_after_unverified_stop(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    _patch_life(monkeypatch, svc, Outcome.STILL_RUNNING)
    res = svc.restart("daemon", apply=True)
    assert not res.ok and "aborted" in "\n".join(res.details).lower()


def test_failed_owner_stop_blocks_start(tmp_path, monkeypatch):
    # A conflicting owner that won't verify-stop must block the target launch: the owner stop is
    # the start's first destructive step, so the start ends there (a launch would reach the stand-in
    # lifecycle, which serves stops only, and fail this test) and names the owner that stayed up.
    svc = _svc(tmp_path)
    monkeypatch.setattr(type(svc), "run_blockers",
                        lambda self, t, b="", radio="", inst=None: [{"resource": "radio 433",
                                                          "holder_stack": "meshtastic",
                                                          "holder": "meshtastic"}])
    _patch_life(monkeypatch, svc, Outcome.STILL_RUNNING)
    res = svc.start("kiss", apply=True, stop_owners=True)
    assert not res.ok and "could not be verified stopped" in res.summary
    assert any("'meshtastic' did not stop" in d for d in res.details), res.details


class _Launched(Exception):
    """Raised at the first step after the owner stops: the start went past them."""


@pytest.mark.slow
def test_a_band_owner_on_the_daemon_is_stopped_per_band(tmp_path, monkeypatch):
    # Finding 140: kiss on 433 and meshcore on 868 run on the daemon; a reticulum start (868)
    # with stop_owners must stop meshcore and the daemon on 868 ONLY — a whole-daemon stop took kiss and
    # the 433 daemon down with it. Stubbed collaborators: the blocker scan (once the app owner is
    # stopped it sees the daemon's 868 band only) and the stops themselves (recorded).
    from lhpc.core.services import ActionResult, ControllerService
    svc = _svc(tmp_path)
    stops = []
    meshcore = {"resource": "loraham.radio.r2", "holder_stack": "meshcore",
                "holder": "meshcore-node", "band": "868"}
    daemon = {"resource": "loraham.radio.r2", "holder_stack": "daemon",
              "holder": "loraham-daemon", "band": "868"}
    monkeypatch.setattr(ControllerService, "run_blockers", lambda self, t, b="", radio="", inst=None: (
        [daemon] if ("meshcore", "") in stops else [meshcore, daemon]))
    monkeypatch.setattr(ControllerService, "stop", lambda self, t, apply=False, band="", **k: (
        stops.append((t, band)), ActionResult(True, "stopped"))[1])

    def launched(self, b, rid=""):
        raise _Launched()
    monkeypatch.setattr(ControllerService, "clear_daemon_feed", launched)
    with pytest.raises(_Launched):
        svc.start("reticulum", apply=True, stop_owners=True)
    assert stops == [("meshcore", ""), ("daemon", "868")]


def _owners_on_868(monkeypatch, stops, meshcore_ok=True):
    """kiss on 433 and meshcore on 868, both on the daemon; records the owner stops."""
    from lhpc.core.services import ActionResult, ControllerService
    meshcore = {"resource": "loraham.radio.r2", "holder_stack": "meshcore",
                "holder": "meshcore-node", "band": "868"}
    daemon = {"resource": "loraham.radio.r2", "holder_stack": "daemon",
              "holder": "loraham-daemon", "band": "868"}
    monkeypatch.setattr(ControllerService, "run_blockers", lambda self, t, b="", radio="", inst=None: (
        [daemon] if ("meshcore", "") in stops else [meshcore, daemon]))
    monkeypatch.setattr(ControllerService, "stop", lambda self, t, apply=False, band="", **k: (
        stops.append((t, band)),
        ActionResult(meshcore_ok or t != "meshcore", "stopped" if meshcore_ok else "unverified",
                     details=["  [unverified] meshcore-node: still running"]))[1])


def test_an_owner_that_does_not_stop_leaves_the_daemon_alone(tmp_path, monkeypatch):
    # A half-stopped owner set must not also lose its daemon: refuse before the daemon stop, and
    # the stop's own lines say why.
    stops = []
    _owners_on_868(monkeypatch, stops, meshcore_ok=False)
    res = _svc(tmp_path).start("kiss", apply=True, stop_owners=True)
    assert stops == [("meshcore", "")] and not res.ok
    assert "  [unverified] meshcore-node: still running" in res.details


def test_a_dual_band_daemon_is_not_stopped_under_the_other_bands_clients(tmp_path, monkeypatch):
    monkeypatch.setattr("lhpc.core.instances.running_keys", lambda svc, sid: {"kiss": ["kiss@r1"]}.get(sid, []))   # the running instance (no record here)
    # One daemon process serving 433 and 868: its per-band stop would take 433 and kiss with it.
    # Stubbed: the topology resolver (that process) and the dependents running on 433.
    from lhpc.core.services import ControllerService
    stops = []
    _owners_on_868(monkeypatch, stops)
    real = ControllerService._operation_bands
    monkeypatch.setattr(ControllerService, "_operation_bands", lambda self, t, b="", radio="", op="": (
        {"433", "868"} if (t, b, op) == ("daemon", "868", "stop") else real(self, t, b, radio, op)))
    monkeypatch.setattr(ControllerService, "stop_dependents", lambda self, t, bands=None: (
        ["kiss"] if bands == {"433"} else []))
    res = _svc(tmp_path).start("reticulum", apply=True, stop_owners=True)
    assert stops == [("meshcore", "")] and not res.ok
    tail = res.summary.split("kiss", 1)[1]        # after the client it would have stopped
    assert "meshcore" in tail and "stopped" in tail and "daemon" in tail and "not" in tail
    assert res.next_commands == ["lhpc stack stop kiss@r1", "lhpc stack start reticulum@r2 --yes"]   # its own instance


def test_the_band_owner_refusal_names_the_radios_daemon_stop(tmp_path, monkeypatch):
    # Without stop_owners the preflight refuses; its remedy for a daemon holder stops that band
    # only, never the bare `lhpc stack stop daemon@r1` (finding 140).
    from lhpc.core.services import ControllerService
    svc = _svc(tmp_path)
    monkeypatch.setattr(ControllerService, "run_blockers", lambda self, t, b="", radio="", inst=None: [
        {"resource": "loraham.radio.r2", "holder_stack": "daemon", "holder": "loraham-daemon",
         "band": "868"},
        {"resource": "loraham.radio.r2", "holder_stack": "meshcore", "holder": "meshcore-node",
         "band": "868"}])
    res = svc.start("kiss", apply=True)
    assert not res.ok and res.next_commands == ["lhpc stack stop meshcore@r2",
                                                "lhpc stack stop daemon@r2"]
    s = res.summary
    assert "meshcore@r2" in s and "daemon@r2" in s and s.index("meshcore") < s.index("daemon")   # by instance (G1-C60)


# --- §8.3 web job-log selector hardening -------------------------------------

@pytest.mark.parametrize("bad", ["../../etc/passwd", "/etc/passwd", "a/b.log",
                                  "secrets.toml", "x.txt", "..", "evil\x00.log"])
def test_log_tail_rejects_unsafe_job_names(tmp_path, bad):
    svc = _svc(tmp_path)
    path, lines = svc.log_tail("daemon", 50, job=bad)
    assert path == "" and lines == []


def test_log_tail_rejects_symlink_leaf(tmp_path):
    import os
    svc = _svc(tmp_path)
    logs = tmp_path / "logs"
    logs.mkdir(parents=True)
    outside = tmp_path / "secret.log"
    outside.write_text("top secret\n")
    os.symlink(outside, logs / "evil.log")
    path, lines = svc.log_tail("daemon", 50, job="evil.log")
    assert path == "" and lines == []          # symlink leaf refused


def test_log_tail_reads_approved_log(tmp_path):
    svc = _svc(tmp_path)
    logs = tmp_path / "logs"
    logs.mkdir(parents=True)
    (logs / "build-x.log").write_text("line1\nline2\n")
    path, lines = svc.log_tail("daemon", 50, job="build-x.log")
    assert path.endswith("build-x.log") and "line2" in lines


# --- stop/restart carry typed results in ActionResult.results -----------

def test_stop_attaches_typed_results(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    _patch_life(monkeypatch, svc, Outcome.ENDPOINT_STILL_PRESENT)
    res = svc.stop("kiss", apply=True)
    assert res.results and all(hasattr(r, "outcome") for r in res.results)
    assert any(r.outcome == Outcome.ENDPOINT_STILL_PRESENT for r in res.results)


def test_restart_aborted_preserves_stop_results(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    _patch_life(monkeypatch, svc, Outcome.STILL_RUNNING)
    res = svc.restart("daemon", apply=True)
    assert not res.ok and res.results
    assert any(r.outcome == Outcome.STILL_RUNNING for r in res.results)


# --- daemon per-band stop orphans ONLY that band's dependents ----------------

def test_daemon_band_stop_orphans_only_that_bands_dependents(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from lhpc.core.model import RunState
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    launch_band_fixture.set_launch_band(svc, "kiss", "433")             # kiss (band-switchable) running on 433
    smap = {s.id: instances.stack_as(svc, s, instances.live) for s in svc.stacks()}        # as build_snapshot has them

    def fake_snapshot(_self):
        stacks = []
        for sid in ("daemon", "kiss", "meshcore"):   # all running; meshcore is 868
            s = smap[sid]
            comps = {c.id: SimpleNamespace(run_state=RunState.RUNNING) for c in s.components}
            stacks.append(SimpleNamespace(stack=s, components=comps))
        return SimpleNamespace(stacks=stacks)
    monkeypatch.setattr(type(svc), "build_snapshot", fake_snapshot)

    # Stopping the daemon's 433 instance orphans kiss (433) but NOT meshcore (868).
    assert svc.stop_dependents("daemon", bands={"433"}) == ["kiss"]
    assert svc.stop_dependents("daemon", bands={"868"}) == ["meshcore"]
    # Stopping the whole daemon (no band) orphans both.
    assert set(svc.stop_dependents("daemon")) == {"kiss", "meshcore"}


def _chats(tmp_path, pids):
    """A controller on box H's radios and chat processes as an operator starts them: {pid: rid}, "" = on no radio LHPC knows."""
    radios_fixture.write(tmp_path, radios_fixture.BOX_H)
    rows = {pid: ["loraham_chat", *(["--data-socket", f"{tmp_path}/state/loraham/lora-{rid}.sock"] if rid else [])] for pid, rid in pids.items()}
    return ControllerService(system=FakeSystem(cmdlines_data=rows).system, paths=Paths(runtime_root=tmp_path))


@pytest.mark.parametrize("rid, pids, named", [
    ("r1", {4001: "r1", 4003: "r3"}, [4001]), ("r3", {4001: "r1", 4003: "r3"}, [4003]),   # both radios are on 433
    ("", {4001: "r1", 4003: "r3"}, [4001, 4003]),
    ("r1", {4003: "r3", 4009: ""}, [4009]),                                              # it may use r1's daemon
    ("r1", {4001: "r1", 4002: "r1"}, [4001, 4002]), ("r1", {4008: "", 4009: ""}, [4008, 4009]),
], ids=["r1", "r3", "the whole daemon", "on an unknown radio", "two on r1", "two on an unknown radio"])
def test_a_daemon_stop_blocked_by_an_interactive_client_names_the_process_to_end(tmp_path, rid, pids, named):
    # LHPC never signals a process it does not own: "a dependent is still running" alone leaves nothing to act on
    res = _chats(tmp_path, pids).stop("daemon", apply=True, band="433" if rid else "",
                                      inst=radio_start.daemon_inst(rid) if rid else None)
    assert not res.ok and "  [blocked] loraham-daemon: a dependent is still running — daemon left up" in res.details
    assert [d.strip() for d in res.details if "kill " in d] == [f"kill {pid} to stop loraham-chat" for pid in named]


def test_a_running_client_with_no_known_pid_is_named_without_a_kill_command(tmp_path, monkeypatch):
    svc = _chats(tmp_path, {4009: ""})
    snap = svc.build_snapshot()
    next(ss for ss in snap.stacks if ss.stack.id == "chat").components["loraham-chat"].pids = []
    monkeypatch.setattr(svc, "build_snapshot", lambda fresh=False: snap)
    assert svc._still_running_hints(["chat"]) == ["loraham-chat is still running — stop it yourself"]
    # a radio's client is named by the line above its hints; a stack that is down, or runs on named radios only, has nothing to name
    assert svc._still_running_hints(["chat@r1", "kiss"]) == []
    assert _chats(tmp_path, {4003: "r3"})._still_running_hints(["chat"]) == []


# ---- K7: an internal stop names the instance it means ---------------------------------------------------------

def _spy_stop(monkeypatch, outer=""):
    """Record (target, rid) of every stop; the `outer` target runs the real stop, every other one is refused."""
    from lhpc.core.service_base import ActionResult
    real, calls = ControllerService.stop, []

    def stop(self, target, *a, **kw):
        calls.append((target, getattr(kw.get("inst"), "rid", "")))
        return real(self, target, *a, **kw) if target == outer else ActionResult(False, "spied")
    monkeypatch.setattr(ControllerService, "stop", stop)
    return calls


def test_k7_stop_owners_stops_the_holder_instance_on_the_starts_radio(tmp_path, monkeypatch):
    # before: the bare holder stack, a band caller, which may reach the holder's instance on another radio
    radios_fixture.write(tmp_path, radios_fixture.RADIOS)
    svc = _svc(tmp_path)
    monkeypatch.setattr(type(svc), "run_blockers", lambda self, t, b="", radio="", inst=None: [
        {"resource": "loraham.radio.r2", "holder_stack": "meshtastic", "holder": "meshtastic", "band": "868"}])
    calls = _spy_stop(monkeypatch)
    res = svc.start("kiss", apply=True, stop_owners=True, inst=_inst("r2", "868"))
    assert not res.ok and calls == [("meshtastic", "r2")], (res.summary, calls)


def test_k7_a_stopped_instance_releases_its_dependency_on_the_same_radio(tmp_path, monkeypatch):
    # graywolf@r2 stopped -> kiss@r2 (its TNC) is released; before: a bare kiss stop (the band caller's instance)
    radios_fixture.write(tmp_path, radios_fixture.RADIOS)
    svc = _svc(tmp_path)
    _patch_life(monkeypatch, svc, Outcome.STOPPED)
    monkeypatch.setattr(type(svc), "_dep_stacks_to_release", lambda self, stk, sid: ["kiss"])
    calls = _spy_stop(monkeypatch, outer="graywolf")
    svc.stop("graywolf", apply=True, inst=_inst("r2", "868"))
    assert ("kiss", "r2") in calls and ("kiss", "") not in calls, calls


def _inst(rid, band):
    from lhpc.core.commands import Instance
    return Instance(rid, band=band)
