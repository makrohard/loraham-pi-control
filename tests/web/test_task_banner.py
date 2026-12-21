"""The running-task indicator banner (auto-install + HMAC apply), server-authoritative expiry."""

import calendar
import json
import time

import pytest

from lhpc.core import runtime_fs
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService


def _svc(tmp_path):
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    svc.bootstrap(apply=True)
    return svc


def _write_hmac(svc, phase, **extra):
    m = {"run_id": "a" * 32, "sid": "meshcom", "action": "renew", "phase": phase,
         "finished": phase != "running", "steps": [], **extra}
    runtime_fs.atomic_write(svc._paths, svc._paths.under("state", "hmac_apply.json"),
                            json.dumps(m), 0o600)


def _utc(delta_s=0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(calendar.timegm(time.gmtime()) + delta_s))


def test_running_hmac_task_is_yellow_with_href(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    _write_hmac(svc, "running")
    monkeypatch.setattr(ControllerService, "log_running", lambda self, *a, **k: True)
    t = next(t for t in svc.running_tasks() if t["kind"] == "hmac")
    assert t["state"] == "running" and t["href"] == "/stacks/meshcom/hmac/renew" and t["run_id"] == "a" * 32
    assert (t["stack"], t["op"]) == ("meshcom", "HMAC renew")      # UI-REORG s14: a readable marker names its stack


def test_terminal_task_included_only_within_expiry(tmp_path):
    svc = _svc(tmp_path)
    _write_hmac(svc, "done", finished_at=_utc(0))
    assert any(t["state"] == "done" for t in svc.running_tasks())
    _write_hmac(svc, "done", finished_at=_utc(-120))          # finished >60 s ago -> gone
    assert not any(t["kind"] == "hmac" for t in svc.running_tasks())


def test_unsafe_task_is_red_and_never_expires(tmp_path):
    svc = _svc(tmp_path)
    _write_hmac(svc, "unsafe", finished_at="2000-01-01T00:00:00Z", unsafe_scope="session-unverified",
                session_ident={"pid": 1, "starttime": 1, "sid": 1, "pgid": 1})
    t = next(t for t in svc.running_tasks() if t["kind"] == "hmac")
    assert t["state"] == "unsafe"                             # shown despite an ancient timestamp


def test_derived_interrupted_without_timestamp_is_excluded(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    _write_hmac(svc, "running")                              # no finished_at
    monkeypatch.setattr(ControllerService, "log_running", lambda self, *a, **k: False)  # driver gone
    assert not any(t["kind"] == "hmac" for t in svc.running_tasks())   # derived-interrupted, never invented


def test_api_tasks_is_get_safe(tmp_path, web):
    svc = _svc(tmp_path)
    c = web(service_factory=lambda: svc)
    r = c.get("/api/tasks")
    assert r.status_code == 200 and "tasks" in r.get_json()


def test_banner_renders_on_dash_and_stacks(tmp_path, monkeypatch, web):
    svc = _svc(tmp_path)
    _write_hmac(svc, "running")
    monkeypatch.setattr(ControllerService, "log_running", lambda self, *a, **k: True)
    c = web(service_factory=lambda: svc)
    for path in ("/", "/stacks"):
        body = c.get(path).get_data(as_text=True)
        assert 'id="task-banner"' in body and "HMAC renew on meshcom" in body


# ---- detached web build/test/install job projection + red-stays + dismiss/recover ----------------

from lhpc.core import jobresult   # noqa: E402

_JLOG = "build-meshcom-qemu.log"
_JA = "a" * 32


def _job(svc, state, log=_JLOG, attempt=_JA, op="build", target="meshcom-qemu",
         startup_unverified=False, finished_at=None, detail=""):
    """Write a job attempt marker directly in a chosen state (bypassing the child)."""
    d = {"op": op, "target": target, "stack": "meshcom", "log": log, "attempt_id": attempt,
         "state": state, "startup_unverified": startup_unverified, "source_keys": [],
         "started_at": _utc(-5), "finished_at": finished_at or "", "detail": detail}
    if state in ("done", "failed", "unsafe") and not d["finished_at"]:
        d["finished_at"] = _utc(0)
    assert jobresult._write(svc._paths, log, d)


def _only_job(svc):
    return next(t for t in svc.running_tasks() if t["kind"] == "job")


def _manifest_ok(monkeypatch):
    monkeypatch.setattr(ControllerService, "stack_of", lambda self, t: "meshcom" if t else "")


def _live(monkeypatch, alive):
    from lhpc.core import webjob_gate
    monkeypatch.setattr(webjob_gate, "is_live_attempt", lambda paths, log, aid: alive)


def test_job_running_live_is_yellow_with_log_href(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    _manifest_ok(monkeypatch)
    _live(monkeypatch, True)
    _job(svc, "running")
    t = _only_job(svc)
    assert t["state"] == "running" and t["href"] == "/logs/meshcom-qemu?job=" + _JLOG


def test_job_flag_clear_gone_is_incomplete_red(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    _manifest_ok(monkeypatch)
    _live(monkeypatch, False)
    _job(svc, "running", startup_unverified=False)     # flag cleared, child gone
    t = _only_job(svc)
    assert t["state"] == "failed" and "unexpectedly" in t["hint"]


def test_job_startup_unverified_live_vs_gone(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    _manifest_ok(monkeypatch)
    _job(svc, "starting", startup_unverified=True)
    _live(monkeypatch, True)
    assert _only_job(svc)["state"] == "running"         # alive in gate = normal startup
    _live(monkeypatch, False)
    assert _only_job(svc)["state"] == "unsafe"          # gone before gate = orphan


def test_job_done_expires_failed_and_unsafe_stay(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    _manifest_ok(monkeypatch)
    _job(svc, "done", finished_at=_utc(-120))            # done, aged out
    assert not any(t["kind"] == "job" for t in svc.running_tasks())
    _job(svc, "done", finished_at=_utc(0))
    t = _only_job(svc)
    assert t["state"] == "done" and t["hint"] == "Next: Test."
    _job(svc, "failed", finished_at=_utc(-9999))         # failed NEVER expires
    assert _only_job(svc)["state"] == "failed"
    _job(svc, "unsafe", finished_at=_utc(-9999))
    assert _only_job(svc)["state"] == "unsafe"


def test_job_hints_per_op(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    _manifest_ok(monkeypatch)
    for op, hint in (("install", "Next: Build."), ("build", "Next: Test."), ("test", "Ready.")):
        _job(svc, "done", op=op, finished_at=_utc(0))
        assert _only_job(svc)["hint"] == hint
    _job(svc, "failed", op="build")
    assert "lhpc build meshcom-qemu --yes" in _only_job(svc)["hint"]


@pytest.mark.parametrize("binary, hint", [(True, "Next: Start."), (False, "Next: Build.")])
def test_a_finished_install_names_build_only_from_source(tmp_path, monkeypatch, binary, hint):
    svc = _svc(tmp_path)
    _manifest_ok(monkeypatch)
    # Collaborator stub: which channel the stack ended on is the receipt reader's own question.
    monkeypatch.setattr(ControllerService, "on_binary_channel", lambda self, sid: binary)
    _job(svc, "done", op="install", finished_at=_utc(0))
    assert _only_job(svc)["hint"] == hint


def test_a_failed_build_banner_keeps_the_cause_the_retry_and_the_log(tmp_path, monkeypatch):
    """Finding 91: a build stopped by the runaway guard persisted its cause in the job detail,
    but the banner showed only a static sentence; the cause lived on the log page alone."""
    svc = _svc(tmp_path)
    _manifest_ok(monkeypatch)
    _job(svc, "failed", op="build", detail="timed out (runaway guard 3600 s): make -j4")
    hint = _only_job(svc)["hint"]
    assert "runaway guard" in hint
    assert "lhpc build meshcom-qemu --yes" in hint
    assert f"logs/{_JLOG}" in hint


def test_hmac_failed_stays_until_dismissed(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    monkeypatch.setattr(ControllerService, "log_running", lambda self, *a, **k: False)
    _write_hmac(svc, "failed", finished_at=_utc(-9999))   # old, but failed stays now
    assert any(t["kind"] == "hmac" and t["state"] == "failed" for t in svc.running_tasks())
    assert svc.task_dismiss("hmac", "a" * 32)
    assert not any(t["kind"] == "hmac" for t in svc.running_tasks())


def test_job_dismiss_and_recover(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    _manifest_ok(monkeypatch)
    monkeypatch.setattr(ControllerService, "log_running", lambda self, *a, **k: False)
    # failed job -> ✕ dismiss removes the marker (attempt-checked)
    _job(svc, "failed")
    assert not svc.task_dismiss("job", _JLOG, "wrong")   # stale attempt refused
    assert svc.task_dismiss("job", _JLOG, _JA)
    assert jobresult.read_one(svc._paths, _JLOG) is None
    # unsafe job -> the ✕ HIDES it (UX X5/X8): its record stays unsafe and untouched; Recover still rewrites it
    _job(svc, "unsafe")
    assert svc.task_dismiss("job", _JLOG, _JA)
    assert jobresult.read_one(svc._paths, _JLOG)["state"] == "unsafe"
    assert [t for t in svc.running_tasks() if t.get("run_id") == _JLOG] == []
    assert svc.task_dismiss("job", _JLOG, _JA)            # idempotent: hidden after the call (X8)
    assert svc.task_recover("job", _JLOG, _JA)
    assert jobresult.read_one(svc._paths, _JLOG)["state"] == "failed"


def test_running_tasks_is_get_safe_never_cleans_jobs(tmp_path, monkeypatch):
    # The GET path must use active_jobs(cleanup=False)/log_running only — never the mutating active_jobs().
    svc = _svc(tmp_path)
    _manifest_ok(monkeypatch)
    called = []
    real = ControllerService.active_jobs

    def spy(self, cleanup=True):
        called.append(cleanup)
        return real(self, cleanup=cleanup)
    monkeypatch.setattr(ControllerService, "active_jobs", spy)
    svc.running_tasks()
    assert called.count(True) == 0                        # never the mutating (cleanup=True) variant


def test_spawn_web_job_blocked_by_auto_install_gate(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    monkeypatch.setattr(ControllerService, "_auto_install_gate", lambda self: "an auto-install run is already in progress")
    log, admission, reason = svc.spawn_web_job("build", "meshcom")
    assert log is None and admission == "blocked" and "blocked" in reason and "auto-install" in reason


def test_malformed_auto_install_status_is_surfaced_as_unsafe(tmp_path, monkeypatch):
    # A malformed/unreadable auto-install marker (top-level unsafe:True) must appear as a
    # recovery-required task with a bounded reason — NOT be silently hidden.
    svc = _svc(tmp_path)
    monkeypatch.setattr(ControllerService, "auto_install_status",
                        lambda self: {"unsafe": True, "reason": "marker JSON unreadable"})
    monkeypatch.setattr(ControllerService, "hmac_apply_status", lambda self: None)
    t = next(t for t in svc.running_tasks() if t["kind"] == "auto-install")
    assert t["state"] == "unsafe" and "unreadable" in t["hint"]


def test_malformed_hmac_status_is_surfaced_as_unsafe(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    monkeypatch.setattr(ControllerService, "auto_install_status", lambda self: None)
    monkeypatch.setattr(ControllerService, "hmac_apply_status",
                        lambda self: {"unsafe": True, "reason": "schema mismatch",
                                      "sid": "meshcom", "action": "enable"})
    t = next(t for t in svc.running_tasks() if t["kind"] == "hmac")
    assert t["state"] == "unsafe" and "schema mismatch" in t["hint"]
    assert "stack" not in t                                          # UI-REORG s14: an unsafe marker: banner only


def test_a_finished_banner_dated_in_the_future_does_not_stay_forever(tmp_path, monkeypatch):
    # THE flashed-image case. A Pi has no RTC and the image ships an auto-install marker stamped at
    # BUILD time, so a fresh box wakes with its clock at the base-image date — weeks BEFORE that
    # marker. The expiry test was `age >= 60`, which a negative age never satisfies, so the green
    # "finished" pin stayed up permanently; on a Lite box serving its own AP there is no route to
    # NTP, so it never cleared at all. Measured on hardware: clock 2026-06-18, marker 2026-08-07.
    svc = _svc(tmp_path)
    monkeypatch.setattr(ControllerService, "auto_install_status",
                        lambda self: {"run_id": "b" * 32, "state": "completed",
                                      "finished_at": _utc(4_000_000)})       # ~46 days ahead
    assert not any(t["kind"] == "auto-install" for t in svc.running_tasks())

    # ...and the same for the other terminal kinds that share the window.
    _write_hmac(svc, "done", finished_at=_utc(4_000_000))
    assert not any(t["kind"] == "hmac" for t in svc.running_tasks())


def test_benign_clock_skew_still_shows_a_just_finished_banner(tmp_path):
    # The window is symmetric, not a hard "never in the future": a couple of seconds of skew
    # between writing the marker and reading it must not hide a genuinely fresh result.
    svc = _svc(tmp_path)
    _write_hmac(svc, "done", finished_at=_utc(5))
    t = next(t for t in svc.running_tasks() if t["kind"] == "hmac")
    assert t["state"] == "done" and t["finished_ago_s"] == 0     # clamped, never negative


def test_job_items_carry_op_and_stack_and_start_hints_are_the_summary(tmp_path):
    from lhpc.core import jobresult
    svc = _svc(tmp_path)
    a = "d" * 32
    assert jobresult.reserve(svc._paths, "web-start-meshcom.log", a, "start", "meshcom", "meshcom", [])
    assert jobresult.mark_gate_passed(svc._paths, "web-start-meshcom.log", a)
    assert jobresult.mark_running(svc._paths, "web-start-meshcom.log", a)
    assert jobresult.terminalize(svc._paths, "web-start-meshcom.log", a, "done",
                                 detail="Run applied for 'meshcom'. the node boots in ~1 min")
    t = next(t for t in svc.running_tasks() if t["kind"] == "job")
    assert t["op"] == "start" and t["stack"] == "meshcom" and t["label"] == "start meshcom"
    assert (t["target"], t["log"]) == ("meshcom", "web-start-meshcom.log")   # UI-REORG s14: mark + body line fields
    assert t["state"] == "done" and t["hint"] == "Run applied for 'meshcom'. the node boots in ~1 min"
    assert t["href"] == "/logs/meshcom?job=web-start-meshcom.log"
    # a build job keeps its fixed hint (never the detail)
    b = "e" * 32
    assert jobresult.reserve(svc._paths, "build-meshcom-qemu.log", b, "build", "meshcom-qemu", "meshcom", [])
    assert jobresult.terminalize(svc._paths, "build-meshcom-qemu.log", b, "done", detail="ignored")
    tb = next(t for t in svc.running_tasks() if t["run_id"] == "build-meshcom-qemu.log")
    assert tb["hint"] == "Next: Test." and tb["op"] == "build"


def test_only_a_finished_start_or_restart_is_closable(tmp_path, monkeypatch):
    _manifest_ok(monkeypatch)
    svc = _svc(tmp_path)
    want = {}
    for op in ("start", "restart", "build"):
        for state in ("failed", "done", "unsafe"):
            _job(svc, state, log=f"{op}-{state}.log", op=op)
            want[f"{op}-{state}.log"] = state == "done" and op != "build"
    assert {t["run_id"]: t["closable"] for t in svc.running_tasks() if t["kind"] == "job"} == want


@pytest.mark.parametrize("op", ["start", "restart"])
@pytest.mark.parametrize("state, colour, cross, after_a_minute", [
    ("running", "taskitem-running", False, True),          # yellow, no ✕
    ("failed", "taskitem-failed", True, True),             # red, stays until closed
    ("done", "taskitem-done", True, False)])               # green, gone after a minute or when closed
def test_a_starts_banner_is_yellow_running_red_failed_and_green_finished(tmp_path, monkeypatch, web, op, state, colour, cross,
                                                                         after_a_minute):
    from htmlq import parse
    _manifest_ok(monkeypatch)
    _live(monkeypatch, True)
    svc = _svc(tmp_path)

    def shown():
        doc = parse(web(service_factory=lambda: svc).get("/").get_data(as_text=True))
        return [(r["class"].split()[-1], not doc.within(r).find("span", class_="dismiss")[0].has_attr("hidden"))
                for r in doc.within(doc.by_id("task-banner")).find("div", class_="taskitem")]
    _job(svc, state, op=op)
    assert shown() == [(colour, cross)]
    assert svc.task_dismiss("job", _JLOG, _JA) is cross and shown() == ([] if cross else [(colour, cross)])
    _job(svc, state, op=op, finished_at=_utc(-61))
    assert shown() == ([(colour, cross)] if after_a_minute else [])


def test_a_finished_start_is_dismissed_and_a_running_one_or_a_finished_build_is_not(tmp_path, monkeypatch):
    _manifest_ok(monkeypatch)
    _live(monkeypatch, True)
    svc = _svc(tmp_path)
    for op, state, taken in (("start", "done", True), ("restart", "done", True), ("start", "running", False), ("build", "done", False)):
        _job(svc, state, op=op)
        assert svc.task_dismiss("job", _JLOG, _JA) is taken, (op, state)
        assert (jobresult.read_one(svc._paths, _JLOG) is None) is taken, (op, state)


def test_only_a_start_not_admitted_yet_says_that_it_is_not_confirmed(tmp_path, monkeypatch):
    _manifest_ok(monkeypatch)
    _live(monkeypatch, True)
    svc = _svc(tmp_path)
    hints = {}
    for op in ("start", "restart", "build"):
        for state in ("starting", "running"):
            _job(svc, state, op=op, startup_unverified=state == "starting")
            hints[op, state] = _only_job(svc).get("hint")
    assert hints == {("start", "starting"): "not confirmed running yet", ("restart", "starting"): "not confirmed running yet",
                     ("start", "running"): None, ("restart", "running"): None, ("build", "starting"): None, ("build", "running"): None}
    _live(monkeypatch, False)                                        # its child died before it was admitted
    _job(svc, "starting", op="start")
    assert _only_job(svc)["state"] == "failed"


def test_job_items_expose_the_admitted_flag_for_the_reload_decision(tmp_path):
    # a FAILED start/restart that was admitted may have mutated lifecycle state, so the
    # Apps page must refresh for it; a failed non-admitted one changed nothing. The banner feed
    # carries the marker's own `admitted` flag — no new state.
    from lhpc.core import jobresult
    svc = _svc(tmp_path)
    a, b = "f" * 32, "a" * 32
    assert jobresult.reserve(svc._paths, "web-start-chat.log", a, "start", "chat", "chat", [])
    assert jobresult.terminalize(svc._paths, "web-start-chat.log", a, "failed", detail="refused")
    assert jobresult.reserve(svc._paths, "web-restart-kiss.log", b, "restart", "kiss", "kiss", [])
    assert jobresult.mark_gate_passed(svc._paths, "web-restart-kiss.log", b)
    assert jobresult.mark_running(svc._paths, "web-restart-kiss.log", b)
    assert jobresult.terminalize(svc._paths, "web-restart-kiss.log", b, "failed", detail="start leg failed")
    items = {t["run_id"]: t for t in svc.running_tasks() if t["kind"] == "job"}
    assert items["web-start-chat.log"]["admitted"] is False
    assert items["web-restart-kiss.log"]["admitted"] is True


@pytest.mark.parametrize("state, after", [("failed", []), ("unsafe", ["unsafe"])])
def test_a_successful_cli_build_supersedes_a_failed_console_build(tmp_path, state, after):
    """A console build of a component that FAILED stays on the banner until something replaces
    it; a later successful CLI build of the same component does: the failed job leaves the
    banner. An unsafe one (termination never verified) stays — the build proves nothing about
    that process."""
    from lhpc.core.probes.backends import CommandResult
    step = ("gcc", "clients/chat/lorachat_ncurses_113.c", "-o", "loraham_chat", "-lncurses",
            "-lpthread")
    svc = ControllerService(system=FakeSystem(commands={step: CommandResult(0, "", "")}).system,
                            paths=Paths(runtime_root=tmp_path))
    assert svc.bootstrap(apply=True).ok
    (tmp_path / "src" / "LoRaHAM_Daemon").mkdir(parents=True)
    _job(svc, state, log="build-loraham-chat.log", target="loraham-chat")
    jobs = lambda: [t["state"] for t in svc.running_tasks()
                    if t["kind"] == "job" and t["run_id"] == "build-loraham-chat.log"]
    assert jobs() == [state]
    assert svc.build("chat", apply=True).ok
    assert jobs() == after

