"""§7 — required vs optional post-start, and §5 typed start aggregation."""


import pathlib
import pytest
import launch_band_fixture
import radios_fixture
import time
from lhpc.core.lifecycle import Lifecycle
from lhpc.core.services import ControllerService
from lhpc.core.config import Config, OperatorConfig
from lhpc.core.model import Component, ComponentKind, Stack
from lhpc.core.paths import Paths
from lhpc.core.probes import RealSystem
from lhpc.core.probes.backends import FakeSystem
from seams import outcomes


def _real_life(tmp_path):
    return Lifecycle(Paths(runtime_root=tmp_path), (), Config(operator=OperatorConfig()),
                     RealSystem())


STK = Stack(id="s", name="s", main="c")


def _bound_life(tmp_path, monkeypatch):
    """A real Lifecycle bound to a LIVE main (this test process), so the required post-start path
    — which now refuses to run without a verified main launch — can execute its steps."""
    import os
    life = _real_life(tmp_path)
    st = life._proc_identity(os.getpid()) or {}
    monkeypatch.setattr(life, "_binding_for", lambda cid, band, inst=None: {
        "main_launch_id": "test-main", "main_pid": os.getpid(),
        "main_starttime": int(st.get("starttime", 1)),
        "main_pgid": int(st.get("pgid", os.getpgrp())),
        "main_sid": int(st.get("sid", os.getsid(0)))})
    return life


def test_required_post_start_failure_is_typed(tmp_path, monkeypatch):
    comp = Component(id="c", name="c", kind=ComponentKind.SERVICE, readiness="process",
                     run_argv=("true",),
                     post_steps=({"kind": "exec", "argv": ["false"], "required": True},))
    life = _bound_life(tmp_path, monkeypatch)
    assert life.has_required_post_start(comp)
    jr = life.run_required_post_start(STK, comp)
    assert not jr.ok and jr.returncode != 0


def test_required_post_start_success_is_typed(tmp_path, monkeypatch):
    comp = Component(id="c", name="c", kind=ComponentKind.SERVICE, readiness="process",
                     run_argv=("true",),
                     post_steps=({"kind": "exec", "argv": ["true"], "required": True},))
    life = _bound_life(tmp_path, monkeypatch)
    jr = life.run_required_post_start(STK, comp)
    assert jr.ok and jr.returncode == 0


def test_optional_post_start_not_required(tmp_path):
    comp = Component(id="c", name="c", kind=ComponentKind.SERVICE, readiness="process",
                     run_argv=("true",),
                     post_steps=({"kind": "exec", "argv": ["true"]},))   # no required flag
    life = _real_life(tmp_path)
    assert life.has_required_post_start(comp) is False


def test_start_action_carries_typed_results(tmp_path):
    # A dependent of an uninstalled daemon -> BLOCKED, and ActionResult exposes the
    # typed CompResult objects; ok is derived from them.
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    res = svc.start("kiss", apply=True)
    assert not res.ok
    assert res.results and all(hasattr(r, "outcome") for r in res.results)
    assert any(r.outcome.value in ("blocked", "failed") for r in res.results)


def _fake_life_factory(real_spawn, svc):
    """The service's real Lifecycle, spawning through the `real_spawn` fixture: a detached
    `sleep` stands in for the component's binary, so the launch is a real, ownable process."""
    return Lifecycle(svc._paths, svc.stacks(), svc.config(), svc._system,
                     spawn=real_spawn)


def _kiss_svc(tmp_path):
    """An installed+built kiss stack over a daemon already serving 433. The TNC is endpoint-
    ready, so its 127.0.0.1:8001 listener is present for the post-launch readiness probe."""
    from lhpc.core.probes.backends import FakeSystem, Listener
    (tmp_path / "src" / "loraham-kiss-tnc").mkdir(parents=True)
    (tmp_path / "src" / "loraham-kiss-tnc" / "loraham-kiss-tnc").write_text("#bin")  # built
    radios_fixture.write(tmp_path)                         # stage L5: the TNC is r1's (433) client
    sys = FakeSystem(listeners=[Listener(family="ipv4", ip="127.0.0.1", port=8001, inode=1)],
                     unix_replies=radios_fixture.by_radio({"/tmp/loraconf-r1.sock":
                                                           b"STATUS RADIO=READY TXMODE=MANAGED\n"})).system
    return ControllerService(system=sys, paths=Paths(runtime_root=tmp_path))


@pytest.mark.needs_session
@pytest.mark.slow                   # timed wait (M0: most of its time is a real wait)
def test_start_required_post_start_failure_is_unverified(tmp_path, monkeypatch, set_call, real_spawn):
    # Drives ControllerService.start() and exercises the CALLER's handling of the typed
    # required-post-start result (the bug was the caller using a nonexistent Outcome.ok).
    svc = _kiss_svc(tmp_path)
    set_call(svc)
    monkeypatch.setattr(ControllerService, "_lifecycle",
                        lambda svc: _fake_life_factory(real_spawn, svc))
    monkeypatch.setattr(ControllerService, "_run_post_start",
                        lambda self, *a, **k: (False, "required post-start failed (rc 7)"))
    res = svc.start("kiss", apply=True)             # must NOT raise AttributeError
    assert not res.ok
    assert any("required post-start failed" in d for d in res.details)
    assert any(r.component == "loraham-kiss-tnc" and r.outcome.value == "unverified"
               for r in res.results)


@pytest.mark.needs_session
def test_start_required_post_start_success_verifies(tmp_path, monkeypatch, set_call, real_spawn):
    svc = _kiss_svc(tmp_path)
    monkeypatch.setattr(ControllerService, "_lifecycle",
                        lambda svc: _fake_life_factory(real_spawn, svc))
    monkeypatch.setattr(ControllerService, "_run_post_start",
                        lambda self, *a, **k: (True, "required post-start completed"))
    set_call(svc)
    res = svc.start("kiss", apply=True)
    assert any(r.component == "loraham-kiss-tnc" and r.outcome.value == "verified"
               for r in res.results)
    assert any("required post-start completed" in d for d in res.details)


def _req_comp():
    return Component(id="c", name="c", kind=ComponentKind.SERVICE, readiness="process",
                     run_argv=("true",),
                     post_steps=({"kind": "exec", "argv": ["true"], "required": True},))


def test_required_post_start_launcher_write_failure_is_typed(tmp_path, monkeypatch):
    from lhpc.core import runtime_fs
    from lhpc.core.jobs import JobState
    life = _bound_life(tmp_path, monkeypatch)
    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(runtime_fs, "write_launcher", boom)
    jr = life.run_required_post_start(STK, _req_comp())          # must NOT raise
    assert jr.state == JobState.FAILED and not jr.ok
    assert any("launcher write failed" in t for t in jr.tail)


def test_required_post_start_runner_spawn_failure_is_typed(tmp_path, monkeypatch):
    from lhpc.core import lifecycle as L
    from lhpc.core.jobs import JobState
    life = _bound_life(tmp_path, monkeypatch)
    def boom(*a, **k):
        raise OSError("no exec")
    monkeypatch.setattr(L, "run_job", boom)
    jr = life.run_required_post_start(STK, _req_comp())          # must NOT raise
    assert jr.state == JobState.FAILED and "runner failed to start" in " ".join(jr.tail)


def _opt_comp():
    return Component(id="c", name="c", kind=ComponentKind.SERVICE, readiness="process",
                     run_argv=("true",), post_steps=({"kind": "exec", "argv": ["true"]},))


_FAKE_BINDING = {"main_launch_id": "m", "main_pid": 1, "main_starttime": 1,
                 "main_pgid": 1, "main_sid": 1}


def test_optional_post_start_spawn_failure_is_typed_and_visible(tmp_path, monkeypatch):
    # REAL Lifecycle with a verified main binding stubbed: a runner spawn that raises OSError ->
    # typed PostStartSchedule (ok=False, NOT unverified), surfaced NON-gating by _run_post_start.
    from lhpc.core.lifecycle import PostStartSchedule
    from lhpc.core.services import ControllerService
    from lhpc.core.probes.backends import FakeSystem
    life = _real_life(tmp_path)
    monkeypatch.setattr(life, "_binding_for", lambda cid, band, inst=None: dict(_FAKE_BINDING))
    def boom(*a, **k):
        raise OSError("cannot spawn")
    monkeypatch.setattr(life, "_spawn_post_runner", boom)
    sched = life.spawn_post_start(STK, _opt_comp(), {}, "")
    assert isinstance(sched, PostStartSchedule) and sched.ok is False and not sched.unverified
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    ok, summary = svc._run_post_start(life, STK, _opt_comp(), {}, "")
    assert ok is None and "could NOT be scheduled" in summary    # non-gating, visible


def test_detached_runner_requires_verified_main_binding(tmp_path):
    # No verified main record -> spawn NOTHING, typed integrity failure that GATES the main start.
    from lhpc.core.services import ControllerService
    from lhpc.core.probes.backends import FakeSystem
    life = _real_life(tmp_path)
    comp, stack = _pr(_free_port())
    sched = life.spawn_post_start(stack, comp, {}, "")
    assert sched.ok is False and sched.unverified is True
    assert life.owned_records("pr", role="post") == []           # nothing spawned/owned
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    gated, summary = svc._run_post_start(life, stack, comp, {}, "")
    assert gated is False and "integrity failure" in summary      # gates VERIFIED


def test_optional_post_start_containment_failure_is_typed(tmp_path):
    # REAL Lifecycle: a logs/ parent swapped to a symlink -> PathContainmentError from
    # the anchored log setup becomes a typed (ok=False) schedule result, not an exception.
    import os
    from lhpc.core.lifecycle import Lifecycle
    from lhpc.core.config import Config, OperatorConfig
    from lhpc.core.probes.backends import FakeSystem
    rt = tmp_path / "rt"; rt.mkdir()
    outside = tmp_path / "outside"; outside.mkdir()
    os.symlink(outside, rt / "logs")                  # logs/ -> outside the runtime root
    life = Lifecycle(Paths(runtime_root=rt), (), Config(operator=OperatorConfig()),
                     FakeSystem().system, spawn=lambda *a, **k: 1)
    sched = life.spawn_post_start(STK, _opt_comp(), {}, "")
    assert sched.ok is False and sched.detail        # typed, not raised
    assert not any(outside.iterdir())                # nothing created outside the root


@pytest.mark.needs_session
def test_optional_post_start_success_is_scheduled(tmp_path):
    # A real, ownable runner (long retry window) bound to a verified main schedules ok.
    life = _real_life(tmp_path)
    comp, stack = _pr(_free_port())
    p = _record_main(life, comp, stack)
    try:
        sched = life.spawn_post_start(stack, comp, {}, "")
        assert sched.ok is True
        life._cancel_post_runners(comp, None)
    finally:
        p.terminate(); p.wait()


@pytest.mark.needs_session
def test_the_saved_config_reaches_the_launch_and_post_start(tmp_path, monkeypatch, set_call, real_spawn):
    # Start runs exactly the SAVED configuration (there are no per-launch values): the
    # value saved in Settings is what the launch and the post-start push carry.
    svc = _kiss_svc(tmp_path)
    assert svc.save_config("kiss", {"tx_freq": "434.500"}).ok
    monkeypatch.setattr(ControllerService, "_lifecycle",
                        lambda svc: _fake_life_factory(real_spawn, svc))
    seen = {}
    def cap(self, life, stack, comp, comp_cfg, band, announce=None, strict=False, require_all=False, inst=None):
        seen["cfg"] = dict(comp_cfg)
        return (None, "")
    monkeypatch.setattr(ControllerService, "_run_post_start", cap)
    set_call(svc)
    assert svc.start("kiss", apply=True).ok
    assert seen["cfg"]["tx_freq"] == "434.500"


def _rendered_steps(script):
    """The normalized step data the generated launcher will execute.

    `STEPS` is a literal in the artifact, so this reads the DATA rather than its Python `repr`
    inside the script text: the cadence a step will actually run is the contract, while
    `range(reps)` or a `time.sleep` in the runner's own loop is one correct implementation of it.
    """
    import ast
    tree = ast.parse(script)
    for node in tree.body:
        if (isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id == "STEPS"):
            return ast.literal_eval(node.value)
    raise AssertionError("no STEPS literal in the rendered launcher")


def test_tcp_send_retry_render():
    # A slow guest may open its port before it can process a command; tcp_send repeat/interval
    # re-sends until it lands (fixes MeshCom --setcall not applying before QEMU firmware boots).
    from lhpc.core import commands
    steps = [{"kind": "tcp_send", "port": 12323, "data": "--setcall X\n", "repeat": 5, "interval": 10}]
    class _C:
        run_params = []
    class _Op:
        callsign = "N0CALL"
    script = commands.render_post_launcher(steps, _C(), {}, _Op(), "/rt", "/src", "433")
    [step] = _rendered_steps(script)
    assert step["repeat"] == 5
    # The per-attempt sleep list is precomputed at render time (one runner code path for fixed
    # and stepped cadence); a fixed interval becomes N-1 identical waits.
    assert step["intervals"] == [10.0, 10.0, 10.0, 10.0]


def _free_port():
    import socket
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close()
    return p


