"""A stack restart brings back the OPTIONAL components that were running (F-R3).

`lhpc stack restart reticulum` on the reference box left a running MeshChat stopped
(reticulum-rnode-test-2026-09-24): the start leg raises the run order only. The restart now
captures the optional components that are up BEFORE its stop leg and starts them again by name.
"""
import pytest
import radios_fixture

from lhpc.core import instances, radios
from lhpc.core.commands import Instance
from lhpc.core.config import update_stack_config
from lhpc.core.service_base import ActionResult
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService
from seams import seed_framing_driver


def _svc(tmp_path):
    seed_framing_driver(tmp_path)                   # a Reticulum node built at the pins
    return ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))


def _isolate(monkeypatch, svc, optional_up):
    """Driven through the public, locked `svc.restart` with the real preflights. Stubbed, and why:
    the two legs (`stop`/`start`) would spawn and kill real processes, and the running-optional
    probe stands in for a box where the optional is up before the stop and not after the start
    (the real probe is tested separately against a snapshot). Only the choreography and the
    optional re-raise are under test."""
    T = type(svc)
    # first call (before the stop leg) = what was up; second call (after the stack start) = what
    # the stack start brought back on its own — nothing, so every captured optional is re-raised
    seq = [list(optional_up), []]
    monkeypatch.setattr(T, "_running_optional_components",
                        lambda self, t, inst=None: seq.pop(0) if seq else [])
    calls = []
    monkeypatch.setattr(T, "stop", lambda self, t, **k: (calls.append(("stop", t)),
                                                          ActionResult(True, "stopped"))[1])
    monkeypatch.setattr(T, "start", lambda self, t, **k: (calls.append(("start", t, k.get("band"))),
                                                           ActionResult(True, f"started {t}"))[1])
    monkeypatch.setattr("time.sleep", lambda s: None)
    return calls