def _run_launcher(steps, timeout=25, result_path="", runtime="/rt", binding=None):
    # A sidecar path is now validated against the RUNTIME ROOT at render time and walked
    # descriptor-anchored by the runner, so a caller that wants one must name the root the
    # result lives under (see _sidecar_root).
    import subprocess, sys, tempfile, os
    from lhpc.core import commands
    class _C:
        run_params = []
    class _Op:
        callsign = "N0CALL"
    script = commands.render_post_launcher(steps, _C(), {}, _Op(), runtime, "/src", "",
                                           result_path=result_path, binding=binding)
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as f:
        f.write(script); path = f.name
    try:
        return subprocess.run([sys.executable, path], timeout=timeout).returncode
    finally:
        os.unlink(path)


def _serve_once(port, delay=0.0, accepts=1):
    """A one-shot listener. Returns once it is REALLY listening (or, with `delay`, once the
    thread has started), so callers never have to sleep and hope."""
    import threading, socket, time
    listening = threading.Event()

    def run():
        if delay:
            time.sleep(delay)  # wallclock: a listener that comes up late is the scenario
        s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", port)); s.listen(1)
        listening.set()                       # the port is accepting from HERE
        for _ in range(accepts):
            c, _a = s.accept(); c.recv(64); c.close()
        s.close()

    t = threading.Thread(target=run, daemon=True); t.start()
    if not delay:                             # a delayed listener is the point of that test
        assert listening.wait(10.0), "listener never came up"
    return t


def test_required_tcp_send_no_listener_exits_nonzero():
    assert _run_launcher([{"kind": "tcp_send", "port": _free_port(), "data": "x\n", "required": True}]) != 0


def test_required_retry_all_fail_exits_nonzero():
    assert _run_launcher([{"kind": "tcp_send", "port": _free_port(), "data": "x\n",
                           "required": True, "repeat": 3, "interval": 0}]) != 0


def test_optional_retry_all_fail_exits_zero():
    assert _run_launcher([{"kind": "tcp_send", "port": _free_port(), "data": "x\n",
                           "optional": True, "repeat": 3, "interval": 0}]) == 0   # optional never gates


@pytest.mark.slow                   # timed wait (M0: most of its time is a real wait)
def test_retry_later_listener_accepts_exits_zero():
    port = _free_port()
    _serve_once(port, delay=1.5)
    assert _run_launcher([{"kind": "tcp_send", "port": port, "data": "x\n",
                           "required": True, "repeat": 8, "interval": 1}]) == 0


@pytest.mark.slow                   # timed wait (M0: most of its time is a real wait)
def test_first_success_then_failed_repeats_exits_zero():
    port = _free_port()
    _serve_once(port, delay=0.0, accepts=1)                          # serves ONE then stops
    assert _run_launcher([{"kind": "tcp_send", "port": port, "data": "x\n",
                           "required": True, "repeat": 3, "interval": 1}]) == 0


def test_oneshot_tcp_send_unchanged():
    # one-shot (no repeat): optional with no listener exits 0; required with no listener exits != 0.
    assert _run_launcher([{"kind": "tcp_send", "port": _free_port(), "data": "x\n",
                           "optional": True}]) == 0
    assert _run_launcher([{"kind": "tcp_send", "port": _free_port(), "data": "x\n",
                           "required": True}]) != 0


def test_malformed_retry_fails_at_render():
    import pytest
    from lhpc.core import commands
    class _C:
        run_params = []
    class _Op:
        callsign = "N0CALL"
    for bad in ({"repeat": 0}, {"repeat": -1}, {"interval": -1}, {"interval": float("inf")}):
        step = {"kind": "tcp_send", "port": 1234, "data": "x\n", **bad}
        with pytest.raises(commands.CommandError):
            commands.render_post_launcher([step], _C(), {}, _Op(), "/rt", "/src", "")


def _render_steps(steps, result_path="", runtime="/rt"):
    from lhpc.core import commands
    class _C:
        run_params = []
    class _Op:
        callsign = "N0CALL"
    return commands.render_post_launcher(steps, _C(), {}, _Op(), runtime, "/src", "",
                                         result_path=result_path)


def _sidecar_root(tmp_path):
    """A real runtime root with the state/post parent the sidecar is published into."""
    root = tmp_path / "rt"
    (root / "state" / "post").mkdir(parents=True, exist_ok=True)
    return root, root / "state" / "post" / "r.json"


def test_schedule_renders_precomputed_intervals():
    # schedule [[2,1],[2,5]] = 4 attempts; sleeps AFTER attempts 1..3 -> [1, 1, 5].
    script = _render_steps([{"kind": "tcp_send", "port": 1, "data": "x\n",
                             "schedule": [[2, 1], [2, 5]]}])
    [step] = _rendered_steps(script)
    assert step["repeat"] == 4
    assert step["intervals"] == [1.0, 1.0, 5.0]


def test_schedule_rejects_malformed_and_ambiguous():
    from lhpc.core import commands
    bads = (
        {"schedule": [[2, 1]], "repeat": 2},          # ambiguous: two window definitions
        {"schedule": [[2, 1]], "interval": 1},
        {"schedule": []},                              # empty
        {"schedule": [[0, 1]]},                        # zero count
        {"schedule": [[1, -1]]},                       # negative interval
        {"schedule": [[True, 1]]},                     # boolean count
        {"schedule": [[1]]},                           # not a pair
        {"schedule": "x"},                             # not a list
        {"schedule": [[1, float("inf")]]},             # non-finite interval
    )
    for bad in bads:
        with pytest.raises(commands.CommandError):
            _render_steps([{"kind": "tcp_send", "port": 1, "data": "x\n", **bad}])


@pytest.mark.slow
@pytest.mark.wallclock("the schedule's real spacing between sends is what is measured")
def test_schedule_spacing_measured():
    """The scheduled delays are really HONOURED: four sends arrive, and send k arrives no earlier
    than the sum of the intervals before it, measured from before the launcher started.

    The schedule is a CLOCK (attempt k starts at t0 + sum(intervals[:k])), so one late send
    shortens the gap to the next: a per-gap bound tests the machine's load, not LHPC. The
    cumulative bound holds under any load, since t0 is taken inside the launcher, after `before`.
    Lower bounds only, for the same reason; the exact cadence is asserted structurally in
    `test_schedule_renders_precomputed_intervals`.
    """
    import socket, threading, time as _t
    port = _free_port()
    stamps = []
    listening = threading.Event()

    def run():
        s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", port)); s.listen(4)
        listening.set()
        for _ in range(4):
            c, _a = s.accept(); stamps.append(_t.monotonic()); c.recv(64); c.close()
        s.close()

    t = threading.Thread(target=run, daemon=True); t.start()
    assert listening.wait(10.0), "listener never came up"
    before = _t.monotonic()
    assert _run_launcher([{"kind": "tcp_send", "port": port, "data": "x\n", "optional": True,
                           "schedule": [[2, 0.2], [2, 0.8]]}]) == 0
    t.join(10)
    assert len(stamps) == 4
    # accept() returns after the connect, so a stamp is never earlier than its send started.
    for k, due in ((1, 0.2), (2, 0.4), (3, 1.2)):
        got = stamps[k] - before
        assert got >= due, f"send {k} arrived {got:.3f}s after the start, before its {due}s"


@pytest.mark.slow                                      # ~3.5 s of real timed retries
@pytest.mark.wallclock("the rendered launcher runs in its own process on the real clock; a probe that answers in "
                       "0.7 s overruns its 0.6 s schedule (last slot 0.4 s + its 0.2 s)")
def test_no_attempt_starts_after_the_schedule_window():
    """The schedule is a clock, not a count: an attempt that overruns (a probe waiting on a slow
    node) eats into the window, and no attempt starts once the window has passed. A required
    step's run is bounded by the start's outer timeout, so the window must not stretch."""
    import socket, threading, time as _t
    port = _free_port()
    probes = []
    listening = threading.Event()

    def run():
        s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", port)); s.listen(4); s.settimeout(3.0)
        listening.set()
        try:
            while True:
                c, _a = s.accept()
                probes.append(c.recv(64))
                _t.sleep(0.7)                          # slow, and never a complete value
                c.sendall(b"...Call: <XX0"); c.close()
        except OSError:
            pass
        s.close()

    t = threading.Thread(target=run, daemon=True); t.start()
    assert listening.wait(10.0), "listener never came up"
    _run_launcher([{"kind": "tcp_send", "port": port, "data": "--setcall X\n", "optional": True,
                    "probe": "--info\n", "probe_value": "Call: <([^>]*)>",
                    "probe_expect": "XX0XXB", "schedule": [[3, 0.2]]}])
    t.join(10)
    assert probes == [b"--info\n"]                    # the schedule's end (0.6 s) passed inside attempt 1


def test_result_file_on_exhaustion(tmp_path):
    import json
    root, rp = _sidecar_root(tmp_path)
    assert _run_launcher([{"kind": "tcp_send", "port": _free_port(), "data": "x\n",
                           "optional": True, "repeat": 2, "interval": 0}],
                         result_path=str(rp), runtime=str(root)) == 0
    data = json.loads(rp.read_text())
    st = data["steps"][0]
    assert st["outcome"] == "exhausted" and st["attempts"] == 2
    assert st["kind"] == "tcp_send" and isinstance(st["elapsed_s"], (int, float))
    assert data["done"] is True                       # optional exhaustion completes the runner


def test_result_file_on_required_exhaustion_flushed_before_exit(tmp_path):
    import json
    root, rp = _sidecar_root(tmp_path)
    assert _run_launcher([{"kind": "tcp_send", "port": _free_port(), "data": "x\n",
                           "required": True, "repeat": 2, "interval": 0}],
                         result_path=str(rp), runtime=str(root)) != 0
    data = json.loads(rp.read_text())                 # written despite the nonzero exit
    assert data["steps"][0]["outcome"] == "exhausted" and data["done"] is False


def test_result_file_label_and_sent_unacked(tmp_path):
    # A send that completes but never sees the ack pattern is 'sent-unacked' (visible
    # degradation, not silence); the step's label is carried into the result.
    import json
    port = _free_port()
    _serve_once(port)                                  # accepts, replies nothing
    root, rp = _sidecar_root(tmp_path)
    assert _run_launcher([{"kind": "tcp_send", "port": port, "data": "x\n", "optional": True,
                           "label": "callsign", "stop_on": "NEVER", "repeat": 1}],
                         result_path=str(rp), runtime=str(root)) == 0
    st = json.loads(rp.read_text())["steps"][0]
    assert st["label"] == "callsign" and st["outcome"] == "sent-unacked"


def test_no_result_path_renders_inert_sidecar():
    # Without a result_path the runner's sidecar machinery is inert (RESULT = '').
    script = _render_steps([{"kind": "tcp_send", "port": 1, "data": "x\n"}])
    assert "RESULT_REL = ()" in script


def _meshcom_launcher(root, mc_callsign, saved=None):
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService
    from lhpc.core import commands
    svc = ControllerService(system=FakeSystem().system,
                            paths=Paths(runtime_root=root))
    qemu = svc.stack("meshcom").component("meshcom-qemu")
    cfg = dict(svc.stack_config("meshcom"))
    if saved is not None:
        cfg["mc_callsign"] = saved
    if mc_callsign is not None:
        cfg["mc_callsign"] = mc_callsign
    return commands.render_post_launcher(qemu.post_steps, qemu, cfg, svc.config().operator,
                                         "/rt", "/src", "433", daemon={"power": "14"}), svc


@pytest.mark.parametrize("name", ["__ROOT__", "__GATED__", "__META__", "__RESULT_REL__"])
def test_an_operator_value_equal_to_a_template_marker_stays_literal(tmp_path, name):
    """A node name is free printable text, so it may spell one of the launcher template's own
    markers. It must reach the child as exactly that text — never be substituted (a launcher that
    fails to compile, or an owner name of `False`)."""
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService
    from lhpc.core import commands
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    comp = svc.stack("meshtastic").component("meshtastic")
    cfg = {**svc.stack_config("meshtastic"), "node_name": name, "node_short": "AB"}
    script = commands.render_post_launcher(
        comp.post_steps, comp, cfg, svc.config().operator, str(tmp_path), "/src", "433",
        gated=True, meta={"stack": "meshtastic"},
        result_path=str(tmp_path / "state" / "post" / "r.json"))
    compile(script, "launcher", "exec")
    argvs = [st["argv"] for st in _rendered_steps(script) if st.get("kind") == "exec"]
    owner = next(a for a in argvs if "--set-owner" in a)
    assert owner[owner.index("--set-owner") + 1] == name


def test_meshcom_n0call_refuses_to_render_the_required_setcall(tmp_path):
    """Same contract for the N0CALL placeholder: never silently satisfied, never sent."""
    from lhpc.core.commands import CommandError
    with pytest.raises(CommandError, match="would be skipped"):
        _meshcom_launcher(tmp_path, "N0CALL")


def test_meshcom_empty_call_refuses_to_render_the_required_setcall(tmp_path):
    """REVIEW-FOUND: `--setcall` is REQUIRED, so a skip guard that quietly drops it would make the
    launcher exit 0 and the run report "required post-start completed" without ever sending it.
    Identity enforcement refuses an empty callsign long before this, so it is unreachable in a
    normal start — but if it is ever reached it must fail loudly, not silently satisfy itself and
    not push an empty value at the node."""
    from lhpc.core.commands import CommandError
    with pytest.raises(CommandError, match="would be skipped"):
        _meshcom_launcher(tmp_path, "")


def test_meshcom_saved_call_schedules_retrying_setcall(tmp_path):
    # The shipped step uses the STEPPED schedule [[8,8],[6,15],[26,30]] = 40 attempts over 904 s
    # (B2a: the documented worst Zero-2W boot + 60 s, so a guest reboot in the window's first minute
    # still gets its callsign; the old 168 s window expired with zero sends — live finding).
    script, _ = _meshcom_launcher(tmp_path, "XX0XXA")
    assert "setcall XX0XXA" in script and "'repeat': 40" in script
    assert "'label': 'callsign'" in script
    # The value form: the node's reported call is compared with ours, never a substring.
    step = [st for st in _rendered_steps(script) if st.get("label") == "callsign"][0]
    assert step["probe_expect"] == "XX0XXA" and "probe_stop_on" not in step


def test_meshcom_ephemeral_overrides_saved_and_leaves_config(tmp_path):
    script, svc = _meshcom_launcher(tmp_path, "XX0XXA-3", saved="XX0XXA")
    assert "setcall XX0XXA-3" in script                       # ephemeral wins for this launch
    assert svc.stack_config("meshcom").get("mc_callsign") != "XX0XXA-3"   # saved not mutated


def _pr(port, data="A\n"):
    from lhpc.core.model import Component, ComponentKind, Stack
    comp = Component(id="pr", name="pr", kind=ComponentKind.SERVICE,
                     post_steps=({"kind": "tcp_send", "port": port, "data": data,
                                  "optional": True, "repeat": 100, "interval": 1},))
    return comp, Stack(id="prs", name="prs", components=(comp,), main="pr")


def _record_main(life, comp, stack, extra=None):
    # A real main session leader recorded as the verified role="" launch, so spawn_post_start has a
    # main to bind its runner to (a detached runner must never be unbound).
    import subprocess
    p = subprocess.Popen(["sleep", "60"], start_new_session=True)  # wallclock: a real main process
    for _ in range(50):
        idn = life._capture_identity(p.pid)
        if idn and idn.get("exec") == "sleep":
            break
        time.sleep(0.05)  # wallclock: the kernel's exec window of a real process, bounded
    assert life.record_launch(stack, comp, p.pid, "", ident=life._capture_identity(p.pid), role="", extra=extra)
    return p


@pytest.mark.needs_session
def test_post_runner_owned_and_cancellable(tmp_path):
    life = _real_life(tmp_path)
    comp, stack = _pr(_free_port())
    p = _record_main(life, comp, stack)
    try:
        assert life.spawn_post_start(stack, comp).ok
        recs = life.owned_records("pr", role="post")
        assert len(recs) == 1                              # runner bound to the launch
        pid = recs[0]["pid"]
        assert not life._proc_ceased(pid)                  # runner alive (long retry window)
        assert len(life.owned_records("pr")) == 1          # only the main; post runner not counted
        notes, unverified = life._cancel_post_runners(comp, None)
        assert not unverified and life.owned_records("pr", role="post") == []
        assert life._proc_ceased(pid)                      # runner terminated (gone/zombie)
    finally:
        p.terminate(); p.wait()


@pytest.mark.needs_session
def test_restart_isolation_old_runner_payload_not_delivered(tmp_path):
    import socket
    life = _real_life(tmp_path)
    port = _free_port()
    c1, s1 = _pr(port, "OLD\n")
    p = _record_main(life, c1, s1)
    try:
        assert life.spawn_post_start(s1, c1).ok
        life._cancel_post_runners(c1, None)                # stop before restart -> cancel old runner
        c2, s2 = _pr(port, "NEW\n")
        assert life.spawn_post_start(s2, c2).ok            # restart -> new runner (its own payload)
        srv = socket.socket(); srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", port)); srv.listen(2); srv.settimeout(8)
        got = b""
        try:
            conn, _a = srv.accept(); got = conn.recv(64); conn.close()
        finally:
            srv.close()
            life._cancel_post_runners(c2, None)
        assert b"NEW" in got and b"OLD" not in got         # only the new launch's payload arrives
    finally:
        p.terminate(); p.wait()


@pytest.mark.needs_session
@pytest.mark.wallclock("the real runner is spawned; the 10 s bound tells a non-gating return from waiting out its "
                       "~100 s retry window")
def test_optional_post_start_scheduling_non_gating(tmp_path):
    # scheduling a runner returns ok (non-gating) and does not block on the retry window.
    life = _real_life(tmp_path)
    comp, stack = _pr(_free_port())
    p = _record_main(life, comp, stack)
    try:
        t0 = time.time()
        sched = life.spawn_post_start(stack, comp)
        assert sched.ok and (time.time() - t0) < 10        # returns promptly, not after ~100s
        life._cancel_post_runners(comp, None)
    finally:
        p.terminate(); p.wait()


def _self_binding(**override):
    import os
    idn = Lifecycle._proc_identity(os.getpid())
    b = {"main_launch_id": "x", "main_pid": os.getpid(), "main_starttime": idn["starttime"],
         "main_pgid": idn["pgid"], "main_sid": idn["sid"]}
    b.update(override)
    return b


def _run_bound(binding, port, data="P\n", repeat=4, interval=1, timeout=18):
    import subprocess, sys, tempfile, os, socket, threading
    from lhpc.core import commands
    class _C:
        run_params = []
    class _Op:
        callsign = "N0CALL"
    step = {"kind": "tcp_send", "port": port, "data": data, "optional": True,
            "repeat": repeat, "interval": interval}
    script = commands.render_post_launcher([step], _C(), {}, _Op(), "/rt", "/src", "", binding=binding)
    got = {"b": b""}
    def serve():
        srv = socket.socket(); srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", port)); srv.listen(1); srv.settimeout(timeout)
        try:
            conn, _a = srv.accept(); got["b"] = conn.recv(64); conn.close()
        except socket.timeout:
            pass
        finally:
            srv.close()
    t = threading.Thread(target=serve, daemon=True); t.start()
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as f:
        f.write(script); path = f.name
    try:
        subprocess.run([sys.executable, path], timeout=timeout + 5)
    finally:
        os.unlink(path)
    t.join(timeout=2)
    return got["b"]


@pytest.mark.needs_session
@pytest.mark.slow                   # timed wait (M0: most of its time is a real wait)
def test_bound_runner_sends_when_main_matches():
    assert _run_bound(_self_binding(), _free_port()) == b"P\n"


@pytest.mark.needs_session
@pytest.mark.slow                   # timed wait (M0: most of its time is a real wait)
def test_bound_runner_skips_send_when_main_starttime_changed():
    # main pid reused with a NEW start time (crash + later launch) -> old runner must not send.
    assert _run_bound(_self_binding(main_starttime=1), _free_port()) == b""


@pytest.mark.slow                   # timed wait (M0: most of its time is a real wait)
def test_bound_runner_skips_send_when_main_gone():
    dead = {"main_launch_id": "x", "main_pid": 2 ** 31 - 1, "main_starttime": 1,
            "main_pgid": 1, "main_sid": 1}
    assert _run_bound(dead, _free_port()) == b""


@pytest.mark.parametrize("step", [
    {"kind": "exec", "argv": ["true"]},
    {"kind": "tcp_wait", "port": 9, "timeout": 1},
    {"kind": "tcp_send", "port": 9, "data": "P\n"},
], ids=lambda s: s["kind"])
@pytest.mark.parametrize("optional", [False, True], ids=["required", "optional"])
def test_bound_runner_main_gone_fails_a_required_step_only(step, optional):
    # A REQUIRED step whose bound main is gone did not run: the runner must not exit 0, or the start
    # reads "required post-start completed". An optional (detached) step still stops quietly.
    dead = {"main_launch_id": "x", "main_pid": 2 ** 31 - 1, "main_starttime": 1,
            "main_pgid": 1, "main_sid": 1}
    rc = _run_launcher([{**step, "optional": optional}], binding=dead)
    assert (rc == 0) is optional


@pytest.mark.parametrize("first", [
    {"kind": "exec", "argv": ["true"]},
    {"kind": "tcp_wait", "port": 9, "timeout": 1},
    {"kind": "tcp_send", "port": 9, "data": "P\n"},
], ids=lambda s: s["kind"])
@pytest.mark.parametrize("required_rest", [True, False], ids=["required-rest", "optional-rest"])
def test_bound_runner_main_gone_judges_every_remaining_step(tmp_path, first, required_rest):
    # An OPTIONAL step that meets a dead main must not end the run as a success while a REQUIRED
    # step after it never ran: the outcome is judged by everything left, and the sidecar names
    # the required step that was skipped. An all-optional remainder still stops with 0.
    import json
    dead = {"main_launch_id": "x", "main_pid": 2 ** 31 - 1, "main_starttime": 1,
            "main_pgid": 1, "main_sid": 1}
    root, rp = _sidecar_root(tmp_path)
    steps = [{**first, "optional": True},
             {"kind": "tcp_send", "port": 9, "data": "C\n", "label": "callsign",
              "optional": not required_rest}]
    rc = _run_launcher(steps, binding=dead, result_path=str(rp), runtime=str(root))
    recs = json.loads(rp.read_text())["steps"]
    skipped = [r for r in recs if r.get("label") == "callsign"]
    if required_rest:
        assert rc == 1
        assert skipped and skipped[0]["outcome"] == "main-gone" and skipped[0]["kind"] == "tcp_send"
    else:
        assert rc == 0 and not skipped


def _main_leader(life, port):
    # A real main session leader recorded under the SAME component that has the post_steps, so
    # spawn_post_start can bind its runner to this main launch.
    comp, stack = _pr(port)                       # comp id "pr" WITH post_steps
    p = _record_main(life, comp, stack)
    return p, comp, stack


@pytest.mark.needs_session
def test_an_instances_post_runner_record_names_its_radio(tmp_path):
    # G1-B1A second read M1: an instance's runner record carries its rid, so only that instance's row reads "booting"
    from lhpc.core.commands import Instance
    life = _real_life(tmp_path)
    comp, stack = _pr(_free_port())
    p = _record_main(life, comp, stack, extra={"rid": "r3"})         # r3's main launch
    try:
        assert life.spawn_post_start(stack, comp, {}, "", inst=Instance("r3")).ok
        assert [r.get("rid") for r in life.owned_records("pr", role="post")] == ["r3"]
    finally:
        life._cancel_post_runners(comp, None)
        p.terminate(); p.wait()


@pytest.mark.needs_session
def test_post_runner_binding_recorded_from_main(tmp_path):
    life = _real_life(tmp_path)
    p, comp, stack = _main_leader(life, _free_port())
    try:
        assert life.spawn_post_start(stack, comp, {}, "").ok
        prec = life.owned_records("pr", role="post")[0]
        assert prec.get("main_pid") == p.pid and prec.get("main_starttime")
    finally:
        life._cancel_post_runners(comp, None)
        p.terminate(); p.wait()


@pytest.mark.needs_session
def test_stop_aborts_main_when_runner_unverified(tmp_path, monkeypatch):
    life = _real_life(tmp_path)
    p, comp, stack = _main_leader(life, _free_port())
    try:
        assert life.spawn_post_start(stack, comp, {}, "").ok
        # Force the post-runner to look live-but-unverifiable.
        monkeypatch.setattr(life, "verify_owned", lambda rec: (False, "forced"))
        monkeypatch.setattr(life, "_original_ceased", lambda rec: False)
        signalled = []
        monkeypatch.setattr(life, "_wait_ceased", lambda rec: signalled.append(1) or False)
        res = life.stop(comp)
        assert res.outcome.value == "unverified"                 # non-success
        assert "main NOT signalled" in res.summary               # main never signalled
    finally:
        p.terminate(); p.wait()


@pytest.mark.needs_session
def test_stale_record_removal_failure_is_unverified(tmp_path, monkeypatch):
    life = _real_life(tmp_path)
    p, comp, stack = _main_leader(life, _free_port())
    try:
        assert life.spawn_post_start(stack, comp, {}, "").ok
        monkeypatch.setattr(life, "verify_owned", lambda rec: (False, "gone"))
        monkeypatch.setattr(life, "_original_ceased", lambda rec: True)   # runner ended
        monkeypatch.setattr(life, "_remove_record", lambda rec: False)    # but record won't clear
        notes, unverified = life._cancel_post_runners(comp, None)
        assert unverified                                        # stale-record removal failure typed
    finally:
        life._cancel_post_runners(comp, None)
        p.terminate(); p.wait()


@pytest.mark.needs_session
def test_spawn_record_fail_verified_cleanup_leaves_no_runner(tmp_path, monkeypatch):
    # A real gated runner is spawned; record write fails -> it is never armed and exits doing
    # nothing; proven cessation -> typed scheduling failure, no runner left.
    life = _real_life(tmp_path)
    comp, stack = _pr(_free_port())
    monkeypatch.setattr(life, "_binding_for", lambda cid, band, inst=None: dict(_FAKE_BINDING))
    monkeypatch.setattr(life, "record_launch", lambda *a, **k: False)     # persistence fails
    sched = life.spawn_post_start(stack, comp, {}, "")
    assert sched.ok is False and "terminated" in sched.detail and not sched.unverified