def test_restart_reraises_optional_components_that_were_running(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    calls = _isolate(monkeypatch, svc, ["meshchat"])
    res = svc.restart("reticulum", apply=True)
    assert res.ok, res.summary
    assert calls == [("stop", "reticulum"), ("start", "reticulum", ""), ("start", "meshchat", "")]   # one band: none carried
    assert "meshchat" in res.summary
    assert any("[optional] meshchat: was running" in d for d in res.details)


def test_restart_without_running_optionals_starts_the_stack_only(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    calls = _isolate(monkeypatch, svc, [])
    res = svc.restart("reticulum", apply=True)
    assert res.ok
    assert [c[:2] for c in calls] == [("stop", "reticulum"), ("start", "reticulum")]
    assert "Optional" not in res.summary


def test_an_optional_component_that_does_not_come_back_fails_the_restart(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    _isolate(monkeypatch, svc, ["meshchat"])
    T = type(svc)
    monkeypatch.setattr(T, "start", lambda self, t, **k: ActionResult(t == "reticulum", f"{t}"))
    res = svc.restart("reticulum", apply=True)
    assert not res.ok
    assert "did not come back: meshchat" in res.summary
    assert any("NOT back" in d for d in res.details)


def test_restart_reraises_only_what_the_stack_start_did_not_bring_back(tmp_path, monkeypatch):
    """Of the optional components up before the stop, one the stack start brought back on its own
    is not started again; only the one still down is re-raised."""
    svc = _svc(tmp_path)
    calls = _isolate(monkeypatch, svc, ["meshchat", "sideband"])
    seq = [["meshchat", "sideband"], ["meshchat"]]       # before the stop / after the stack start
    monkeypatch.setattr(type(svc), "_running_optional_components",
                        lambda self, t, inst=None: seq.pop(0) if seq else [])
    res = svc.restart("reticulum", apply=True)
    assert res.ok, res.summary
    assert calls == [("stop", "reticulum"), ("start", "reticulum", ""),          # one band (868): none carried
                     ("start", "sideband", "")]


def test_the_plan_lists_running_optional_components(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    T = type(svc)
    monkeypatch.setattr(T, "_running_optional_components", lambda self, t, inst=None: ["meshchat"])
    res = svc.restart("reticulum", apply=False)
    assert res.ok
    assert res.data["optional_restarted"] == ["meshchat"]
    assert any("[optional] meshchat: running — restarted with the stack" in d for d in res.details)


def test_stack_start_already_brought_it_back_means_no_second_start(tmp_path, monkeypatch):
    """An optional component the stack start raised itself (a GPS feed in the run order, or one that
    simply came back) is NOT started a second time and NOT reported as restarted."""
    svc = _svc(tmp_path)
    assert svc.save_config_bundle("meshcore", values={"file_node_name": "TestNode"}, band="868").ok
    calls = _isolate(monkeypatch, svc, ["meshcore-webui"])
    T = type(svc)
    monkeypatch.setattr(T, "_running_optional_components",
                        lambda self, t, inst=None: ["meshcore-webui"])       # up before AND up after
    res = svc.restart("meshcore", apply=True)
    assert res.ok
    assert [c[:2] for c in calls] == [("stop", "meshcore"), ("start", "meshcore")]
    assert "Optional" not in res.summary


def test_main_start_failure_does_not_blame_optionals(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    _isolate(monkeypatch, svc, ["meshchat"])
    T = type(svc)
    monkeypatch.setattr(T, "start", lambda self, t, **k: ActionResult(False, "rns refused"))
    res = svc.restart("reticulum", apply=True)
    assert not res.ok
    assert "did not come back" not in res.summary and "rns refused" in res.summary


def test_the_real_helper_filters_planned_interactive_and_non_optional(tmp_path, monkeypatch):
    """The helper itself, against a snapshot of the real reticulum stack: MeshChat (optional
    service, not in the run order) is captured; nomadnet (optional but INTERACTIVE) and rns (the
    main, not optional) are not, even when the snapshot reports them running."""
    from types import SimpleNamespace as NS
    from lhpc.core.model import RunState
    svc = _svc(tmp_path)
    stack = svc.stack("reticulum")
    ids = {c.id for c in stack.components}
    assert {"rns", "meshchat", "nomadnet"} <= ids, ids
    running = NS(run_state=RunState.RUNNING)
    snap = NS(stacks=[NS(stack=stack, components={cid: running for cid in ids})])
    monkeypatch.setattr(type(svc), "build_snapshot", lambda self: snap)
    monkeypatch.setattr(type(svc), "_run_order", lambda self, t, inst=None: [(stack, stack.component("rns"))])
    got = svc._running_optional_components("reticulum")
    assert "meshchat" in got
    assert "nomadnet" not in got and "rns" not in got
    assert all(stack.component(c).optional and not stack.component(c).interactive for c in got)


def _restart(svc, monkeypatch, sid, inst, ends):
    """The applied restart of `sid` on `inst`, its stop leg ending what `ends` ends: the starts it made, [(target, rid)]."""
    T, started = type(svc), []
    monkeypatch.setattr(T, "stop", lambda self, t, **k: (ends(), ActionResult(True, "stopped"))[1])
    monkeypatch.setattr(T, "start", lambda self, t, **k: (started.append((t, k["inst"].rid)), ActionResult(True, f"started {t}"))[1])
    monkeypatch.setattr("time.sleep", lambda s: None)
    res = svc.restart(sid, apply=True, inst=inst)
    assert res.ok, res.summary
    return started


@pytest.mark.parametrize("up_on, back", [(["r2"], True), (["r4"], False), (["r2", "r4"], True)],
                         ids=["on its radio", "on another radio", "on both"])
def test_a_restart_on_one_radio_brings_back_the_web_ui_of_that_radio(tmp_path, monkeypatch, up_on, back):
    """MeshCore's web UI, started by name on 868 radios as real process rows: the restart of r2 plans, and starts again on r2,
    the one that runs there; the one on r4 is none of its business."""
    radios_fixture.write(tmp_path, (radios.Radio("r2", "high", "loraham", "868"),
                                    radios.Radio("r4", "pine", "pinedio-usb-1262", "868", usb_port="1-1")))
    paths, fake = Paths(runtime_root=tmp_path), FakeSystem()
    for inst in (None, Instance("r2"), Instance("r4")):       # not ticked anywhere: a stack start alone never raises it
        update_stack_config(paths, "meshcore", {"file_node_name": "TestNode", "autostart_meshcore-webui": "off"}, inst=inst)
    svc = ControllerService(system=fake.system, paths=paths)
    web = svc.stack("meshcore").component("meshcore-webui")
    fake.cmdlines_data.update({4000 + n: [web.process.exec_path, "-m", "uvicorn", "app.main:app", "--port",
                                          instances._token(svc, web, Instance(rid, band="868"), "868")[1]]
                               for n, rid in enumerate(up_on)})
    r2 = Instance("r2", band="868")
    plan = svc.restart("meshcore", apply=False, inst=r2)
    assert plan.ok and plan.data.get("optional_restarted", []) == ["meshcore-webui"] * back, plan.summary
    started = _restart(svc, monkeypatch, "meshcore", r2, ends=lambda: back and fake.cmdlines_data.pop(4000))   # r4's stays
    assert started == [("meshcore", "r2")] + [("meshcore-webui", "r2")] * back


def test_a_restart_on_one_radio_stops_at_an_app_that_no_radio_claims(tmp_path, monkeypatch):
    """A MeshChat started by hand carries no radio: the node's restart counts it, leaves its end to the operator and starts nothing."""
    radios_fixture.write(tmp_path, (radios.Radio("r2", "high", "loraham", "868"),))
    seed_framing_driver(tmp_path)
    r2, paths = Instance("r2", band="868"), Paths(runtime_root=tmp_path)
    update_stack_config(paths, "reticulum", {"autostart_meshchat": "off"}, inst=r2)
    fake = FakeSystem(cmdlines_data={4000: ["python", "meshchat.py", "--headless"]})
    svc = ControllerService(system=fake.system, paths=paths)
    plan = svc.restart("reticulum", apply=False, inst=r2)
    assert plan.ok and plan.data.get("optional_restarted") == ["meshchat"], plan.summary
    monkeypatch.setattr(type(svc), "start", lambda self, t, **k: pytest.fail(f"started {t}"))
    res = svc.restart("reticulum", apply=True, inst=r2)
    assert not res.ok, res.summary
    assert [d[d.index("kill "):].strip() for d in res.details
            if "[manual_required] meshchat" in d and "kill " in d] == ["kill 4000"], res.details