def test_spawn_record_fail_unverified_cleanup_is_typed(tmp_path, monkeypatch):
    life = _real_life(tmp_path)
    comp, stack = _pr(_free_port())
    monkeypatch.setattr(life, "_binding_for", lambda cid, band, inst=None: dict(_FAKE_BINDING))
    monkeypatch.setattr(life, "record_launch", lambda *a, **k: False)
    monkeypatch.setattr(life, "_terminate_unobserved", lambda pid, ident=None: False)  # not proved
    sched = life.spawn_post_start(stack, comp, {}, "")
    assert sched.ok is False and sched.unverified is True         # never "scheduled"/"cancelled"
    assert "scheduled" not in sched.detail and "cancelled" not in sched.detail


def test_render_rejects_bad_retry_and_guard_metadata():
    import pytest
    from lhpc.core import commands
    class _C:
        class _P:
            name = "call"; default = "x"; kind = "str"; validator = ""
        run_params = [_P()]
    class _Op:
        callsign = "N0CALL"
    base = {"kind": "tcp_send", "port": 1234, "data": "x\n"}
    for bad in ({"repeat": 1.5}, {"repeat": True}, {"interval": True},
                {"skip_if_param": "unknown_param"}):
        with pytest.raises(commands.CommandError):
            commands.render_post_launcher([{**base, **bad}], _C(), {}, _Op(), "/rt", "/src", "")


def _pr_main(port):
    from lhpc.core.model import Component, ComponentKind, Stack
    comp = Component(id="pr", name="pr", kind=ComponentKind.SERVICE, run_argv=("sleep", "3"),  # wallclock: a real main
                     post_steps=({"kind": "tcp_send", "port": port, "data": "X\n",
                                  "optional": True, "repeat": 100, "interval": 1},))
    return comp, Stack(id="prs", name="prs", components=(comp,), main="pr")


@pytest.mark.needs_session
def test_preflight_cancels_stale_runner_before_new_start(tmp_path):
    life = _real_life(tmp_path)
    comp, stack = _pr_main(_free_port())
    prior = _record_main(life, comp, stack)                        # prior launch's main (stays live)
    try:
        assert life.spawn_post_start(stack, comp, {}, "").ok       # a LIVE stale runner
        stale = life.owned_records("pr", role="post")[0]["pid"]
        res = life.start(stack, comp, {}, "")                     # preflights + cancels it
        assert res.ok
        assert life.owned_records("pr", role="post") == []        # stale runner gone
        assert life._proc_ceased(stale)
    finally:
        life.stop(comp)
        prior.terminate(); prior.wait()


@pytest.mark.needs_session
def test_preflight_blocks_new_start_when_stale_runner_unverifiable(tmp_path, monkeypatch):
    life = _real_life(tmp_path)
    comp, stack = _pr_main(_free_port())
    prior = _record_main(life, comp, stack)
    try:
        assert life.spawn_post_start(stack, comp, {}, "").ok
        monkeypatch.setattr(life, "verify_owned", lambda rec: (False, "forced"))
        monkeypatch.setattr(life, "_original_ceased", lambda rec: False)
        monkeypatch.setattr(life, "_wait_ceased", lambda rec: False)
        res = life.start(stack, comp, {}, "")
        assert not res.ok and "could not be verified stopped" in res.detail   # new launch blocked
    finally:
        monkeypatch.undo()
        life._cancel_post_runners(comp, None)
        prior.terminate(); prior.wait()


@pytest.mark.needs_session
def test_main_exit_before_post_scheduling_yields_no_unbound_runner(tmp_path):
    # The main dies between launch/readiness and post scheduling -> no verified main -> the runner
    # is never spawned (it can never come up unbound).
    life = _real_life(tmp_path)
    comp, stack = _pr(_free_port())
    p = _record_main(life, comp, stack)
    p.terminate(); p.wait()
    sched = life.spawn_post_start(stack, comp, {}, "")
    assert sched.ok is False and sched.unverified is True
    assert life.owned_records("pr", role="post") == []


@pytest.mark.slow                   # timed wait (M0: most of its time is a real wait)
def test_record_write_failure_delivers_no_payload(tmp_path, monkeypatch):
    import socket
    life = _real_life(tmp_path)
    port = _free_port()
    comp, stack = _pr(port, "PAY\n")
    monkeypatch.setattr(life, "_binding_for", lambda cid, band, inst=None: dict(_FAKE_BINDING))
    monkeypatch.setattr(life, "record_launch", lambda *a, **k: False)   # record never durable
    srv = socket.socket(); srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", port)); srv.listen(1); srv.settimeout(4)
    sched = life.spawn_post_start(stack, comp, {}, "")               # gated runner, never armed
    got = b""
    try:
        conn, _a = srv.accept(); got = conn.recv(64)
    except socket.timeout:
        pass
    finally:
        srv.close()
    assert sched.ok is False and got == b""                          # no side effect ever


@pytest.mark.needs_session
@pytest.mark.slow                   # timed wait (M0: most of its time is a real wait)
def test_bound_runner_skips_send_when_main_zombie(tmp_path):
    import os
    import select
    import subprocess
    z = subprocess.Popen(["true"])                                   # exits immediately -> zombie
    try:
        fd = os.pidfd_open(z.pid)                                    # readable once it has exited; nothing reaps it
        try:
            assert select.select([fd], [], [], 10.0)[0], "the child did not exit within 10 s"
        finally:
            os.close(fd)
        with open("/proc/%d/stat" % z.pid, "rb") as f:
            rest = f.read().rsplit(b") ", 1)[1].split()
        assert rest and rest[0] == b"Z"                              # confirmed zombie
        # binding matches the zombie's start time + session/group -> ONLY the state gates it
        binding = {"main_launch_id": "z", "main_pid": z.pid, "main_starttime": int(rest[19]),
                   "main_pgid": int(rest[2]), "main_sid": int(rest[3])}
        assert _run_bound(binding, _free_port()) == b""              # zombie -> no connect, no send
    finally:
        z.wait()


@pytest.mark.needs_session
@pytest.mark.slow                   # timed wait (M0: most of its time is a real wait)
def test_bound_runner_skips_send_when_session_or_group_changed():
    assert _run_bound(_self_binding(main_sid=999999), _free_port()) == b""
    assert _run_bound(_self_binding(main_pgid=999999), _free_port()) == b""


def test_render_rejects_malformed_binding_and_nonstring_skip_values():
    import pytest
    from lhpc.core import commands
    class _C:
        class _P:
            name = "call"; default = "x"; kind = "str"; validator = ""
        run_params = [_P()]
    class _Op:
        callsign = "N0CALL"
    send = {"kind": "tcp_send", "port": 1, "data": "x\n"}
    for badb in ({"main_launch_id": "m", "main_pid": 0, "main_starttime": 1, "main_pgid": 1,
                  "main_sid": 1},                                     # non-positive pid
                 {"main_launch_id": "m", "main_pid": True, "main_starttime": 1, "main_pgid": 1,
                  "main_sid": 1},                                     # boolean pid
                 {"main_pid": 1, "main_starttime": 1, "main_pgid": 1, "main_sid": 1}):  # no id
        with pytest.raises(commands.CommandError):
            commands.render_post_launcher([send], _C(), {}, _Op(), "/rt", "/src", "", binding=badb)
    for badsv in ([True], [1], [1.5], [None], ["ok", 1]):
        step = {"kind": "tcp_send", "port": 1, "data": "x\n", "skip_if_param": "call",
                "skip_values": badsv}
        with pytest.raises(commands.CommandError):
            commands.render_post_launcher([step], _C(), {}, _Op(), "/rt", "/src", "")
    ok = {"kind": "tcp_send", "port": 1, "data": "x\n", "skip_if_param": "call",
          "skip_values": ["", "N0CALL"]}
    commands.render_post_launcher([ok], _C(), {}, _Op(), "/rt", "/src", "")   # valid -> no raise


@pytest.mark.slow                   # timed wait (M0: most of its time is a real wait)
@pytest.mark.wallclock("the rendered launcher's real 1 s interval between deliveries is the claim, measured at the "
                       "listener")
def test_tcp_send_spaces_successful_deliveries_by_interval(tmp_path):
    # Three SUCCESSFUL deliveries (listener accepts every attempt) are measurably spaced by the
    # validated interval — the sleep applies after a success, not only after a failure.
    import socket, threading, subprocess, sys, tempfile, os
    from lhpc.core import commands
    class _C:
        run_params = []
    class _Op:
        callsign = "N0CALL"
    srv = socket.socket(); srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0)); port = srv.getsockname()[1]; srv.listen(8); srv.settimeout(20)
    stamps = []
    def serve():
        for _ in range(3):
            try:
                c, _a = srv.accept(); c.recv(64); stamps.append(time.monotonic()); c.close()
            except socket.timeout:
                break
    t = threading.Thread(target=serve, daemon=True); t.start()
    step = {"kind": "tcp_send", "port": port, "data": "x\n", "optional": True,
            "repeat": 3, "interval": 1.0}
    script = commands.render_post_launcher([step], _C(), {}, _Op(), "/rt", "/src", "")
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as f:
        f.write(script); path = f.name
    try:
        subprocess.run([sys.executable, path], timeout=20)
    finally:
        t.join(3); os.unlink(path); srv.close()
    assert len(stamps) == 3                                     # every attempt delivered
    assert stamps[1] - stamps[0] >= 0.8                        # spaced by ~interval
    assert stamps[2] - stamps[1] >= 0.8


@pytest.mark.needs_session
@pytest.mark.slow                   # timed wait (M0: most of its time is a real wait)
def test_arm_write_exception_is_not_scheduled(tmp_path, monkeypatch):
    # os.write raising AFTER a durable record: no payload, not scheduled, record removed once
    # cessation is proven.
    import socket
    life = _real_life(tmp_path)
    port = _free_port()
    comp, stack = _pr(port, "PAY\n")
    p = _record_main(life, comp, stack)
    def boom(fd):
        raise OSError("EPIPE")
    monkeypatch.setattr(life, "_arm", boom)
    srv = socket.socket(); srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", port)); srv.listen(1); srv.settimeout(4)
    try:
        sched = life.spawn_post_start(stack, comp, {}, "")
        got = b""
        try:
            conn, _a = srv.accept(); got = conn.recv(64)
        except socket.timeout:
            pass
        assert sched.ok is False and "scheduled" not in sched.detail and not sched.unverified
        assert got == b""                                      # no side effect ever
        assert life.owned_records("pr", role="post") == []     # record removed after cessation
    finally:
        srv.close(); p.terminate(); p.wait()


@pytest.mark.needs_session
def test_arm_write_zero_is_not_scheduled(tmp_path, monkeypatch):
    # A short/zero write (os.write -> 0) is treated identically: non-success, record removed.
    life = _real_life(tmp_path)
    comp, stack = _pr(_free_port())
    p = _record_main(life, comp, stack)
    monkeypatch.setattr(life, "_arm", lambda fd: False)
    try:
        sched = life.spawn_post_start(stack, comp, {}, "")
        assert sched.ok is False and "scheduled" not in sched.detail and not sched.unverified
        assert life.owned_records("pr", role="post") == []
    finally:
        p.terminate(); p.wait()


@pytest.mark.needs_session
def test_arm_failure_uncertain_cessation_is_unverified(tmp_path, monkeypatch):
    # Arm fails and the runner's cessation cannot be proven: unverified=True, not scheduled, and the
    # ownership record is RETAINED.
    life = _real_life(tmp_path)
    comp, stack = _pr(_free_port())
    p = _record_main(life, comp, stack)
    real_verify = life.verify_owned
    monkeypatch.setattr(life, "_arm", lambda fd: False)
    monkeypatch.setattr(life, "verify_owned",
                        lambda rec: (False, "forced") if rec.get("role") == "post"
                        else real_verify(rec))
    monkeypatch.setattr(life, "_original_ceased", lambda rec: False)
    try:
        sched = life.spawn_post_start(stack, comp, {}, "")
        assert sched.ok is False and sched.unverified is True and "scheduled" not in sched.detail
        assert life.owned_records("pr", role="post")           # ownership retained
    finally:
        monkeypatch.undo()
        life._cancel_post_runners(comp, None)
        p.terminate(); p.wait()


def test_render_skip_values_strict_falsey_and_valid():
    import pytest
    from lhpc.core import commands
    class _C:
        class _P:
            name = "call"; default = "x"; kind = "str"; validator = ""
        run_params = [_P()]
    class _Op:
        callsign = "N0CALL"
    base = {"kind": "tcp_send", "port": 1, "data": "x\n", "skip_if_param": "call"}
    def render(step):
        return commands.render_post_launcher([step], _C(), {}, _Op(), "/rt", "/src", "")
    for bad in (None, False, 0, "", {}, [True], [1], [1.5], [None], ["ok", 1]):
        with pytest.raises(commands.CommandError):
            render({**base, "skip_values": bad})
    for good in ([], (), ["", "N0CALL"]):
        render({**base, "skip_values": good})                  # valid -> no raise
    render(base)                                               # absent key defaults to [] -> valid


def _sidecar_svc(tmp_path, steps, alive_pid=None):
    """A service whose runtime root carries a fabricated CEASED role='post' record with a
    result sidecar (no live main -> the binding cross-check is skipped)."""
    import json
    from lhpc.core import runtime_fs
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    life = svc._lifecycle()
    result = tmp_path / "state" / "post" / "u1.result.json"
    runtime_fs.ensure_dir(life.paths, result.parent)
    result.write_text(json.dumps({"v": 1, "steps": steps, "done": True}))
    rec = {"launch_id": "meshcom-qemu__x__post-99999999", "stack": "meshcom",
           "component": "meshcom-qemu", "band": "", "pid": alive_pid or 99999999,
           "role": "post", "launched_at": 1000, "result_path": str(result),
           "log_path": str(tmp_path / "logs" / "post-u1.log"),
           "version": 1, "requested_target": "", "start_scope": "", "boot_id": ""}
    if alive_pid:
        # _original_ceased treats a starttime mismatch as confirmed pid reuse -> record the
        # LIVE starttime so the runner reads as still alive (retry window active).
        rec["starttime"] = (life._proc_identity(alive_pid) or {}).get("starttime")
    owned = life._owned_dir()
    runtime_fs.ensure_dir(life.paths, owned)
    (owned / f"{rec['launch_id']}.json").write_text(json.dumps(rec))
    return svc


def test_status_shows_confirmed_outcome_line(tmp_path):
    svc = _sidecar_svc(tmp_path, [{"kind": "tcp_send", "label": "callsign",
                                   "outcome": "acked", "attempts": 7, "elapsed_s": 214.3}])
    lines = svc._post_start_outcomes("meshcom-qemu")
    assert lines == ["post-start: callsign confirmed on attempt 7 after 214.3s"]
    # The line reaches BOTH the global and the SCOPED status (the operator lands on
    # `lhpc status meshcom` from the run's next_commands hint).
    assert any("callsign confirmed on attempt 7" in d for d in svc.status().details)
    assert any("callsign confirmed on attempt 7" in d
               for d in svc.status("meshcom").details)


def test_status_shows_not_applied_line_with_reapply_hint(tmp_path):
    svc = _sidecar_svc(tmp_path, [{"kind": "tcp_send", "label": "callsign",
                                   "outcome": "exhausted", "attempts": 36,
                                   "elapsed_s": 790.1}])
    lines = svc._post_start_outcomes("meshcom-qemu")
    assert len(lines) == 1
    assert "callsign NOT applied" in lines[0] and "console never became ready" in lines[0]
    assert "lhpc stack poststart meshcom@r1" in lines[0]
    assert any("NOT applied" in d for d in svc.status("meshcom").details)


def test_status_shows_unverified_line_with_reapply_hint(tmp_path):
    svc = _sidecar_svc(tmp_path, [{"kind": "tcp_send", "label": "callsign",
                                   "outcome": "unverified", "attempts": 30,
                                   "elapsed_s": 801.4}])
    lines = [d for d in svc.status("meshcom").details if "post-start:" in d]
    assert len(lines) == 1
    assert "callsign UNVERIFIED" in lines[0]
    assert "lhpc stack poststart meshcom@r1" in lines[0]


def test_status_outcome_unknown_on_unreadable_sidecar(tmp_path):
    svc = _sidecar_svc(tmp_path, [])
    # corrupt the sidecar -> fail-soft 'outcome unknown', never an exception into status
    (tmp_path / "state" / "post" / "u1.result.json").write_text("{not json")
    lines = svc._post_start_outcomes("meshcom-qemu")
    assert len(lines) == 1 and "outcome unknown" in lines[0]
    assert svc.status("meshcom").ok


def test_status_running_window_line_while_runner_alive(tmp_path):
    import os
    svc = _sidecar_svc(tmp_path, [], alive_pid=os.getpid())   # this pid is alive -> window active
    lines = svc._post_start_outcomes("meshcom-qemu")
    assert len(lines) == 1 and "retry window active" in lines[0]


def test_status_empty_steps_reports_nothing(tmp_path):
    # Render-time-skipped step (empty/N0CALL callsign) -> empty steps -> NO line, never a failure.
    svc = _sidecar_svc(tmp_path, [])
    assert svc._post_start_outcomes("meshcom-qemu") == []


def test_poststart_unknown_target_refused(tmp_path):
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    assert not svc.poststart("nope", apply=True).ok


def test_poststart_target_without_post_steps_refused(tmp_path):
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    res = svc.poststart("loraham-daemon", apply=True)
    assert not res.ok and "no post-start steps" in res.summary


def test_poststart_plan_lists_components(tmp_path):
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    res = svc.poststart("meshcom", apply=False)
    assert res.ok and any("meshcom-qemu" in d for d in res.details)


@pytest.mark.needs_session
def test_poststart_not_running_component_blocked(tmp_path, set_call):
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    set_call(svc)
    res = svc.poststart("meshcom", apply=True)
    assert not res.ok
    assert any(r.component == "meshcom-qemu" and r.outcome.value == "blocked"
               for r in res.results)
    assert any("start it first" in d for d in res.details)


@pytest.mark.needs_session
def test_poststart_running_component_cancels_then_reruns(tmp_path, monkeypatch, set_call):
    # A RUNNING component: poststart cancels any live runner FIRST (one-exchange console must
    # never see two senders), then re-runs via the SAME _run_post_start the start path uses.
    import types
    from lhpc.core.model import RunState
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    set_call(svc)
    snap = svc.build_snapshot()
    for ss in snap.stacks:
        if "meshcom-qemu" in ss.components:
            ss.components["meshcom-qemu"] = types.SimpleNamespace(run_state=RunState.RUNNING)
    monkeypatch.setattr(ControllerService, "build_snapshot", lambda self: snap)
    calls = {"cancel": 0, "rerun": []}
    class _LifeStub:
        def owned_inventory(self):                 # K5: the instances' records are read
            return [], [], None

        def owned_records(self, comp_id, band=None, role="", rid=None):
            return []

        def _cancel_post_runners(self, comp, band, rid=None):
            calls["cancel"] += 1
            return (["post-runner pid 1: cancelled"], False)
    monkeypatch.setattr(ControllerService, "_lifecycle", lambda self: _LifeStub())
    def cap(self, life, stack, comp, comp_cfg, band, announce=None, strict=False, require_all=False, inst=None):
        calls["rerun"].append(comp.id)
        assert strict is True             # the verb must surface a scheduling failure as FAILED
        return (None, "optional post-start scheduled")
    monkeypatch.setattr(ControllerService, "_run_post_start", cap)
    res = svc.poststart("meshcom", apply=True)
    assert res.ok
    assert calls["cancel"] == 1 and calls["rerun"] == ["meshcom-qemu"]
    # SCHEDULED, not applied: ok (the scheduling worked) but NOT verified until the sidecar says so.
    row = next(r for r in res.results if r.component == "meshcom-qemu")
    assert row.outcome.value == "started" and row.ok is True and row.verified is False


@pytest.mark.needs_session
def test_poststart_unverified_cancel_refuses_second_sender(tmp_path, monkeypatch, set_call):
    import types
    from lhpc.core.model import RunState
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    set_call(svc)
    snap = svc.build_snapshot()
    for ss in snap.stacks:
        if "meshcom-qemu" in ss.components:
            ss.components["meshcom-qemu"] = types.SimpleNamespace(run_state=RunState.RUNNING)
    monkeypatch.setattr(ControllerService, "build_snapshot", lambda self: snap)
    class _LifeStub:
        def owned_inventory(self):                 # K5: the instances' records are read
            return [], [], None

        def owned_records(self, comp_id, band=None, role="", rid=None):
            return []

        def _cancel_post_runners(self, comp, band, rid=None):
            return (["post-runner pid 1: SIGTERM sent but NOT verified stopped"], True)
    monkeypatch.setattr(ControllerService, "_lifecycle", lambda self: _LifeStub())
    ran = []
    monkeypatch.setattr(ControllerService, "_run_post_start",
                        lambda self, *a, **k: ran.append(1) or (None, ""))
    res = svc.poststart("meshcom", apply=True)
    assert not res.ok and not ran                       # never a second concurrent sender
    assert any(r.outcome.value == "unverified" for r in res.results)


@pytest.mark.needs_session
def test_cancel_post_runners_removes_result_and_launcher_sidecars(tmp_path):
    from pathlib import Path as _P
    life = _real_life(tmp_path)
    comp, stack = _pr(_free_port())
    p = _record_main(life, comp, stack)
    try:
        sched = life.spawn_post_start(stack, comp)
        assert sched.ok and sched.log_path.endswith(".log")
        rec = life.owned_records("pr", role="post")[0]
        lp, rp = rec["launcher_path"], rec["result_path"]
        assert _P(lp).exists()                          # launcher written for the spawn
        notes, unverified = life._cancel_post_runners(comp, None)
        assert not unverified
        assert not _P(lp).exists() and not _P(rp).exists()   # sidecars die with the record
    finally:
        p.terminate(); p.wait()


def test_required_post_start_announces_log(tmp_path, monkeypatch):
    # The synchronous required path forwards on_log_open into run_job -> the post log is
    # announced the moment it exists (before the possibly-long runner executes).
    life = _bound_life(tmp_path, monkeypatch)
    seen = []
    jr = life.run_required_post_start(STK, _req_comp(),
                                      on_log_open=lambda n, p: seen.append((n, p)))
    assert jr.ok
    assert len(seen) == 1
    name, path = seen[0]
    assert name.startswith("post-c-") and path.endswith(f"{name}.log")  # rule-10: a generated name: a fixed lead and a unique part


def test_run_post_start_announces_detached_runner_log(tmp_path):
    # The detached optional path: _run_post_start announces the schedule's log_path through
    # the same per-component announcer the start details use.
    from lhpc.core.lifecycle import PostStartSchedule
    from lhpc.core.probes.backends import FakeSystem
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    class _L:
        def has_required_post_start(self, comp):
            return False
        def spawn_post_start(self, stack, comp, cfg, band="", inst=None, daemon=None):
            return PostStartSchedule(True, "scheduled", log_path="/rt/logs/post-c-1-2.log")
    details = []
    ok, summary = svc._run_post_start(_L(), STK, _opt_comp(), {}, "",
                                      announce=svc._log_announcer("c", details))
    assert ok is None and "scheduled" in summary
    assert details == ["  [log] c -> tail -f /rt/logs/post-c-1-2.log"]


@pytest.mark.needs_session
def test_start_details_announce_start_capture_log(tmp_path, monkeypatch, set_call, real_spawn):
    # the start flow announces the start capture log as a copy-pasteable tail line.
    svc = _kiss_svc(tmp_path)
    set_call(svc)
    monkeypatch.setattr(ControllerService, "_lifecycle",
                        lambda svc: _fake_life_factory(real_spawn, svc))
    res = svc.start("kiss", apply=True)
    assert any("[log] loraham-kiss-tnc -> tail -f" in d and "start-loraham-kiss-tnc" in d
               for d in res.details), res.details


def _running_meshcom_svc(set_call, tmp_path, monkeypatch):
    """A service whose meshcom-qemu reads RUNNING, with the lifecycle stubbed out."""
    import types
    from lhpc.core.model import RunState
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    set_call(svc)
    snap = svc.build_snapshot()
    for ss in snap.stacks:
        if "meshcom-qemu" in ss.components:
            ss.components["meshcom-qemu"] = types.SimpleNamespace(run_state=RunState.RUNNING)
    monkeypatch.setattr(ControllerService, "build_snapshot", lambda self: snap)
    class _LifeStub:
        def owned_inventory(self):                 # K5: the instances' records are read
            return [], [], None

        def owned_records(self, comp_id, band=None, role="", rid=None):
            return []

        def _cancel_post_runners(self, comp, band, rid=None):
            return ([], False)
    monkeypatch.setattr(ControllerService, "_lifecycle", lambda self: _LifeStub())
    return svc


@pytest.mark.needs_session
def test_poststart_scheduling_failure_is_a_failed_result(tmp_path, monkeypatch, set_call):
    # A runner that could NOT be scheduled is a FAILURE of the verb (whose only job is this
    # work) — never a VERIFIED row. The transport detail must reach the operator.
    svc = _running_meshcom_svc(set_call, tmp_path, monkeypatch)
    monkeypatch.setattr(
        ControllerService, "_run_post_start",
        lambda self, life, stack, comp, cfg, band, announce=None, strict=False, require_all=False, inst=None:
        (False if strict else None,
         "optional post-start could NOT be scheduled: launcher write failed: disk full"))
    res = svc.poststart("meshcom", apply=True)
    assert not res.ok
    assert any(r.component == "meshcom-qemu" and r.outcome.value == "failed"
               for r in res.results)
    assert any("could NOT be scheduled" in d and "disk full" in d for d in res.details)
    assert "did not fully apply" in res.summary


@pytest.mark.needs_session
def test_poststart_success_says_scheduled_not_applied(tmp_path, monkeypatch, set_call):
    # The sidecar is the only source of "applied": a detached re-run has only been SCHEDULED,
    # so the verb points at where the real outcome will show up.
    svc = _running_meshcom_svc(set_call, tmp_path, monkeypatch)
    monkeypatch.setattr(
        ControllerService, "_run_post_start",
        lambda self, life, stack, comp, cfg, band, announce=None, strict=False, require_all=False, inst=None:
        (None, "optional post-start scheduled"))
    res = svc.poststart("meshcom", apply=True)
    assert res.ok
    blob = res.summary + " " + " ".join(res.details)
    assert "re-scheduled" in blob and "lhpc status meshcom" in blob
    assert "applied" not in res.summary                     # never claims the callsign landed


@pytest.mark.needs_session
def test_poststart_required_steps_report_completion(tmp_path, monkeypatch, set_call):
    # A REQUIRED step runs synchronously, so its completion IS proven — keep that wording.
    svc = _running_meshcom_svc(set_call, tmp_path, monkeypatch)
    monkeypatch.setattr(
        ControllerService, "_run_post_start",
        lambda self, life, stack, comp, cfg, band, announce=None, strict=False, require_all=False, inst=None:
        (True, "required post-start completed"))
    res = svc.poststart("meshcom", apply=True)
    assert res.ok
    assert any("required post-start completed" in d for d in res.details)


def test_run_post_start_strict_flag_only_changes_the_optional_failure(tmp_path, monkeypatch):
    # The START path must stay NON-gating on an optional scheduling failure (strict=False),
    # while the verb sees the same failure as False.
    from lhpc.core.lifecycle import PostStartSchedule
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    class _L:
        def has_required_post_start(self, comp):
            return False
        def spawn_post_start(self, stack, comp, cfg, band="", inst=None, daemon=None):
            return PostStartSchedule(False, "launcher write failed: disk full")
    lax, s1 = svc._run_post_start(_L(), STK, _opt_comp(), {}, "")
    strict, s2 = svc._run_post_start(_L(), STK, _opt_comp(), {}, "", strict=True)
    assert lax is None and strict is False
    assert s1 == s2 and "could NOT be scheduled" in s1


def test_result_tmp_is_exclusive_nofollow_and_mode_0600(tmp_path):
    # The generated runner must not clobber-open its temp leaf, and it must publish
    # DESCRIPTOR-RELATIVE: os.rename with src/dst dir-fds (os.rename is the call listed in
    # os.supports_dir_fd), never os.replace on a re-resolved absolute path.
    import json
    import os as _os
    import stat as _stat
    root, rp = _sidecar_root(tmp_path)
    script = _render_steps([{"kind": "tcp_send", "port": _free_port(), "data": "x\n",
                             "optional": True, "repeat": 1}], result_path=str(rp),
                           runtime=str(root))
    for frag in ("O_EXCL", "O_NOFOLLOW", "O_DIRECTORY", "0o600", "os.fsync",
                 "os.rename", "dir_fd"):
        assert frag in script, frag
    assert 'open(tmp, "w")' not in script                 # never the clobbering builtin open
    assert "os.replace(" not in script                    # absolute-path publish is gone
    assert _run_launcher([{"kind": "tcp_send", "port": _free_port(), "data": "x\n",
                           "optional": True, "repeat": 1}], result_path=str(rp),
                         runtime=str(root)) == 0
    assert json.loads(rp.read_text())["steps"][0]["outcome"] == "exhausted"
    assert _stat.S_IMODE(_os.stat(rp).st_mode) == 0o600
    assert not list(rp.parent.glob(".r.json.tmp-*"))      # no temp survives a publish


def test_result_write_survives_a_pre_planted_stale_tmp(tmp_path):
    # A killed earlier runner can leave a temp leaf behind. The random nonce ALONE is what makes
    # the next run publish safely — nothing is pre-unlinked, so a planted leaf (a name the runner
    # never chose and must not trust) is left exactly as it was.
    import json
    root, rp = _sidecar_root(tmp_path)
    planted = rp.parent / ".r.json.tmp-99999-deadbeefdeadbeef"
    planted.write_text("{ garbage")
    assert _run_launcher([{"kind": "tcp_send", "port": _free_port(), "data": "x\n",
                           "optional": True, "repeat": 1}], result_path=str(rp),
                         runtime=str(root)) == 0
    assert json.loads(rp.read_text())["steps"][0]["outcome"] == "exhausted"
    assert planted.read_text() == "{ garbage"      # never consumed, never pre-unlinked


def test_result_leaf_symlink_is_refused_not_replaced(tmp_path):
    # A symlinked PUBLISHED leaf is now REFUSED outright (lstat via dir_fd), where the old
    # absolute os.replace merely swapped the link. The victim is untouched either way, but the
    # link must survive: we never publish through it.
    root, rp = _sidecar_root(tmp_path)
    victim = tmp_path / "victim"
    victim.write_text("KEEP")
    rp.symlink_to(victim)
    assert _run_launcher([{"kind": "tcp_send", "port": _free_port(), "data": "x\n",
                           "optional": True, "repeat": 1}], result_path=str(rp),
                         runtime=str(root)) == 0        # sidecar is best-effort: run still ok
    assert victim.read_text() == "KEEP"
    assert rp.is_symlink()                              # refused, not replaced


def test_exec_records_ok_failed_and_missing_binary(tmp_path):
    # Every effectful exec records a bounded typed result — a failed one can never leave a
    # "successful empty sidecar" behind.
    import json
    root, rp = _sidecar_root(tmp_path)
    steps = [{"kind": "exec", "argv": ["true"], "optional": True, "label": "fine"},
             {"kind": "exec", "argv": ["false"], "optional": True, "label": "boom"},
             {"kind": "exec", "argv": ["/nonexistent/meshtastic"], "optional": True,
              "label": "absent"}]
    assert _run_launcher(steps, result_path=str(rp), runtime=str(root)) == 0
    got = {s["label"]: s for s in json.loads(rp.read_text())["steps"]}
    assert got["fine"]["outcome"] == "ok" and got["fine"]["rc"] == 0
    assert got["boom"]["outcome"] == "failed" and got["boom"]["rc"] == 1
    assert got["absent"]["outcome"] == "failed" and got["absent"]["rc"] is None
    assert all(isinstance(s["elapsed_s"], (int, float)) for s in got.values())


def test_required_exec_failure_flushes_the_sidecar_before_exiting(tmp_path):
    # The launcher exits non-zero AND the failure is already durable — the whole point of
    # flushing on every append.
    import json
    root, rp = _sidecar_root(tmp_path)
    assert _run_launcher([{"kind": "exec", "argv": ["false"], "required": True,
                           "label": "region"}], result_path=str(rp), runtime=str(root)) != 0
    data = json.loads(rp.read_text())
    assert data["steps"][0]["outcome"] == "failed" and data["steps"][0]["label"] == "region"
    assert data["done"] is False              # the runner did not reach its normal end


def test_exec_label_defaults_to_basename_not_the_resolved_path(tmp_path):
    # `paths` resolves argv[0] to an absolute managed binary; the STATUS label must stay the
    # original basename so an operator reads "true", never a venv location.
    root, rp = _sidecar_root(tmp_path)
    real = tmp_path / "bin" / "true"
    real.parent.mkdir(parents=True)
    real.write_text("#!/bin/sh\nexit 0\n")
    real.chmod(0o755)
    script = _render_steps([{"kind": "exec", "argv": ["true"], "optional": True,
                             "paths": [str(real)]}], result_path=str(rp), runtime=str(root))
    assert repr(str(real)) in script                     # resolved to the absolute path ...
    assert "'label': 'true'" in script                   # ... but labelled by basename


def test_exec_detail_is_bounded_and_traceback_free(tmp_path):
    # A child's stderr reaches the LOG verbatim but the sidecar keeps only a short sanitised
    # excerpt — and the status view never renders it at all.
    import json
    import sys as _sys
    root, rp = _sidecar_root(tmp_path)
    noisy = ("import sys;"
             "sys.stderr.write('Traceback (most recent call last):\\n');"
             "sys.stderr.write('  File \"/secret/path.py\", line 3, in f\\n');"
             "sys.stderr.write('boom ' * 500 + '\\n');"
             "sys.exit(3)")
    assert _run_launcher([{"kind": "exec", "argv": [_sys.executable, "-c", noisy],
                           "optional": True, "label": "noisy"}],
                         result_path=str(rp), runtime=str(root)) == 0
    st = json.loads(rp.read_text())["steps"][0]
    assert st["outcome"] == "failed" and st["rc"] == 3
    assert len(st["detail"]) <= 200
    assert "Traceback" not in st["detail"] and "/secret/path.py" not in st["detail"]
    assert '"' not in st["detail"] and "`" not in st["detail"]


@pytest.mark.slow                   # timed wait (M0: most of its time is a real wait)
def test_tcp_wait_records_ready_and_timeout(tmp_path):
    import json
    import socket as _socket
    root, rp = _sidecar_root(tmp_path)
    srv = _socket.socket(); srv.bind(("127.0.0.1", 0)); srv.listen(1)
    port = srv.getsockname()[1]
    try:
        assert _run_launcher([{"kind": "tcp_wait", "port": port, "timeout": 5,
                               "optional": True, "label": "api"}],
                             result_path=str(rp), runtime=str(root)) == 0
        st = json.loads(rp.read_text())["steps"][0]
        assert st["outcome"] == "ready" and st["attempts"] >= 1
    finally:
        srv.close()
    root2, rp2 = _sidecar_root(tmp_path / "b")
    assert _run_launcher([{"kind": "tcp_wait", "port": _free_port(), "timeout": 1,
                           "optional": True, "label": "api"}],
                         result_path=str(rp2), runtime=str(root2)) == 0
    assert json.loads(rp2.read_text())["steps"][0]["outcome"] == "timeout"


def test_delay_only_set_records_nothing(tmp_path):
    import json
    root, rp = _sidecar_root(tmp_path)
    assert _run_launcher([{"kind": "delay", "seconds": 0}],
                         result_path=str(rp), runtime=str(root)) == 0
    data = json.loads(rp.read_text())
    assert data["steps"] == [] and data["done"] is True


@pytest.mark.needs_session
def test_required_post_start_refuses_without_a_verified_main_binding(tmp_path):
    # The synchronous runner used to get BINDING=None, making its _main_ok() a no-op — it would
    # push settings at a main that had died or been replaced. It now refuses, typed.
    from lhpc.core.jobs import JobState
    life = _real_life(tmp_path)
    jr = life.run_required_post_start(STK, _req_comp())
    assert jr.state == JobState.FAILED and not jr.ok
    assert any("no verified main launch" in t for t in jr.tail)


def test_required_sidecar_leaf_is_unique_per_launch():
    from lhpc.core.lifecycle import Lifecycle
    a = Lifecycle.required_result_leaf({"main_launch_id": "comp__x__1234"})
    b = Lifecycle.required_result_leaf({"main_launch_id": "comp__x__5678"})
    assert a != b                                        # a new launch writes a NEW leaf
    assert a.startswith("required-") and a.endswith(".result.json")  # rule-10: a generated name: a fixed lead and a unique part
    assert "/" not in a and ".." not in a                # hashed: never shaped by the id


@pytest.mark.needs_session
def test_poststart_detached_scheduling_is_started_not_verified(tmp_path, monkeypatch, set_call):
    from lhpc.core.outcomes import Outcome
    svc = _running_meshcom_svc(set_call, tmp_path, monkeypatch)
    monkeypatch.setattr(
        ControllerService, "_run_post_start",
        lambda self, life, stack, comp, cfg, band, announce=None, strict=False, require_all=False, inst=None:
        (None, "optional post-start scheduled"))
    res = svc.poststart("meshcom", apply=True)
    row = next(r for r in res.results if r.component == "meshcom-qemu")
    assert res.ok is True                      # the action did its job: it scheduled the work
    assert row.outcome is Outcome.STARTED
    assert row.ok is True and row.verified is False   # not proven applied until the sidecar lands
    assert "re-scheduled" in " ".join(res.details) + res.summary


@pytest.mark.needs_session
def test_poststart_synchronous_required_run_stays_verified(tmp_path, monkeypatch, set_call):
    # A REQUIRED step runs synchronously, so its completion IS proven — it must stay VERIFIED
    # (the STARTED change must not over-broaden).
    from lhpc.core.outcomes import Outcome
    svc = _running_meshcom_svc(set_call, tmp_path, monkeypatch)
    monkeypatch.setattr(
        ControllerService, "_run_post_start",
        lambda self, life, stack, comp, cfg, band, announce=None, strict=False, require_all=False, inst=None:
        (True, "required post-start completed"))
    res = svc.poststart("meshcom", apply=True)
    row = next(r for r in res.results if r.component == "meshcom-qemu")
    assert row.outcome is Outcome.VERIFIED and row.verified is True


def _band_svc(set_call, tmp_path):
    """A service whose lifecycle spawns real processes, so ownership records are genuinely
    verifiable (`_binding_for` demands a live, identity-matching main)."""
    radios_fixture.write(tmp_path)                         # stage L5: clients run on their band's radio
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    set_call(svc)
    return svc


def _record_main_on_band(life, stack, comp, band):
    """Record a REAL running main for comp on `band`, exactly as a start would."""
    import subprocess
    p = subprocess.Popen(["sleep", "60"], start_new_session=True)  # wallclock: a real main process
    for _ in range(50):
        idn = life._capture_identity(p.pid)
        if idn and idn.get("exec") == "sleep":
            break
        time.sleep(0.05)  # wallclock: the kernel's exec window of a real process, bounded
    assert life.record_launch(stack, comp, p.pid, band,
                             ident=life._capture_identity(p.pid), role="")
    return p


def _write_required_sidecar(life, binding, *, comp_id, band, outcome="ok", label="region"):
    """The sidecar the SYNCHRONOUS required run writes: leaf derived from the launch binding."""
    import json as _json
    from lhpc.core import runtime_fs as _rfs
    path = life.paths.under("state", "post", life.required_result_leaf(binding))
    _rfs.ensure_dir(life.paths, path.parent)
    path.write_text(_json.dumps({
        "v": 1, "meta": {"comp": comp_id, "band": band, "role": "required"},
        "binding": binding,
        "steps": [{"kind": "exec", "label": label, "outcome": outcome, "rc": 0,
                   "attempts": 1, "elapsed_s": 1.0}],
        "done": True}))
    return path


def _mesh(svc):
    stack = next(s for s in svc.stacks() if s.id == "meshtastic")
    return stack, next(c for c in stack.components if c.id == "meshtastic")


@pytest.mark.needs_session
@pytest.mark.parametrize("band", ["433", "868"])
def test_required_outcome_is_rendered_for_the_launch_band(tmp_path, band, set_call):
    # REGRESSION: the lookup used to be band-less, so it could never match meshtastic's real
    # band-scoped ownership record and the required region outcome silently never rendered.
    svc = _band_svc(set_call, tmp_path)
    life = svc._lifecycle()
    stack, comp = _mesh(svc)
    p = _record_main_on_band(life, stack, comp, band)
    try:
        launch_band_fixture.set_launch_band(svc, stack.id, band)
        binding = life._binding_for(comp.id, band)
        assert binding is not None, "the band-scoped main must be verifiable"
        _write_required_sidecar(life, binding, comp_id=comp.id, band=band)
        lines = svc._required_post_outcomes(comp.id)
        assert any("region applied" in ln for ln in lines), lines
        assert any("region applied" in ln for ln in svc._post_start_outcomes(comp.id))
    finally:
        p.terminate(); p.wait()


@pytest.mark.needs_session
def test_required_outcome_of_another_band_is_not_rendered(tmp_path, set_call):
    # The stack is running on 868; a sidecar left by a 433 launch must never be displayed.
    svc = _band_svc(set_call, tmp_path)
    life = svc._lifecycle()
    stack, comp = _mesh(svc)
    p = _record_main_on_band(life, stack, comp, "868")
    try:
        launch_band_fixture.set_launch_band(svc, stack.id, "868")
        binding = life._binding_for(comp.id, "868")
        assert binding is not None
        # same launch, but the file claims it belongs to the OTHER band
        _write_required_sidecar(life, binding, comp_id=comp.id, band="433")
        assert svc._required_post_outcomes(comp.id) == []
    finally:
        p.terminate(); p.wait()


@pytest.mark.needs_session
def test_required_outcome_from_a_stale_launch_is_not_rendered(tmp_path, set_call):
    svc = _band_svc(set_call, tmp_path)
    life = svc._lifecycle()
    stack, comp = _mesh(svc)
    p = _record_main_on_band(life, stack, comp, "433")
    try:
        launch_band_fixture.set_launch_band(svc, stack.id, "433")
        binding = dict(life._binding_for(comp.id, "433"))
        import json as _json
        from lhpc.core import runtime_fs as _rfs
        stale = dict(binding, main_pid=binding["main_pid"] + 100000,
                     main_launch_id=binding["main_launch_id"] + "-old")
        # Placed at the CURRENT leaf (so it IS found) but recording a PREVIOUS launch's binding:
        # the binding comparison, not the filename, is what must reject it.
        path = life.paths.under("state", "post", life.required_result_leaf(binding))
        _rfs.ensure_dir(life.paths, path.parent)
        path.write_text(_json.dumps({
            "v": 1, "meta": {"comp": comp.id, "band": "433", "role": "required"},
            "binding": stale,
            "steps": [{"kind": "exec", "label": "region", "outcome": "ok", "rc": 0}],
            "done": True}))
        assert svc._required_post_outcomes(comp.id) == []
    finally:
        p.terminate(); p.wait()


@pytest.mark.needs_session
@pytest.mark.parametrize("meta", [
    {"comp": "meshtastic", "band": "433"},                       # no role
    {"comp": "other-comp", "band": "433", "role": "required"},   # another component
    {"role": "required"},                                        # missing comp/band
    "not-a-dict",
])
def test_required_outcome_with_malformed_meta_is_not_rendered(tmp_path, meta, set_call):
    import json as _json
    from lhpc.core import runtime_fs as _rfs
    svc = _band_svc(set_call, tmp_path)
    life = svc._lifecycle()
    stack, comp = _mesh(svc)
    p = _record_main_on_band(life, stack, comp, "433")
    try:
        launch_band_fixture.set_launch_band(svc, stack.id, "433")
        binding = life._binding_for(comp.id, "433")
        path = life.paths.under("state", "post", life.required_result_leaf(binding))
        _rfs.ensure_dir(life.paths, path.parent)
        path.write_text(_json.dumps({"v": 1, "meta": meta, "binding": binding,
                                     "steps": [{"kind": "exec", "label": "region",
                                                "outcome": "ok", "rc": 0}], "done": True}))
        assert svc._required_post_outcomes(comp.id) == []
    finally:
        p.terminate(); p.wait()


@pytest.mark.needs_session
def test_required_outcome_unchanged_for_a_bandless_stack(tmp_path, set_call):
    # A single-band/bandless stack has no band marker: the lookup must still resolve with "".
    svc = _band_svc(set_call, tmp_path)
    life = svc._lifecycle()
    stack = next(s for s in svc.stacks() if s.id == "meshcom")
    comp = next(c for c in stack.components if c.id == "meshcom-qemu")
    assert svc.stack_bands(stack.id) == ()          # genuinely bandless
    p = _record_main_on_band(life, stack, comp, "")
    try:
        binding = life._binding_for(comp.id, "")
        assert binding is not None
        _write_required_sidecar(life, binding, comp_id=comp.id, band="", label="callsign")
        assert any("callsign applied" in ln for ln in svc._required_post_outcomes(comp.id))
    finally:
        p.terminate(); p.wait()


STATUS = b"STATUS RADIO=READY TXMODE=MANAGED\n"


def _built_daemon(tmp_path):
    d = tmp_path / "src" / "loraham-daemon" / "loraham_daemon"
    d.mkdir(parents=True)
    (d / "loraham_daemon").write_text("#!bin")          # is_built -> True


@pytest.mark.needs_session  # spawns a real process; identity_complete needs sid>0 (skips under sid==0)
def test_daemon_both_fails_when_one_band_never_comes_up(tmp_path, monkeypatch, real_spawn):
    _built_daemon(tmp_path)
    radios_fixture.write(tmp_path)                       # stage L5: r1 (433) answers; r2 (868) never comes up
    # Only 433's radio answers GET STATUS; 868's CONF socket never comes up.
    sys = FakeSystem(unix_replies=radios_fixture.by_radio({"/tmp/loraconf-r1.sock": STATUS})).system
    svc = ControllerService(system=sys, paths=Paths(runtime_root=tmp_path))
    monkeypatch.setattr(type(svc), "_lifecycle",
                        lambda s: _fake_life_factory(real_spawn, s))
    res = svc.start("daemon", apply=True)              # --radio both (default)
    assert not res.ok
    assert any("868 CONF socket never came up" in d for d in res.details)


def test_start_ok_when_daemon_serving_both(tmp_path, monkeypatch, real_spawn):
    _built_daemon(tmp_path)
    sys = FakeSystem(unix_replies={"/tmp/loraconf-r1.sock": STATUS,
                                   "/tmp/loraconf-r2.sock": STATUS}).system
    svc = ControllerService(system=sys, paths=Paths(runtime_root=tmp_path))
    monkeypatch.setattr(type(svc), "_lifecycle",
                        lambda s: _fake_life_factory(real_spawn, s))
    res = svc.start("daemon", apply=True)
    assert res.ok


def test_dependent_not_started_when_daemon_unready(tmp_path):
    # The daemon is not built -> readiness fails -> KISS must be skipped and the
    # overall start must report FAILURE (not a false success).
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    res = svc.start("kiss", apply=True)
    assert not res.ok
    assert any("daemon" in d.lower() and ("not installed" in d.lower()
               or "not built" in d.lower()) for d in res.details)
    assert any("daemon not ready" in d for d in res.details)


def _svc_with_daemon(tmp_path, status):
    from lhpc.core.probes.backends import FakeSystem
    radios_fixture.write(tmp_path)                         # stage L5: the daemon of 433 is r1's
    sys = FakeSystem(unix_replies=radios_fixture.by_radio({"/tmp/loraconf-r1.sock": status})).system
    return ControllerService(system=sys, paths=Paths(runtime_root=tmp_path))


def test_tx_mode_skips_when_already_matching(tmp_path):
    svc = _svc_with_daemon(tmp_path, b"STATUS RADIO=READY TXMODE=DIRECT\n")
    ok, detail = svc._apply_tx_mode("433", "DIRECT")
    assert ok and "already DIRECT" in detail


def test_tx_mode_fails_when_readback_mismatches(tmp_path):
    # Daemon reports MANAGED and never changes -> requesting DIRECT must FAIL (gate),
    # not warn. (Static fake: the SET read-back never shows DIRECT.)
    svc = _svc_with_daemon(tmp_path, b"STATUS RADIO=READY TXMODE=MANAGED\n")
    ok, detail = svc._apply_tx_mode("433", "DIRECT")
    assert not ok and "DIRECT" in detail


def test_tx_mode_succeeds_when_readback_matches(tmp_path):
    from lhpc.core.probes.backends import FakeSystem
    class Stateful:
        def __init__(self): self.mode = b"MANAGED"
        def _maybe_set(self, payload):
            if payload.strip().startswith(b"SET TXMODE="):
                self.mode = payload.split(b"=", 1)[1].strip()
        def request(self, path, payload, timeout, max_bytes):
            self._maybe_set(payload)
            if payload.startswith(b"SET "):
                return b"OK\n"                      # the daemon acks every SET
            return b"STATUS RADIO=READY TXMODE=" + self.mode + b"\n"
        def send(self, path, payload, timeout):
            self._maybe_set(payload)
    sys = FakeSystem().system
    sys.unix = Stateful()
    svc = ControllerService(system=sys, paths=Paths(runtime_root=tmp_path))
    ok, detail = svc._apply_tx_mode("433", "DIRECT")
    assert ok and "confirmed" in detail


def test_cadidle_skips_when_already_matching(tmp_path):
    svc = _svc_with_daemon(tmp_path, b"STATUS RADIO=READY TXMODE=MANAGED CADIDLE=0\n")
    ok, detail = svc._apply_conf_param("433", "CADIDLE", "0")
    assert ok and "already 0ms" in detail


def test_cadidle_fails_when_readback_mismatches(tmp_path):
    # Daemon stuck at CADIDLE=250 -> requesting 0 cannot be confirmed -> (False, ...).
    # Reported but NON-GATING in _ensure_daemon (the start still proceeds).
    svc = _svc_with_daemon(tmp_path, b"STATUS RADIO=READY TXMODE=MANAGED CADIDLE=250\n")
    ok, detail = svc._apply_conf_param("433", "CADIDLE", "0")
    assert not ok and "0" in detail


def test_cadidle_succeeds_when_readback_matches(tmp_path):
    from lhpc.core.probes.backends import FakeSystem
    class Stateful:
        def __init__(self): self.idle = b"250"
        def _maybe_set(self, payload):
            if payload.strip().startswith(b"SET CADIDLE="):
                self.idle = payload.split(b"=", 1)[1].strip()
        def request(self, path, payload, timeout, max_bytes):
            self._maybe_set(payload)
            if payload.startswith(b"SET "):
                return b"OK\n"                      # the daemon acks every SET
            return b"STATUS RADIO=READY TXMODE=MANAGED CADIDLE=" + self.idle + b"\n"
        def send(self, path, payload, timeout):
            self._maybe_set(payload)
    sys = FakeSystem().system
    sys.unix = Stateful()
    svc = ControllerService(system=sys, paths=Paths(runtime_root=tmp_path))
    ok, detail = svc._apply_conf_param("433", "CADIDLE", "0")
    assert ok and "confirmed" in detail


def test_cadidle_numeric_equality_ignores_formatting(tmp_path):
    # Readback "0" must match want "0" (and a non-numeric/absent reading must not).
    from lhpc.core.services import ControllerService as CS
    assert CS._cadidle_eq("0", "0") and CS._cadidle_eq("250", 250)
    assert not CS._cadidle_eq(None, "0") and not CS._cadidle_eq("x", "0")


def test_failed_tx_gating_blocks_dependent(short_tmp_path, set_call):
    # meshcom needs the daemon in MANAGED; a daemon stuck in DIRECT must block it
    # (no false success, no post-start).
    (short_tmp_path / "src" / "loraham-daemon" / "loraham_daemon").mkdir(parents=True)
    (short_tmp_path / "src" / "loraham-daemon" / "loraham_daemon" / "loraham_daemon").write_text("#bin")
    svc = _svc_with_daemon(short_tmp_path, b"STATUS RADIO=READY TXMODE=DIRECT\n")
    set_call(svc)
    res = svc.start("meshcom", apply=True)
    assert not res.ok
    assert any("TXMODE" in d and ("!=" in d or "fail" in d.lower()) for d in res.details)


def _endpoint_comp():
    from lhpc.core.model import Component, ComponentKind, EndpointSpec
    return Component(id="app", name="app", kind=ComponentKind.SERVICE,
                     readiness="endpoint", run_argv=("./app",),
                     endpoints=(EndpointSpec(kind="tcp", address="127.0.0.1:9999", ready=True),
                                EndpointSpec(kind="tcp", address="127.0.0.1:1234", ready=False)))


def test_ready_endpoint_absent_is_unverified(tmp_path):
    from lhpc.core.probes.backends import FakeSystem
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    ok, ev = svc._ready_endpoints_present(_endpoint_comp())
    assert not ok and any("9999: absent" in e for e in ev)


def test_ready_endpoint_present_verifies(tmp_path):
    from lhpc.core.probes.backends import FakeSystem, Listener
    fake = FakeSystem(listeners=[Listener(family="ipv4", ip="127.0.0.1", port=9999, inode=1)])
    svc = ControllerService(system=fake.system, paths=Paths(runtime_root=tmp_path))
    ok, ev = svc._ready_endpoints_present(_endpoint_comp())
    assert ok and any("9999: present" in e for e in ev)


def test_non_ready_endpoint_does_not_gate(tmp_path):
    # Port 1234 is NOT marked ready; its absence must not affect readiness.
    from lhpc.core.model import Component, ComponentKind, EndpointSpec
    from lhpc.core.probes.backends import FakeSystem, Listener
    comp = Component(id="app", name="app", kind=ComponentKind.SERVICE, readiness="endpoint",
                     run_argv=("./app",),
                     endpoints=(EndpointSpec(kind="tcp", address="127.0.0.1:9999", ready=True),
                                EndpointSpec(kind="tcp", address="127.0.0.1:1234", ready=False)))
    fake = FakeSystem(listeners=[Listener(family="ipv4", ip="127.0.0.1", port=9999, inode=1)])
    svc = ControllerService(system=fake.system, paths=Paths(runtime_root=tmp_path))
    ok, _ = svc._ready_endpoints_present(comp)
    assert ok                                  # 1234 absent but not a ready endpoint


def test_interactive_main_start_is_manual_required(tmp_path, set_call):
    # Daemon serving 433 (so the dependent isn't gated) + chat source built+installed.
    src = tmp_path / "src" / "LoRaHAM_Daemon"
    src.mkdir(parents=True)
    (src / "loraham_chat").write_text("#!bin")          # built artifact present
    svc = _svc_with_daemon(tmp_path, b"STATUS RADIO=READY TXMODE=MANAGED\n")
    set_call(svc)
    res = svc.start("chat", apply=True)
    assert not res.ok                                   # LHPC cannot launch the TUI
    assert any("manual_required" in d and "loraham-chat" in d for d in res.details)
    assert "manual start" in res.summary.lower()
    # F-C1: a CLI/SSH operator has no dashboard card, so the result prints the command, on a
    # line of its own that a shell accepts as printed (like voice's terminal variant).
    cmd = svc.manual_start_command(svc.stack("chat").component("loraham-chat"))
    assert "loraham_chat" in cmd
    assert f"    {cmd}" in res.details
    assert _bash_syntax_ok(cmd)


def _bash_syntax_ok(line: str) -> bool:
    """`bash -n`: parse only, never execute."""
    import subprocess
    return subprocess.run(["bash", "-n", "-c", line], capture_output=True).returncode == 0


def test_raw_launch_ok_does_not_decide_top_level_success(tmp_path):
    # The raw launch "succeeds" (fake spawn returns a pid), but readiness=endpoint has
    # no endpoint -> the TYPED result is UNVERIFIED and ActionResult.ok is False.
    # i.e. StartLaunch.ok never overrides the typed CompResult authority.
    (tmp_path / "src" / "loraham-daemon" / "loraham_daemon").mkdir(parents=True)
    (tmp_path / "src" / "loraham-daemon" / "loraham_daemon" / "loraham_daemon").write_text("#bin")
    svc = _svc_with_daemon(tmp_path, b"STATUS RADIO=READY TXMODE=MANAGED\n")
    # kiss is readiness=endpoint (tcp 8001); no endpoint is present in the fake system
    (tmp_path / "src" / "loraham-daemon").mkdir(parents=True, exist_ok=True)
    res = svc.start("kiss", apply=True)
    # whatever the raw launch did, the typed results drive ok
    assert res.ok == all(r.ok and r.verified for r in res.results) if res.results else True
    assert not res.ok or all(r.verified for r in res.results)


def _kiss_with_held_required_post_start(svc, monkeypatch, real_spawn):
    """Give kiss-tnc a REQUIRED post step and HOLD its execution inside the real runner seam.

    Returns (entered, release, seen). `seen["launcher"]` is the rendered required-post launcher
    the runner was actually handed, so a test can prove WHICH identity the post step applied."""
    import dataclasses
    import threading

    from lhpc.core import lifecycle as lifemod
    from lhpc.core.jobs import JobResult, JobState

    real_order = ControllerService._run_order

    def order_with_required_post(self, t, inst=None):
        return [(stack, dataclasses.replace(
            comp, post_steps=({"kind": "exec", "argv": ["true", "--tx-freq", "{param:tx_freq}"],
                              "required": True},))
            if comp.id == "loraham-kiss-tnc" else comp)
            for stack, comp in real_order(self, t, inst)]

    monkeypatch.setattr(ControllerService, "_run_order", order_with_required_post)
    entered, release, seen = threading.Event(), threading.Event(), {}

    def fake_run_job(_runner, *, name, paths, argv, **_k):
        seen["launcher"] = pathlib.Path(argv[-1]).read_text()
        entered.set()                      # we are INSIDE the required post-start execution
        release.wait(30)                   # ...and stay there until the test lets go
        return JobResult(name=name, state=JobState.SUCCEEDED, returncode=0,
                         log_path="", tail=[])

    monkeypatch.setattr(lifemod, "run_job", fake_run_job)
    monkeypatch.setattr(ControllerService, "_lifecycle",
                        lambda svc: _fake_life_factory(real_spawn, svc))
    return entered, release, seen


@pytest.mark.needs_session
def test_a_config_save_during_required_post_start_completes_and_keeps_its_warning(
        tmp_path, monkeypatch, set_call, real_spawn):
    """AUDIT-FOUND, the full causal race — driven through the REAL start, including its
    successful-start cleanup.

    Required post-start runs SYNCHRONOUSLY and can wait minutes for a guest console. It releases
    config stability so a save is not locked out (that lockout was the previous finding). But the
    start then cleared restart-required UNCONDITIONALLY on success, deleting the warning the save
    had just written: saved configuration said B, the post step had applied A, the radio kept
    identifying as A, and nothing told the operator. The marker must survive a launch that never
    applied it."""
    import threading

    svc = _kiss_svc(tmp_path)
    set_call(svc)
    assert svc.save_config("kiss", {"tx_freq": "433.900"}).ok   # value A
    entered, release, seen = _kiss_with_held_required_post_start(svc, monkeypatch, real_spawn)
    # The main IS up once post-start begins — but not before, or the launch would be skipped as
    # already-healthy and never reach post-start at all. Liveness therefore tracks that moment.
    monkeypatch.setattr(ControllerService, "stack_running", lambda self, sid: entered.is_set())
    out = {}

    t = threading.Thread(target=lambda: out.update(res=svc.start("kiss", apply=True)),
                         daemon=True)
    t.start()
    assert entered.wait(30), "required post-start never began executing"
    # B is saved WHILE the post step is still running on A.
    assert svc.save_config_bundle("kiss", values={"tx_freq": "434.500"}).ok
    assert not release.is_set(), "the save must land DURING the post-start, not after it"
    # The save records the divergence WHILE the launch is still running on A. If this ever stops
    # holding, the test below proves nothing — so assert it here rather than infer it.
    assert svc.restart_required("kiss") is not None, "the save did not record the divergence"
    release.set()
    t.join(30)
    assert not t.is_alive(), "start never finished"

    assert out["res"].ok, outcomes(out["res"])
    assert "434.500" not in seen["launcher"]       # the post step applied A...
    assert "433.900" in seen["launcher"]
    assert svc._stored_param_value("kiss", "run", "loraham-kiss-tnc", "tx_freq") == "434.500"
    marker = svc.restart_required("kiss")          # ...so the divergence MUST still be reported
    assert marker is not None, "the mid-launch save's restart-required warning was erased"
    assert "tx_freq" in marker.get("params", {}), marker


@pytest.mark.needs_session
def test_no_config_lock_is_held_while_required_post_start_runs(
        tmp_path, monkeypatch, set_call, real_spawn):
    """The lock property on its own, through the same real start: a required post-start that waits
    minutes must not lock Settings/`lhpc config` out for its whole duration. Concurrent and
    sleep-free — the save must RETURN while the post step is still held."""
    import threading

    from lhpc.core import config as cfgmod

    svc = _kiss_svc(tmp_path)
    set_call(svc, "XX0XXA")
    entered, release, _seen = _kiss_with_held_required_post_start(svc, monkeypatch, real_spawn)
    t = threading.Thread(target=lambda: svc.start("kiss", apply=True), daemon=True)
    t.start()
    assert entered.wait(30), "required post-start never began executing"
    cfgmod.save_operator_config(svc._paths, "XX0XXB")           # a real EXCLUSIVE config write
    assert not release.is_set(), "the save must land DURING the post-start, not after it"
    release.set()
    t.join(30)
    assert not t.is_alive(), "start never finished"
    assert cfgmod.load_config(svc._paths).operator.callsign == "XX0XXB"


@pytest.mark.needs_session
@pytest.mark.slow                   # timed wait (M0: most of its time is a real wait)
def test_the_start_waits_for_real_config_stability_after_post_start(
        tmp_path, monkeypatch, set_call, real_spawn):
    """AUDIT-FOUND: the release used to give up re-acquiring after a timeout and CONTINUE, leaving
    `_cfg_stable_state` claiming a shared guard the process did not hold. The start then ran its
    state-changing success cleanup — restart-marker handling included — while an exclusive writer
    still owned config/.lock. A caller that believes it is inside `_config_stable()` must always
    actually be.

    Deterministic, no sleeps: an exclusive writer OWNS the lock at the moment the post step
    finishes, so the start cannot pass the re-acquire until that writer lets go."""
    import fcntl
    import threading

    from lhpc.core.config import CONFIG_LOCK_TIMEOUT_S

    svc = _kiss_svc(tmp_path)
    set_call(svc, "XX0XXA")
    entered, release, _seen = _kiss_with_held_required_post_start(svc, monkeypatch, real_spawn)
    t = threading.Thread(target=lambda: svc.start("kiss", apply=True), daemon=True)
    t.start()
    assert entered.wait(30), "required post-start never began executing"

    writer = open(svc._paths.under("config", ".lock"), "a+")
    try:
        fcntl.flock(writer, fcntl.LOCK_EX)      # the window is genuinely open: this must succeed
        release.set()                           # the post step finishes while the writer holds it
        # Outlast the timeout the deleted fail-open path used, which is exactly how it went wrong:
        # it gave up waiting and carried on as though stability had returned.
        t.join(CONFIG_LOCK_TIMEOUT_S + 3)
        assert t.is_alive(), "start passed the re-acquire while an exclusive writer held the lock"
    finally:
        fcntl.flock(writer, fcntl.LOCK_UN)
        writer.close()
    t.join(30)
    assert not t.is_alive(), "start never finished once configuration stability was available"


def test_a_required_post_start_component_is_always_last_in_its_run_order(tmp_path):
    """REVIEW-FOUND latent hazard. A REQUIRED post-start releases config stability for its whole
    execution (minutes on MeshCom). Everything IT consumes is frozen first — but a component
    ordered AFTER it would regenerate its config and build its argv from values saved DURING that
    window, so one launch would straddle two configurations.

    Today no manifest does that: the required-post component is last in every stack that has one.
    That is the property the release relies on, so assert it here rather than trust it — a future
    manifest that orders a component after a required post-start fails HERE, at the cause."""
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    checked = []
    for stack in svc.stacks():
        order = svc._run_order(stack.id) or []
        for pos, (_st, comp) in enumerate(order):
            if any(step.get("required") for step in (comp.post_steps or ())):
                checked.append(f"{stack.id}/{comp.id}")
                assert pos == len(order) - 1, (
                    f"{comp.id} has a REQUIRED post-start but is not last in {stack.id}'s run "
                    f"order ({[c.id for _s, c in order]}) — a component after it would read "
                    f"configuration saved during the released window")
    assert checked, "no stack declares a required post-start — this invariant test is vacuous"
