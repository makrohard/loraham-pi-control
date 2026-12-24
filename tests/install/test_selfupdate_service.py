"""The one-click updater behind the web console's Update button.

The console cannot update the process that serves it, so it writes a request marker and a
separate helper claims it — no `systemctl` anywhere on the path, which is what makes the design
escape-proof. Everything here is about that handover: exclusive claim, crash recovery from a
half-finished run, and the repair of a legacy or drop-in-shadowed unit before any of it runs.
"""
from __future__ import annotations

import os

import gitrepo
from htmlq import parse
from selfupdate_fakes import WEB_INACTIVE, frozen_budget
import pytest
from lhpc.core import reslock
from lhpc.core import selfupdate
from lhpc.core import updater_units
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import CommandResult
from remedy_contract import IDENTITY_CAUSES, NOTHING_TO_RUN



# --- last_apply envelope field (one-click web update outcome) ----------------------------------

def test_record_last_apply_merges_and_survives_refresh(env):
    selfupdate.refresh_cache(env["sys"], env["paths"])
    selfupdate.record_last_apply_strict(env["paths"], ok=True, summary="Update applied.", now=7)
    v = selfupdate.status_view(env["paths"])
    assert v["last_apply"] == {"ok": True, "summary": "Update applied.", "finished_at": 7}
    # a later refresh (check/apply) CARRIES the outcome forward, like identity
    selfupdate.refresh_cache(env["sys"], env["paths"])
    assert selfupdate.status_view(env["paths"])["last_apply"]["summary"] == "Update applied."
    # and the other envelope fields survived the merge
    assert selfupdate.status_view(env["paths"])["available"] is True


def test_record_last_apply_without_prior_cache(tmp_path):
    p = Paths(runtime_root=tmp_path)
    (tmp_path / "state").mkdir()
    selfupdate.record_last_apply_strict(p, ok=False, summary="x" * 9000, now=1)   # bounded
    v = selfupdate.status_view(p)
    assert v["last_apply"]["ok"] is False and len(v["last_apply"]["summary"]) <= 512


def test_last_apply_malformed_is_rejected_safely(tmp_path):
    import json
    p = Paths(runtime_root=tmp_path)
    (tmp_path / "state").mkdir()
    # wrong-typed last_apply invalidates the WHOLE envelope (schema discipline) -> grey view
    (tmp_path / "state" / "selfupdate.json").write_text(
        json.dumps({"schema_version": 1, "local": {"is_git": True},
                    "last_apply": {"ok": "yes"}}))
    v = selfupdate.status_view(p)
    assert v["last_apply"] is None and v["available"] is False


# --- one-click updater: marker trigger + de-systemctl'd run-service (escape-proof design) -------

_WEB_INACTIVE = WEB_INACTIVE


def _seed_available(tmp_path, **identity):
    import json
    env = {"schema_version": 1, "local": {"is_git": True, "head": "a", "head_short": "a",
                                          "branch": "main"},
           "upstream": {"ok": True, "upstream_version": "9.9", "upstream_head": "b",
                        "upstream_head_short": "b"}, "checked_at": 1}
    if identity:
        env["identity"] = identity
    (tmp_path / "state").mkdir(parents=True, exist_ok=True)
    (tmp_path / "state" / "selfupdate.json").write_text(json.dumps(env))


def test_trigger_writes_exclusive_request_no_systemctl(tmp_path, monkeypatch, op_svc):
    svc, fake = op_svc(units=True, invocation=True)
    _seed_available(tmp_path, ok=True, status="ok", reason="ok", checked_at=1)
    r = svc.self_update_trigger(overwrite=False)
    assert r.ok and r.data["mode"] == "normal"
    assert (tmp_path / "state" / "selfupdate.request").read_text().strip() == "normal"
    # NO systemctl was ever called by the trigger
    assert not any(c and c[0] == "systemctl" for c in fake.calls)
    # a SECOND trigger while pending is refused (exclusive admission)
    r2 = svc.self_update_trigger(overwrite=True)
    assert not r2.ok and r2.data.get("already_pending")


def test_trigger_overwrite_payload(tmp_path, monkeypatch, op_svc):
    svc, fake = op_svc(units=True, invocation=True)
    _seed_available(tmp_path, ok=True, status="ok", reason="ok", checked_at=1)
    assert svc.self_update_trigger(overwrite=True).data["mode"] == "overwrite"
    assert (tmp_path / "state" / "selfupdate.request").read_text().strip() == "overwrite"


def test_trigger_refuses_foreground_process(tmp_path, monkeypatch, op_svc):
    svc, fake = op_svc(units=True, invocation=False)
    _seed_available(tmp_path, ok=True, status="ok", reason="ok", checked_at=1)
    r = svc.self_update_trigger()
    assert not r.ok and r.data.get("not_managed")
    assert not (tmp_path / "state" / "selfupdate.request").exists()


@pytest.mark.parametrize(("holder", "says"), [("auto-install", "auto-install running since"),
                                              ("web-job", "task is starting right now")])
def test_trigger_names_the_auto_install_that_blocks_it(tmp_path, monkeypatch, op_svc, holder, says):
    """The `web-job` case is a control: a job only just being started is not named."""
    svc, _fake = op_svc(units=True, invocation=True)
    monkeypatch.setattr(type(svc), "_SELF_LOCK_WAIT_S", 0.0)
    _seed_available(tmp_path, ok=True, status="ok", reason="ok", checked_at=1)
    with reslock.operation_lock(svc._paths, svc.ADMISSION_KEY, holder):
        r = svc.self_update_trigger()
    assert not r.ok and r.data.get("contended") and says in r.summary, r
    assert not (tmp_path / "state" / "selfupdate.request").exists()


def test_trigger_refuses_when_integration_not_ok(tmp_path, monkeypatch, op_svc):
    svc, fake = op_svc(units=True, invocation=True)
    _seed_available(tmp_path, ok=True, status="ok", reason="ok", checked_at=1)
    (svc._user_unit_dir() / "lhpc-web.service").write_text("[Service]\nExecStart=/usr/bin/other\n")
    r = svc.self_update_trigger()
    assert not r.ok and r.data.get("integration") == "incomplete"   # a foreign ExecStart: not canonical, still fixable


def test_trigger_refuses_unsafe_identity(tmp_path, monkeypatch, op_svc):
    svc, fake = op_svc(units=True, invocation=True)
    _seed_available(tmp_path, ok=False, status="unsafe", reason="bad", checked_at=1)
    assert svc.self_update_trigger().data.get("identity_unsafe")
    assert not (tmp_path / "state" / "selfupdate.request").exists()


def test_trigger_preflight_passes_or_refuses_without_a_request_marker(tmp_path, monkeypatch, op_svc):
    """`queue=False` is the console's preflight before its "Restarting" page (C18): the two ok paths
    (trigger, repair-and-trigger) and three refusals (a request already pending, an unsafe identity,
    a foreground console) write no request marker — the marker is written after the response was
    closed."""
    req = tmp_path / "state" / "selfupdate.request"
    svc, fake = op_svc(units=True, invocation=True)
    _seed_available(tmp_path, ok=True, status="ok", reason="ok", checked_at=1)
    r = svc.self_update_trigger(overwrite=True, queue=False)
    assert r.ok and r.data == {"preflight": True, "mode": "overwrite"} and not req.exists()
    r = svc.self_update_repair_and_trigger(overwrite=False, queue=False)
    assert r.ok and r.data["preflight"] and not req.exists()
    _write_request(tmp_path, "normal")                               # a request already pending
    r = svc.self_update_trigger(queue=False)
    assert not r.ok and r.data.get("already_pending") and req.read_text() == "normal\n"
    req.unlink()
    _seed_available(tmp_path, ok=False, status="unsafe", reason="bad", checked_at=1)
    r = svc.self_update_trigger(queue=False)
    assert r.data.get("identity_unsafe") and not req.exists()
    assert r.next_commands or any("nothing to run here" in d for d in r.details), r
    svc, fake = op_svc(units=True, invocation=False)                 # a foreground console
    assert svc.self_update_trigger(queue=False).data.get("not_managed") and not req.exists()


def _write_request(tmp_path, mode="normal"):
    (tmp_path / "state").mkdir(parents=True, exist_ok=True)
    (tmp_path / "state" / "selfupdate.request").write_text(mode + "\n")


def test_run_service_claims_applies_records_no_systemctl(tmp_path, monkeypatch, op_svc):
    from lhpc.core.services import ActionResult, ControllerService
    svc, fake = op_svc(units=True, invocation=True)
    _write_request(tmp_path, "normal")
    order = []
    monkeypatch.setattr(ControllerService, "self_update_apply",
                        lambda self, *, force=False, stop_console=None: (order.append(force),
                                                      ActionResult(True, "Already up to date.",
                                                                   data={"already": True}))[1])
    res = svc.self_update_run_service()
    assert res.ok and order == [False]
    # request claimed + in-flight released; NO systemctl anywhere
    assert not (tmp_path / "state" / "selfupdate.request").exists()
    assert not (tmp_path / "state" / "selfupdate.inflight").exists()
    assert not any("systemctl" in " ".join(c) for c in fake.calls)
    assert selfupdate.status_view(svc._paths)["last_apply"]["ok"] is True


def test_run_service_overwrite_mode_from_request(tmp_path, monkeypatch, op_svc):
    from lhpc.core.services import ActionResult, ControllerService
    svc, fake = op_svc(units=True, invocation=True)
    _write_request(tmp_path, "overwrite")
    seen = {}
    monkeypatch.setattr(ControllerService, "self_update_apply",
                        lambda self, *, force=False, stop_console=None: (seen.__setitem__("f", force),
                                                      ActionResult(True, "ok", data={"already": True}))[1])
    assert svc.self_update_run_service().ok
    assert seen["f"] is True


def test_run_service_noop_without_request(tmp_path, monkeypatch, op_svc):
    svc, fake = op_svc(units=True, invocation=True)
    res = svc.self_update_run_service()
    assert res.ok and res.data.get("noop")


@pytest.mark.parametrize(("update_gate", "refusal"), [("no_checkout", "unavailable"),
                                                      ("unsafe_identity", "identity_unsafe"),
                                                      ("active_job", "blocked_by_jobs")])
def test_restart_skips_the_update_only_gates_that_refuse_an_update(tmp_path, monkeypatch, op_svc, update_gate,
                                                                   refusal):
    """Restart console changes no code: with no git checkout, an unsafe identity or a running job the
    update is refused while `restart` queues; a second request and a foreground console are refused,
    and the trigger never calls systemctl."""
    from lhpc.core.services import ControllerService
    req = tmp_path / "state" / "selfupdate.request"
    svc, fake = op_svc(units=True, invocation=True)
    (tmp_path / "state").mkdir(parents=True, exist_ok=True)
    if update_gate == "unsafe_identity":
        _seed_available(tmp_path, ok=False, status="unsafe", reason="bad", checked_at=1)
    elif update_gate == "active_job":
        _seed_available(tmp_path, ok=True, status="ok", reason="ok", checked_at=1)
        monkeypatch.setattr(ControllerService, "active_jobs", lambda self, *a, **k: [{"id": "build"}])
    upd = svc.self_update_trigger()
    assert not upd.ok and upd.data.get(refusal) is True and not req.exists(), upd
    assert svc.self_update_trigger(restart=True, queue=False).ok and not req.exists()   # preflight
    r = svc.self_update_trigger(restart=True)
    assert r.ok and r.data["mode"] == "restart" and req.read_text() == "restart\n"
    again = svc.self_update_trigger(restart=True)
    assert not again.ok and again.data.get("already_pending") and "about to restart" in again.summary
    assert not any(c and c[0] == "systemctl" for c in fake.calls)
    req.unlink()
    fg, _fake = op_svc(units=True, invocation=False)
    assert not fg.console_restart_supported()
    r = fg.self_update_trigger(restart=True)
    assert not r.ok and r.data.get("not_managed") and not req.exists()


def test_run_service_restart_mode_applies_nothing_and_records_nothing(tmp_path, monkeypatch, op_svc):
    """A `restart` request: the helper claims and releases it, never applies, and leaves the update
    outcome record byte for byte (the unit's OnSuccess= starts the console again)."""
    from lhpc.core.services import ControllerService
    svc, fake = op_svc(units=True, invocation=True)
    _write_request(tmp_path, "restart")
    selfupdate.record_last_apply_strict(svc._paths, ok=True, summary="Update applied.", now=7)
    record = (tmp_path / "state" / "selfupdate.json").read_bytes()

    def _no_apply(self, **_kw):
        raise AssertionError("a restart must not apply an update")
    monkeypatch.setattr(ControllerService, "self_update_apply", _no_apply)
    res = svc.self_update_run_service()
    assert res.ok and res.data.get("restart"), res
    assert not (tmp_path / "state" / "selfupdate.request").exists()
    assert not (tmp_path / "state" / "selfupdate.inflight").exists()
    assert (tmp_path / "state" / "selfupdate.json").read_bytes() == record


def test_run_service_restart_unlink_failure_leaves_a_recoverable_in_flight_record(tmp_path, monkeypatch,
                                                                                   op_svc):
    """The restart branch runs after the identity record is written and proven: a failed release leaves an
    in-flight record recovery recognises, never one it calls malformed."""
    from lhpc.core import runtime_fs
    svc, fake = op_svc(units=True, invocation=True)
    _write_request(tmp_path, "restart")
    real_unlink = runtime_fs.unlink

    def _unlink(paths, path, *a, **k):
        if path.name == "selfupdate.inflight":
            raise OSError("read-only")
        return real_unlink(paths, path, *a, **k)
    monkeypatch.setattr(runtime_fs, "unlink", _unlink)
    res = svc.self_update_run_service()
    assert not res.ok and res.data.get("cleanup_failed"), res
    assert svc.classify_request() == "in_flight"




@pytest.mark.parametrize("exit_path", ["unreadable_request", "ownership_unproven", "cleanup_failed", "released",
                                       "recover_request", "boot_restore"])
def test_a_restart_never_rewrites_the_last_update_outcome(tmp_path, monkeypatch, op_svc, exit_path):
    """Every way a `restart` request leaves the helper or its recovery keeps `state/selfupdate.json` byte for
    byte (a restart is no update): an unreadable claimed request and an unproven owner keep their evidence for
    recovery; recovery of a stopped restart helper (the command or boot restore) clears it without a record."""
    from lhpc.core import runtime_fs, service_selfupdate
    from lhpc.core.services import ControllerService
    svc, fake = op_svc(units=True, invocation=True)
    _write_request(tmp_path, "restart")
    selfupdate.record_last_apply_strict(svc._paths, ok=True, summary="Update applied.", now=7)
    record = (tmp_path / "state" / "selfupdate.json").read_bytes()
    inflight = tmp_path / "state" / "selfupdate.inflight"
    if exit_path == "unreadable_request":
        def _unreadable(paths, path, *a, **k):
            raise OSError(5, "Input/output error")
        monkeypatch.setattr(runtime_fs, "read_text_regular", _unreadable)
        res = svc.self_update_run_service()
        assert not res.ok and res.data.get("read_failed") and inflight.read_text() == "restart\n", res
    elif exit_path == "ownership_unproven":
        monkeypatch.setattr(ControllerService, "_helper_owns_inflight", lambda self: False)
        res = svc.self_update_run_service()
        assert not res.ok and res.data.get("ownership_unproven") and svc.classify_request() == "in_flight", res
    elif exit_path == "released":
        res = svc.self_update_run_service()
        assert res.ok and res.data.get("restart") and not inflight.exists(), res
    else:
        real_unlink = runtime_fs.unlink

        def _unlink(paths, path, *a, **k):
            if path.name == "selfupdate.inflight":
                raise OSError("read-only")
            return real_unlink(paths, path, *a, **k)
        monkeypatch.setattr(runtime_fs, "unlink", _unlink)
        assert svc.self_update_run_service().data.get("cleanup_failed")
        monkeypatch.setattr(runtime_fs, "unlink", real_unlink)
        if exit_path != "cleanup_failed":
            live = svc.self_update_recover_request()        # the recorded helper (this test) still runs
            assert not live.ok and live.data.get("state") == "running" and inflight.exists(), live
            assert (tmp_path / "state" / "selfupdate.json").read_bytes() == record
            # the helper is its own process on a box; here it is this test, so its end is stubbed
            monkeypatch.setattr(service_selfupdate, "_proc_ceased", lambda pid, start: True)
            res = svc.self_update_recover_request() if exit_path == "recover_request" else svc.boot_restore_run()
            assert res.ok and not inflight.exists(), res
    assert (tmp_path / "state" / "selfupdate.json").read_bytes() == record

def test_run_service_malformed_request_is_recovery(tmp_path, monkeypatch, op_svc):
    svc, fake = op_svc(units=True, invocation=True)
    _write_request(tmp_path, "wat")
    res = svc.self_update_run_service()
    assert not res.ok and res.data.get("malformed")
    assert (tmp_path / "state" / "selfupdate.inflight").exists()   # retained for recovery
    assert selfupdate.status_view(svc._paths)["last_apply"]["ok"] is False


def test_run_service_waits_for_the_lock_only_within_the_helpers_budget(tmp_path, monkeypatch, op_svc):
    """With the budget spent and the console holding its SHARED lock, the helper refuses at once with the
    lock message: no 0.5 s retry of its 30 s lock wait runs past the budget (systemd would stop it first)."""
    import time
    svc, fake = op_svc(units=True, invocation=True)
    _write_request(tmp_path, "normal")
    frozen_budget(monkeypatch, 0.0)
    slept = []
    monkeypatch.setattr(time, "sleep", lambda s: slept.append(s) or (_ for _ in ()).throw(RuntimeError("slept")))
    with selfupdate.controller_runtime_lock(svc._paths, exclusive=False):
        res = svc.self_update_run_service()
    assert not res.ok and res.data.get("web_running") and slept == [], (res, slept)
    assert "did not release the controller-runtime lock" in res.summary


def _owed_rerender(paths):
    """A deployed proxy config and a pending re-render: the update's last step will run it."""
    from lhpc.core import proxy_rerender, runtime_fs, webserver
    (paths.runtime_root / "config" / "nginx").mkdir(parents=True, exist_ok=True)
    runtime_fs.atomic_write(paths, paths.under(*webserver.NGINX_CONF), "server {}\n")
    assert proxy_rerender.mark(paths) == ""


def _subprocess_spy(monkeypatch):
    """The verifier and the re-render are fresh interpreters (real `subprocess.run`, not the injected System):
    the spy records each one's argv tail and timeout, and executes nothing."""
    import subprocess
    seen = []
    monkeypatch.setattr(subprocess, "run", lambda argv, *a, timeout=None, **k: (
        seen.append((" ".join(str(x) for x in argv[1:4]), timeout)), subprocess.CompletedProcess(argv, 0, "ok\n", ""))[1])
    return seen


def test_a_late_helper_runs_the_steps_after_the_venv_sync_only_within_its_budget(tmp_path, monkeypatch, op_svc):
    """With 7 s of the helper's budget left after the venv sync, the unit verifier and the proxy re-render get those
    7 s, not their own 60 s and 120 s: a late helper still records its message inside the unit's TimeoutStartSec."""
    svc, fake, pip = _advancing_svc(tmp_path, monkeypatch, op_svc)
    _owed_rerender(svc._paths)
    seen = _subprocess_spy(monkeypatch)
    frozen_budget(monkeypatch, 7.0)
    svc.self_update_run_service()
    steps = {step: t for step, t in seen}
    assert steps.get("-m lhpc.core.updater_units verify-set") == 7.0, seen
    assert steps.get("-m lhpc _webserver-rerender") == 7.0, seen


def test_a_spent_budget_starts_neither_the_verifier_nor_the_rerender(tmp_path, monkeypatch, op_svc):
    """Spent: neither fresh interpreter starts, the units read as unverified and the re-render stays owed, each
    with its cause."""
    from lhpc.core import proxy_rerender
    from lhpc.core.services import ControllerService
    svc, fake = op_svc(units=True, invocation=True)
    _owed_rerender(svc._paths)
    monkeypatch.setattr(ControllerService, "updater_integration", lambda self: {"request": "in_flight"})
    seen = _subprocess_spy(monkeypatch)
    frozen_budget(monkeypatch, 0.0)
    ok_units, why_units = svc._refresh_units_post_update()     # the private IS the seam: what it starts
    ok_proxy, why_proxy = proxy_rerender.after_update(svc._paths)
    assert seen == [] and not ok_units and not ok_proxy, (seen, why_units, why_proxy)
    assert "time budget is spent" in why_units and "ran out of time" in proxy_rerender.pending(svc._paths)


def _advancing_svc(tmp_path, monkeypatch, op_svc):
    """A managed updater whose apply REALLY advances (so the venv sync runs); returns
    (svc, fake, pip argv) — the pip row is the fixture's succeeding one until a test changes it."""
    from lhpc.core.services import ActionResult, ControllerService
    svc, fake = op_svc(units=True, invocation=True)
    monkeypatch.setattr(ControllerService, "self_update_apply",
                        lambda self, *, force=False, stop_console=None: ActionResult(True, "Update applied.",
                                                                  data={"already": False}))
    pip = next(k for k in fake.commands if k[1:4] == ("-m", "pip", "install"))
    _write_request(tmp_path, "normal")
    return svc, fake, pip


def test_run_service_syncs_the_venv_after_a_real_advance(tmp_path, monkeypatch, op_svc):
    svc, fake, pip = _advancing_svc(tmp_path, monkeypatch, op_svc)
    assert svc.self_update_run_service().ok
    assert list(pip) in fake.calls
    assert selfupdate.status_view(svc._paths)["last_apply"]["ok"] is True


def test_run_service_times_the_venv_sync(tmp_path, monkeypatch, op_svc, capsys):
    """`[selfupdate] pip sync <n> s` on stderr, which the unit appends to its log: the
    slow-target budget's L4 quantity. Also when the sync fails."""
    import re
    svc, fake, pip = _advancing_svc(tmp_path, monkeypatch, op_svc)
    fake.commands[pip] = CommandResult(returncode=1, stdout="", stderr="boom")
    r = svc.self_update_run_service()
    assert not r.ok and r.data["venv_sync_failed"]
    err = capsys.readouterr().err
    assert len(re.findall(r"^\[selfupdate\] pip sync \d+\.\d s$", err, re.M)) == 1, err


def test_run_service_venv_sync_failure_fails_the_update(tmp_path, monkeypatch, op_svc):
    # pip FAILS -> the whole update is reported FAILED and recorded red
    svc, fake, pip = _advancing_svc(tmp_path, monkeypatch, op_svc)
    fake.commands[pip] = CommandResult(returncode=1, stdout="", stderr="boom")
    res = svc.self_update_run_service()
    assert not res.ok and res.data.get("venv_sync_failed")
    assert selfupdate.status_view(svc._paths)["last_apply"]["ok"] is False


def test_run_service_record_failure_retains_inflight(tmp_path, monkeypatch, op_svc):
    """If the STRICT last-apply write does not persist, the in-flight marker is retained
    (one-click blocked until recovery) — never deleted on an unrecorded outcome."""
    from lhpc.core import selfupdate as _su
    from lhpc.core.services import ActionResult, ControllerService
    svc, fake = op_svc(units=True, invocation=True)
    _write_request(tmp_path, "normal")
    monkeypatch.setattr(ControllerService, "self_update_apply",
                        lambda self, *, force=False, stop_console=None: ActionResult(True, "ok", data={"already": True}))
    monkeypatch.setattr(_su, "record_last_apply_strict", lambda *a, **k: False)   # durable write fails
    res = svc.self_update_run_service()
    assert not res.ok and res.data.get("record_failed")
    assert (tmp_path / "state" / "selfupdate.inflight").exists()   # retained -> recovery required


def test_run_service_refuses_preexisting_inflight_preserving_both(tmp_path, monkeypatch, op_svc):
    """A request appearing while an in-flight record already exists must NOT clobber the
    in-flight evidence — the helper fails closed (recovery_required) and preserves both files."""
    from lhpc.core.services import ControllerService
    applied = []
    monkeypatch.setattr(ControllerService, "self_update_apply",
                        lambda self, *, force=False, stop_console=None: applied.append(1))
    svc, fake = op_svc(units=True, invocation=True)
    (tmp_path / "state" / "selfupdate.inflight").write_text('{"mode":"normal","pid":4242,"start_time":7}')
    _write_request(tmp_path, "overwrite")
    res = svc.self_update_run_service()
    assert not res.ok and res.data.get("recovery_required") and not applied
    assert (tmp_path / "state" / "selfupdate.request").read_text() == "overwrite\n"   # preserved
    assert (tmp_path / "state" / "selfupdate.inflight").read_text() == \
        '{"mode":"normal","pid":4242,"start_time":7}'                                 # NOT clobbered


def test_run_service_inflight_only_is_noop(tmp_path, monkeypatch, op_svc):
    """In-flight present but no request -> nothing to claim -> no-op, in-flight untouched."""
    svc, fake = op_svc(units=True, invocation=True)
    (tmp_path / "state" / "selfupdate.inflight").write_text('{"mode":"normal","pid":1,"start_time":1}')
    res = svc.self_update_run_service()
    assert res.ok and res.data.get("noop")
    assert (tmp_path / "state" / "selfupdate.inflight").exists()


def test_run_service_concurrent_claim_admits_one(tmp_path, monkeypatch, op_svc):
    """Two claims against ONE request admit exactly one; the loser fails closed, evidence intact."""
    from lhpc.core.services import ActionResult, ControllerService
    monkeypatch.setattr(ControllerService, "self_update_apply",
                        lambda self, *, force=False, stop_console=None: ActionResult(True, "ok", data={"already": True}))
    svc, fake = op_svc(units=True, invocation=True)
    _write_request(tmp_path, "normal")
    r1 = svc.self_update_run_service()                 # claims + runs, releases inflight
    r2 = svc.self_update_run_service()                 # nothing left to claim
    winners = [r for r in (r1, r2) if r.ok and not r.data.get("noop")]
    noops = [r for r in (r1, r2) if r.data.get("noop") or r.data.get("recovery_required")]
    assert len(winners) == 1 and len(noops) == 1


def test_run_service_final_unlink_failure_retains_evidence(tmp_path, monkeypatch, op_svc):
    """A failed FINAL in-flight unlink -> incomplete/cleanup_failed, evidence retained."""
    from lhpc.core import runtime_fs
    from lhpc.core.services import ActionResult, ControllerService
    svc, fake = op_svc(units=True, invocation=True)
    _write_request(tmp_path, "normal")
    monkeypatch.setattr(ControllerService, "self_update_apply",
                        lambda self, *, force=False, stop_console=None: ActionResult(True, "ok", data={"already": True}))
    # Fail ONLY the final in-flight unlink (its intent) — NOT the admission flock-owner unlink that the
    # helper's task-admission release now also performs through runtime_fs.unlink.
    _real_unlink = runtime_fs.unlink
    def _fail_inflight(paths, path, *a, **k):
        if str(path).endswith("selfupdate.inflight"):
            raise OSError("busy")
        return _real_unlink(paths, path, *a, **k)
    monkeypatch.setattr(runtime_fs, "unlink", _fail_inflight)
    res = svc.self_update_run_service()
    assert not res.ok and res.data.get("cleanup_failed")
    assert (tmp_path / "state" / "selfupdate.inflight").exists()   # retained
    # but the outcome WAS recorded durably before the unlink attempt
    assert selfupdate.status_view(svc._paths)["last_apply"] is not None


def test_recover_strict_record_failure_keeps_inflight(tmp_path, monkeypatch, op_svc):
    """Recovery must NOT clear the in-flight evidence if it cannot durably record the incomplete
    outcome."""
    import json
    from lhpc.core import selfupdate as _su
    svc, fake = op_svc(units=True, invocation=True)
    (tmp_path / "state" / "selfupdate.inflight").write_text(
        json.dumps({"mode": "normal", "pid": 999999, "start_time": 1}))   # dead helper
    monkeypatch.setattr(_su, "record_last_apply_strict", lambda *a, **k: False)
    res = svc.self_update_recover_request()
    assert not res.ok and res.data.get("record_failed")
    assert (tmp_path / "state" / "selfupdate.inflight").exists()   # NOT silently cleared


# --- request classification + recovery -------------------------------------------------------

def test_classify_and_recover_pending(tmp_path, monkeypatch, op_svc):
    svc, fake = op_svc(units=True, invocation=True)
    _write_request(tmp_path, "normal")
    assert svc.classify_request() == "pending"
    r = svc.self_update_recover_request()
    assert r.ok and r.data["cleared"] == "pending"
    assert svc.classify_request() == "absent"


def test_recover_inflight_requires_dead_helper(tmp_path, monkeypatch, op_svc):
    import json
    import os
    from lhpc.core.services import _proc_start_time
    svc, fake = op_svc(units=True, invocation=True)
    # in-flight owned by a LIVE process (this test) -> recovery refuses
    me = os.getpid()
    (tmp_path / "state" / "selfupdate.inflight").write_text(
        json.dumps({"mode": "normal", "pid": me, "start_time": _proc_start_time(me)}))
    assert svc.classify_request() == "in_flight"
    assert not svc.self_update_recover_request().ok               # helper still alive
    # a DEAD process identity -> recovery clears + records incomplete
    (tmp_path / "state" / "selfupdate.inflight").write_text(
        json.dumps({"mode": "normal", "pid": 999999, "start_time": 1}))
    r = svc.self_update_recover_request()
    assert r.ok and r.data["cleared"] == "in_flight"
    assert selfupdate.status_view(svc._paths)["last_apply"]["ok"] is False


@pytest.mark.parametrize("stale_guard", [False, True])
def test_recovery_from_the_web_leaves_a_waiting_request_alone(tmp_path, op_svc, stale_guard, dead_pid):
    """Only the command line drops a request nobody has claimed yet."""
    import json
    svc, _fake = op_svc(units=True, invocation=True)
    _write_request(tmp_path, "normal")
    guard = tmp_path / ".lhpc-uninstalling"
    if stale_guard:
        guard.write_text(json.dumps({"pid": dead_pid, "start_time": 1}))
    r = svc.self_update_recover_request(keep_pending=True)
    assert r.ok and "cleared" not in r.data and svc.classify_request() == "pending"
    assert not guard.exists()
    assert svc.self_update_recover_request().data["cleared"] == "pending"
    assert svc.classify_request() == "absent"


@pytest.mark.parametrize("mode", ["normal", "restart"])
def test_recovery_keeps_the_record_of_an_update_started_since_its_check(tmp_path, monkeypatch, op_svc, dead_pid,
                                                                        mode):
    """The helper is proven stopped, then another recovery clears its record and a new update is claimed."""
    import json
    from lhpc.core import service_selfupdate
    svc, _fake = op_svc(units=True, invocation=True)
    inflight = tmp_path / "state" / "selfupdate.inflight"
    inflight.write_text(json.dumps({"mode": mode, "pid": dead_pid, "start_time": 1}))
    started_since = json.dumps({"mode": "normal", "pid": os.getpid(), "start_time": 2})
    real = service_selfupdate._proc_ceased

    def then_a_new_update_starts(pid, start_time):
        ceased = real(pid, start_time)
        inflight.write_text(started_since)
        return ceased
    monkeypatch.setattr(service_selfupdate, "_proc_ceased", then_a_new_update_starts)
    r = svc.self_update_recover_request()
    assert not r.ok and "cleared" not in r.data
    assert inflight.read_text() == started_since


@pytest.mark.parametrize("mode", ["normal", "restart"])
def test_recovery_removes_no_record_while_task_admission_is_held(tmp_path, op_svc, dead_pid, mode):
    """An update or a console restart is queued and claimed under that lock."""
    import json
    svc, _fake = op_svc(units=True, invocation=True)
    svc._SELF_LOCK_WAIT_S = 0.0
    inflight = tmp_path / "state" / "selfupdate.inflight"
    inflight.write_text(json.dumps({"mode": mode, "pid": dead_pid, "start_time": 1}))
    with reslock.operation_lock(svc._paths, svc.ADMISSION_KEY, "start", "chat"):
        r = svc.self_update_recover_request()
    assert not r.ok and "unexpectedly" not in r.summary and inflight.exists()
    assert svc.self_update_recover_request().data["cleared"] == "in_flight"


def test_classify_malformed_inflight(tmp_path, monkeypatch, op_svc):
    svc, fake = op_svc(units=True, invocation=True)
    (tmp_path / "state" / "selfupdate.inflight").write_text("{ not json")
    assert svc.classify_request() == "malformed"
    assert not svc.self_update_recover_request().ok               # never auto-cleared


def test_integration_recovery_required_when_inflight(tmp_path, monkeypatch, op_svc):
    import json
    import os
    from lhpc.core.services import _proc_start_time
    svc, fake = op_svc(units=True, invocation=True)
    me = os.getpid()
    (tmp_path / "state" / "selfupdate.inflight").write_text(
        json.dumps({"mode": "normal", "pid": me, "start_time": _proc_start_time(me)}))
    assert svc.updater_integration()["status"] == "recovery_required"


# --- repair refuses to run while an active drop-in shadows the unit ---------------------------

def _repair_svc(tmp_path, op_svc, systemctl_ok_rows, show_for):
    """A repair-ready temp deployment: canonical unit dir + a checkout/.git, every integration
    step answering rc 0 (a test overrides the one it wants to fail), with the `systemctl show`
    responses supplied by `show_for(kind, want) -> stdout`. Returns (svc, fake)."""
    svc, fake = op_svc(systemctl_ok_rows, units=True, invocation=True)
    (tmp_path / "src" / "loraham-pi-control" / ".git").mkdir(parents=True)   # self-hosted checkout
    ud = svc._user_unit_dir()
    for kind in updater_units.ALL_UNITS:
        argv = ("systemctl", "--user", "show", "-p", "FragmentPath", "-p", "DropInPaths", kind)
        fake.commands[argv] = CommandResult(returncode=0, stdout=show_for(kind, str(ud / kind)),
                                            stderr="")
    return svc, fake


def test_repair_success_with_no_dropins(tmp_path, op_svc, systemctl_ok_rows):
    svc, fake = _repair_svc(tmp_path, op_svc, systemctl_ok_rows,
                      lambda k, want: f"FragmentPath={want}\nDropInPaths=\n")
    res = svc.self_update_repair_integration()
    assert res.ok, res.summary
    assert (tmp_path / ".lhpc-root").exists()                     # marker written on success
    assert any("enable" in c for c in fake.calls) and any("restart" in c for c in fake.calls)
    # repair arms boot restore on migrated deployments (install.sh does it for fresh ones)
    assert ["systemctl", "--user", "enable", "lhpc-boot-restore.service"] in fake.calls


def test_repair_boot_restore_enable_failure_is_hard(tmp_path, op_svc, systemctl_ok_rows):
    # A deployment whose boot unit cannot be armed is NOT a successful repair — silently
    # reporting success would leave "restore after reboot" quietly dead on this box.
    svc, fake = _repair_svc(tmp_path, op_svc, systemctl_ok_rows,
                            lambda k, want: f"FragmentPath={want}\nDropInPaths=\n")
    fake.commands[("systemctl", "--user", "enable", updater_units.BOOT_RESTORE_UNIT)] = \
        CommandResult(returncode=1, stdout="", stderr="nope")
    res = svc.self_update_repair_integration()
    assert not res.ok and res.data.get("boot_restore_enable_failed") is True


def test_repair_refuses_active_dropin(tmp_path, op_svc, systemctl_ok_rows):
    svc, fake = _repair_svc(tmp_path, op_svc, systemctl_ok_rows,
                      lambda k, want: f"FragmentPath={want}\n"
                      + ("DropInPaths=/etc/systemd/user/lhpc-web.service.d/x.conf\n"
                         if k == "lhpc-web.service" else "DropInPaths=\n"))
    res = svc.self_update_repair_integration()
    assert not res.ok and res.data.get("dropin") == "lhpc-web.service"
    assert not (tmp_path / ".lhpc-root").exists()                 # NO marker after refusal
    assert not any("enable" in c or "restart" in c for c in fake.calls)   # no enable/restart


def test_repair_refuses_wrong_fragment(tmp_path, op_svc, systemctl_ok_rows):
    svc, fake = _repair_svc(tmp_path, op_svc, systemctl_ok_rows,
                      lambda k, want: "FragmentPath=/some/other/place.service\nDropInPaths=\n")
    res = svc.self_update_repair_integration()
    assert not res.ok and res.data.get("shadowed")
    assert not (tmp_path / ".lhpc-root").exists()
    assert not any("enable" in c or "restart" in c for c in fake.calls)


# --- when the repair clears `units-stale` -----------------------------------------------------

_RELOAD = ("systemctl", "--user", "daemon-reload")
_FAILED = CommandResult(1, "", "Failed to connect to bus")


def _verdicts(svc):
    return set(svc.updater_integration()["per_unit"].values())


def test_a_failed_reload_keeps_units_stale_until_a_repair_finishes(unit_box):
    """The unit files are written before the reload, so the files alone are no proof of a repair."""
    svc, fake, _ud = unit_box({_RELOAD: _FAILED})
    res = svc.self_update_repair_integration(restart=False)
    assert not res.ok and res.data.get("daemon_reload_failed") and "login shell" in res.summary
    assert _verdicts(svc) == {"ok"} and svc.units_stale()
    fake.commands[_RELOAD] = CommandResult(0, "", "")
    assert svc.self_update_repair_integration(restart=False).ok
    assert svc.self_update_incomplete() == ("", "")


def test_without_systemd_the_installed_files_finish_the_repair(unit_box):
    """WSL without systemd, a container: nothing can be loaded or enabled, and the state could never be cleared."""
    svc, fake, _ud = unit_box({_RELOAD: _FAILED})
    fake.paths.discard("/run/systemd/system")
    res = svc.self_update_repair_integration(restart=False)
    assert res.ok and res.data.get("not_loaded"), res.summary
    assert "systemd does not run here" in res.summary and "--repair-integration" in res.summary
    assert _verdicts(svc) == {"ok"} and svc.self_update_incomplete() == ("", "")
    assert not any("enable" in c for c in fake.calls)


def test_a_repair_cut_at_its_enables_is_not_finished_by_files_that_are_right(unit_box):
    """A watcher was not enabled; the next repair runs where the user's systemd cannot be reached."""
    watcher = ("systemctl", "--user", "enable", "--now", updater_units.PATH_UNIT)
    svc, fake, _ud = unit_box({watcher: _FAILED})
    res = svc.self_update_repair_integration(restart=False)
    assert not res.ok and res.data.get("path_watcher_failed")
    fake.commands[_RELOAD] = _FAILED
    assert not svc.self_update_repair_integration(restart=False).ok
    assert _verdicts(svc) == {"ok"} and svc.units_stale()


def test_a_unit_file_changed_after_the_write_fails_the_repair(unit_box):
    svc, fake, ud = unit_box()
    real_run = fake.run

    def run(argv, timeout, cwd=None, env=None):
        if tuple(argv) == _RELOAD:
            (ud / updater_units.HELPER_UNIT).write_text("[Service]\nExecStart=/usr/bin/true\n")
        return real_run(argv, timeout, cwd, env)
    fake.run = run
    res = svc.self_update_repair_integration(restart=False)
    assert not res.ok and res.data.get("not_canonical") == updater_units.HELPER_UNIT
    assert svc.units_stale() and not any("enable" in c for c in fake.calls)


# --- the hidden command a finished update starts in the new checkout ---------------------------

@pytest.fixture
def units_repair(unit_box, monkeypatch, capsys):
    """`units_repair(svc, *args) -> (exit code, output lines)`: `lhpc _units-repair` on that box."""
    def run(svc, *args):
        from lhpc.adapters.cli import main as cli
        root = str(svc._paths.runtime_root)

        def same_box(*, paths):
            assert str(paths.runtime_root) == root
            return svc
        with monkeypatch.context() as m:
            m.setattr(cli, "ControllerService", lambda *a, **k: same_box(**k) if k else svc)
            code = cli.main(["_units-repair", "--root", root, *args])
        return code, capsys.readouterr().out.splitlines()
    return run


@pytest.mark.parametrize("record", ["", '{"state": "venv-unsynced", "detail": "x"}', "{cut off"],
                         ids=["none", "venv", "unreadable"])
def test_the_hidden_repair_installs_the_units_only_while_units_stale_is_recorded(unit_box, units_repair, record):
    """Another record on disk is not units-stale either: the command leaves it and the units as they are; one it
    cannot read is not finished (exit 1)."""
    svc, fake, ud = unit_box()
    code, out = units_repair(svc)
    assert code == 0 and len(out) == 1, out
    assert _verdicts(svc) == {"ok"} and svc.self_update_incomplete() == ("", "")
    assert out[0].endswith(" units-stale is cleared — no command is needed for it."), out
    assert not any(c[:3] == ["systemctl", "--user", "restart"] for c in fake.calls)
    if record:
        svc._incomplete_path().write_text(record)
    (ud / updater_units.HELPER_UNIT).unlink()
    units, records = _unit_bytes(ud), _records(svc)
    del fake.calls[:]
    code, out = units_repair(svc)
    assert (code, "not finished" in out[0]) == ((1, True) if record == "{cut off" else (0, False)), out
    assert _unit_bytes(ud) == units and _records(svc) == records and not fake.calls


def test_the_hidden_repair_names_a_failed_repair_in_one_line(unit_box, units_repair):
    svc, _fake, _ud = unit_box({_RELOAD: _FAILED})
    code, out = units_repair(svc)
    assert code == 1 and len(out) == 1 and "daemon-reload failed" in out[0], out
    assert "units-stale is cleared" not in out[0] and svc.units_stale()


def test_the_hidden_repair_names_units_it_cannot_write(unit_box, units_repair, monkeypatch):
    """A full disk or a read-only unit folder is an OSError the repair itself does not catch."""
    svc, fake, _ud = unit_box()
    import tempfile

    def full(*_a, **_k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(tempfile, "mkstemp", full)
    code, out = units_repair(svc)
    assert code == 1 and len(out) == 1 and "No space left on device" in out[0], out
    assert svc.units_stale() and not fake.calls


# --- an update whose release changes the unit files -------------------------------------------

_STAND_IN = """#!/bin/sh
printf '%s\\n' "$*" >> '{log}'
case "$*" in
  "--user is-active --quiet lhpc-web.service") exit 3 ;;
  "--user show -p FragmentPath "*) for kind; do :; done; printf 'FragmentPath=%s\\nDropInPaths=\\n' '{units}/'"$kind" ;;
esac
"""


def test_an_update_from_the_shell_installs_the_units_of_the_release_it_brought(env, monkeypatch, tmp_path, capsys):
    """The running code holds the templates of the release before; only a new process has the new ones. The real
    command, and real processes for the check and the repair; `systemctl` and `loginctl` are stand-ins on PATH."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    from lhpc.adapters.cli.main import main
    from lhpc.core.probes import backends
    U = updater_units
    root = str(env["paths"].runtime_root)
    units, log, tools = Path(os.environ["HOME"]) / ".config/systemd/user", tmp_path / "systemctl.log", tmp_path / "tools"
    for folder in (units, tools, Path(U.deployment_paths(root)[1]) / ".git"):
        folder.mkdir(parents=True)
    for name in ("systemctl", "loginctl"):
        (tools / name).write_text(_STAND_IN.format(log=log, units=units))
        (tools / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    monkeypatch.setitem(backends._FIXED_ENV, "PATH", f"{tools}:{backends._FIXED_ENV['PATH']}")   # the command runner's own
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", root)
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    monkeypatch.setattr(selfupdate, "venv_sync", lambda *a, **k: CommandResult(0, "", ""))
    new = {kind: U.render(kind, *U.deployment_paths(root)) for kind in U.ALL_UNITS}
    for kind in U.ALL_UNITS:                                  # the release before: the same units, one comment less
        monkeypatch.setitem(U._TEMPLATES, kind, U._TEMPLATES[kind].split("\n", 1)[1])
        (units / kind).write_text(U.render(kind, *U.deployment_paths(root)))
    started, real_run, after = [], subprocess.run, []

    def run(argv, *a, **k):
        started.append(([str(x) for x in argv], k.get("pass_fds", ())))
        done = real_run(argv, *a, **k)
        if "_units-repair" in started[-1][0]:                 # the update still holds admission after its child
            after.append((_admission_free(env["paths"]),
                          (reslock.read_owner(env["paths"], "controller-task-admission") or {}).get("operation")))
        return done
    monkeypatch.setattr(subprocess, "run", run)
    gitrepo.upstream_commit(env["up"])
    assert main(["self-update", "--apply", "--yes"]) == 0, capsys.readouterr().out
    assert {kind: (units / kind).read_text() for kind in U.ALL_UNITS} == new
    repairs = [(a, fds) for a, fds in started if "_units-repair" in a]   # under the update's admission, inherited
    assert len(repairs) == 1 and len(repairs[0][1]) == 1, repairs
    assert repairs[0][0] == [sys.executable, "-m", "lhpc", "_units-repair", "--root", root,
                             "--lock-fd", str(repairs[0][1][0])], repairs
    assert after == [(False, "self-update-operator")]
    assert "systemd units installed again" in capsys.readouterr().out
    assert not (env["paths"].runtime_root / "state" / "selfupdate.incomplete").exists()
    calls = log.read_text().splitlines()
    assert calls[0] == "--user is-active --quiet lhpc-web.service", calls      # the shell's update itself asks the stand-in
    assert "--user daemon-reload" in calls and not [c for c in calls if " restart " in c]


@pytest.fixture
def updated_box(unit_box, units_repair, tmp_path, monkeypatch):
    """`updated_box(route, *, over=None, check=None, repair=None) -> (svc, fake, unit_dir, update, repairs)`: a box on
    which `update()` finds a new release and a synced venv, by `route` ("shell" or "button"). Nothing is recorded; the
    nginx unit is missing (the update did not bring it yet), the others are right. The two processes of the new checkout run here: the check judges the unit folder, the repair is
    the hidden command; `check` / `repair` replace one by a result or an exception, and `repairs` gets the recorded
    state at each start of the repair."""
    import subprocess

    from lhpc.core.service_base import ActionResult
    from lhpc.core.services import ControllerService

    def build(route, *, over=None, check=None, repair=None):
        svc, fake, ud = unit_box({**WEB_INACTIVE, **(over or {})}, invocation=(route == "button"))
        svc._incomplete_path().unlink()
        root = str(svc._paths.runtime_root)
        updater_units.write_set(ud, root)
        (ud / updater_units.NGINX_UNIT).unlink()
        repairs = []

        def run(argv, *_a, **_k):
            argv = [str(x) for x in argv]
            if "verify-set" in argv:
                answer = check or subprocess.CompletedProcess(argv, int(_verdicts(svc) != {"ok"}), "", "")
            else:
                assert argv[1:4] == ["-m", "lhpc", "_units-repair"], argv
                repairs.append(svc.self_update_incomplete()[0])
                answer = repair
            if isinstance(answer, BaseException):
                raise answer
            if answer is None:
                code, out = units_repair(svc)
                answer = subprocess.CompletedProcess(argv, code, "\n".join(out), "")
            return answer
        monkeypatch.setattr(subprocess, "run", run)
        monkeypatch.setattr(ControllerService, "self_update_apply", lambda self, *, force=False, stop_console=None:
                            ActionResult(True, "Update applied.", data={"already": False}))

        def update():
            if route == "shell":
                return svc.self_update_apply_operator()
            _write_request(tmp_path, "normal")
            return svc.self_update_run_service()
        return svc, fake, ud, update, repairs
    return build


_REPAIR = "lhpc self-update --repair-integration"


def test_an_install_without_the_service_gets_no_units_from_an_update(updated_box):
    """`install.sh --no-service` leaves the units to the operator's own command: an update refreshes units, it does not
    add them, nor enable the console."""
    svc, fake, ud, update, repairs = updated_box("shell")
    for unit in ud.iterdir():
        unit.unlink()
    res = update()
    assert res.ok and repairs == [] and not list(ud.iterdir()), res.summary
    assert not [c for c in fake.calls if "enable" in c] and svc.self_update_incomplete() == ("", "")


@pytest.mark.parametrize("before", ["", "units-stale", "venv-unsynced"])
@pytest.mark.parametrize("right", [False, True], ids=["files old", "files right"])
def test_units_stale_stands_while_the_shells_repair_runs_and_is_gone_after_it(updated_box, before, right):
    """A crash in the repair leaves the state. Right files do not end an earlier one: a reload may be missing."""
    svc, _fake, ud, update, repairs = updated_box("shell")
    if right:
        updater_units.write_set(ud, str(svc._paths.runtime_root))
    if before:
        assert svc._incomplete_mark(before, "earlier") == ""
    res = update()
    assert res.ok and res.data["units_refreshed"] is True, res.summary
    assert repairs == ([] if right and not before else ["units-stale"])
    assert _verdicts(svc) == {"ok"} and svc.self_update_incomplete() == ("", "")


def test_the_button_ends_units_stale_and_never_starts_the_repair_itself(updated_box):
    """Its helper cannot write units; `units-stale` stays until a repair ran, also when the files are right."""
    svc, _fake, ud, update, repairs = updated_box("button")
    for _run in range(2):
        res = update()
        assert not res.ok and res.next_commands == [_REPAIR] and svc.units_stale()
        updater_units.write_set(ud, str(svc._paths.runtime_root))
    assert repairs == []


def test_an_update_repeats_a_repair_whose_reload_failed(updated_box):
    svc, fake, _ud, update, repairs = updated_box("shell", over={_RELOAD: _FAILED})
    res = update()
    assert not res.ok and "login shell" in res.summary and res.next_commands == [_REPAIR]
    assert _verdicts(svc) == {"ok"} and svc.units_stale()
    fake.commands[_RELOAD] = CommandResult(0, "", "")
    assert update().ok and len(repairs) == 2
    assert svc.self_update_incomplete() == ("", "")


_TIMEOUT = __import__("subprocess").TimeoutExpired(["x"], 60)


# ---- nginx's pre-start starts the unit repair while units-stale is recorded ---------------------------------------

def _repair_start(unit_box, monkeypatch, answer=None, *, bus=True):
    """(svc, probes, runs): a box with units-stale recorded; `probes` gets each bus probe's timeout, `runs` each
    command with its timeout, answered by `answer` (a result or an exception; default: systemd-run started it)."""
    svc, _fake, _ud = unit_box()
    probes, runs = [], []

    def run(argv, timeout, cwd=None, env=None):
        if [str(a) for a in argv[:3]] == ["systemctl", "--user", "show"]:      # the bus probe
            probes.append(timeout)
            return CommandResult(0 if bus else 1, "Version=257\n" if bus else "", "")
        runs.append(([str(a) for a in argv], timeout))
        if isinstance(answer, BaseException):
            raise answer
        return answer or CommandResult(0, "", "Running as unit: lhpc-unit-repair-start.service\n")
    monkeypatch.setattr(svc._system.runner, "run", run)
    return svc, probes, runs


def _properties(argv):
    sep = argv.index("--")
    flags = argv[5:sep]
    assert flags[0::2] == ["-p"] * (len(flags) // 2), flags
    return flags[1::2], argv[sep + 1:]


def test_units_stale_starts_the_unit_repair_as_a_transient_unit_from_its_render(unit_box, monkeypatch):
    svc, probes, runs = _repair_start(unit_box, monkeypatch)
    root, home = str(svc._paths.runtime_root), os.path.expanduser("~")
    assert svc.self_update_start_repair() == "unit repair: started as lhpc-unit-repair-start"
    [(argv, timeout)] = runs
    assert argv[:5] == ["systemd-run", "--user", "--no-block", "--collect", "--unit=lhpc-unit-repair-start"]
    assert timeout == 10.0 and probes == [5.0]
    props, command = _properties(argv)
    assert command == [f"{root}/venv/lhpc/bin/lhpc", "_units-repair", "--root", root]
    assert "After=lhpc-boot-restore.service" in props                   # never beside a boot restore that starts
    assert f"ReadWritePaths={root} /tmp {home}/.config/systemd/user" in props
    assert not [p for p in props if "%" in p or p.startswith("ExecStart=")]


def test_the_transient_unit_takes_a_changed_property_of_the_repair_units_render(unit_box, monkeypatch):
    svc, _probes, runs = _repair_start(unit_box, monkeypatch)
    tmpl = updater_units._TEMPLATES[updater_units.UNIT_REPAIR_UNIT]
    monkeypatch.setitem(updater_units._TEMPLATES, updater_units.UNIT_REPAIR_UNIT,
                        tmpl.replace("TimeoutStartSec=120", "TimeoutStartSec=77"))
    svc.self_update_start_repair()
    props, _command = _properties(runs[0][0])
    assert "TimeoutStartSec=77" in props and "TimeoutStartSec=120" not in props


@pytest.mark.parametrize("state, bus, why", [("", True, "units-stale is not recorded"),
                                             ("venv-unsynced", True, "units-stale is not recorded"),
                                             ("recovery-required", True, "units-stale is not recorded"),
                                             ("units-stale", False, "the user's systemd cannot be reached")])
def test_without_units_stale_or_the_bus_no_repair_is_started(unit_box, monkeypatch, state, bus, why):
    svc, probes, runs = _repair_start(unit_box, monkeypatch, bus=bus)
    if state != "units-stale":
        svc._incomplete_path().unlink()
        assert not state or svc._incomplete_mark(state, "earlier") == ""
    assert svc.self_update_start_repair() == f"unit repair: not started: {why}"
    assert runs == [] and probes == ([] if state != "units-stale" else [5.0])


@pytest.mark.parametrize("answer, line", [
    (CommandResult(1, "", "Unit lhpc-unit-repair-start.service already exists.\n"),
     "unit repair: not started: systemd-run exited 1: Unit lhpc-unit-repair-start.service already exists."),
    (CommandResult(-9, "", "", timed_out=True), "unit repair: start submitted, not confirmed:"),
    (OSError("no systemd-run"), "unit repair: not started: OSError: no systemd-run"),
])
def test_a_failed_or_unanswered_start_is_one_line_and_never_raises(unit_box, monkeypatch, answer, line):
    svc, _probes, _runs = _repair_start(unit_box, monkeypatch, answer)
    got = svc.self_update_start_repair()
    assert got.startswith(line), got
    assert svc.units_stale()                                             # the record stays for the next start


def test_the_shells_repair_is_given_two_minutes(updated_box, monkeypatch):
    """A repair that hangs (a stuck `systemctl`) must not hold the update: the process gets 120 s."""
    import subprocess
    svc, _fake, _ud, update, repairs = updated_box("shell")
    given, run = [], subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda argv, *a, **k: (
        given.append(k.get("timeout")) if "_units-repair" in [str(x) for x in argv] else None) or run(argv, *a, **k))
    assert update().ok and repairs == ["units-stale"] and given == [120]


@pytest.mark.parametrize("repair, says", [
    (CommandResult(1, "unit repair: not finished: No space left on device\n", ""), "No space left"),
    (_TIMEOUT, "did not finish"), (OSError(8, "Exec format error"), "could not run"),
    (CommandResult(2, "", "lhpc: error: argument command: invalid choice: '_units-repair'\n"), "invalid choice"),
    (CommandResult(0, "unit repair: systemd units installed again\n", ""), "still reads units-stale")],
    ids=["cannot write", "times out", "does not start", "unknown command", "done, but the record stays"])
def test_a_failed_repair_leaves_units_stale_with_its_cause_and_the_command(updated_box, repair, says):
    svc, _fake, _ud, update, _repairs = updated_box("shell", repair=repair)
    res = update()
    assert not res.ok and says in res.summary and res.next_commands == [_REPAIR], res.summary
    assert says in svc.units_stale()


def test_a_repair_that_cannot_read_the_record_is_no_success(updated_box, monkeypatch):
    """The update wrote units-stale; its repair cannot read it back: not finished, nothing written, the record kept."""
    import errno
    import subprocess

    from lhpc.core import runtime_fs
    svc, _fake, ud, update, _repairs = updated_box("shell")
    run, read, seen = subprocess.run, runtime_fs.read_text_regular, []

    def child_cannot_read(argv, *a, **k):
        if "_units-repair" not in [str(x) for x in argv]:
            return run(argv, *a, **k)
        seen.extend([svc.self_update_incomplete()[0], _unit_bytes(ud)])

        def eio(paths, path, **kw):
            if path == svc._incomplete_path():
                raise OSError(errno.EIO, "Input/output error")
            return read(paths, path, **kw)
        with monkeypatch.context() as m:
            m.setattr(runtime_fs, "read_text_regular", eio)
            done = run(argv, *a, **k)
        seen.append(done.returncode)
        return done
    monkeypatch.setattr(subprocess, "run", child_cannot_read)
    res = update()
    assert seen[0] == "units-stale" and seen[2] == 1 and _unit_bytes(ud) == seen[1], seen
    assert not res.ok and "not finished" in res.summary and res.next_commands == [_REPAIR], res.summary
    assert svc.self_update_incomplete()[0] == "units-stale"


@pytest.mark.parametrize("check", [_TIMEOUT, CommandResult(1, "", "Traceback")], ids=["timed out", "crashed"])
def test_a_check_without_an_answer_leads_to_the_repair(updated_box, check):
    svc, _fake, _ud, update, repairs = updated_box("shell", check=check)
    assert update().ok and repairs == ["units-stale"] and _verdicts(svc) == {"ok"}


@pytest.mark.parametrize("check", [_TIMEOUT, CommandResult(1, "", "Traceback")], ids=["timed out", "crashed"])
def test_a_check_without_an_answer_leaves_the_button_units_stale(updated_box, check):
    svc, _fake, _ud, update, repairs = updated_box("button", check=check)
    assert not update().ok and svc.units_stale() and repairs == []


def test_boot_restore_is_judged_on_every_verdict_of_the_check(updated_box):
    """The web unit sorts last in the check's list: with several units wrong it stood past the shown text's cut, and a
    unit not named counts as ok, so a foreign web unit read "boot restore runs"."""
    u = updater_units
    wrong = {k: u.COMPATIBLE for k in u.ALL_UNITS if k not in (u.WEB_UNIT, u.UNIT_REPAIR_UNIT)}
    line = "; ".join(f"{k}: {v}" for k, v in sorted({**wrong, u.WEB_UNIT: u.FOREIGN}.items()))
    svc, _fake, _ud, update, _repairs = updated_box("button", check=CommandResult(1, line + "\n", ""))
    res = update()
    assert not res.ok and _SKIPPED in res.summary and _RUNS not in res.summary, res.summary


@pytest.mark.parametrize("beside", ["alone", "missing", "changed"])
def test_the_refresh_replaces_another_releases_units(updated_box, beside):
    """They read `compatible`, alone or beside a missing or changed unit of this deployment: ours either way. The
    update command refuses to start on them, so the refresh (the private IS the seam) meets them only when they
    came during the update."""
    U = updater_units
    svc, _fake, ud, _update, repairs = updated_box("shell")
    root = str(svc._paths.runtime_root)
    U.write_set(ud, root)
    (ud / U.WEB_UNIT).write_text(U.render_compatible(U.WEB_UNIT, *U.deployment_paths(root)))
    if beside == "missing":
        (ud / U.PATH_UNIT).unlink()
    elif beside == "changed":
        (ud / U.PATH_UNIT).write_text(U.render(U.PATH_UNIT, *U.deployment_paths(root)) + "# own line\n")
    assert _verdicts(svc) == {"ok", "compatible"} | {"alone": set(), "missing": {"missing"},
                                                     "changed": {"modified_ours"}}[beside]
    assert svc._refresh_units_post_update()[0] and repairs == ["units-stale"] and _verdicts(svc) == {"ok"}


def _unit_bytes(ud):
    """Every entry of the unit folder, drop-ins included: a link by its target, a file by its bytes."""
    return {str(p.relative_to(ud)): ("link", str(p.readlink())) if p.is_symlink() else "folder" if p.is_dir()
            else p.read_bytes() for p in ud.rglob("*")}


def _foreign(ud, kind):
    (ud / kind).write_text("[Service]\nEnvironment=LHPC_RUNTIME_ROOT=/srv/other\nExecStart=/srv/other/bin/lhpc\n")


def _overridden(ud, kind):
    (ud / f"{kind}.d").mkdir()
    (ud / f"{kind}.d" / "own.conf").write_text("[Service]\nNice=5\n")


def _unsafe(ud, kind):
    (ud / kind).unlink()
    (ud / kind).symlink_to("/dev/null")


@pytest.mark.parametrize("route", ["shell", "button"])
@pytest.mark.parametrize("spoil", [_foreign, _overridden, _unsafe])
def test_units_of_someone_else_are_left_alone_and_an_open_repair_stays_recorded(updated_box, route, spoil):
    """The update is not blamed for them, writes no unit, and does not call an unfinished repair finished."""
    svc, _fake, ud, update, repairs = updated_box(route)
    updater_units.write_set(ud, str(svc._paths.runtime_root))
    (ud / updater_units.NGINX_UNIT).unlink()
    spoil(ud, updater_units.WEB_UNIT)
    assert svc._incomplete_mark("units-stale", "earlier") == ""
    before = _unit_bytes(ud)
    assert update().ok and repairs == []
    assert _unit_bytes(ud) == before and not (ud / updater_units.NGINX_UNIT).exists()
    assert svc.units_stale() == "earlier"


@pytest.mark.parametrize("check", [_TIMEOUT, CommandResult(1, "", "Traceback")], ids=["timed out", "crashed"])
@pytest.mark.parametrize("route", ["shell", "button"])
@pytest.mark.parametrize("spoil", [_foreign, _unsafe])
def test_a_unit_of_someone_else_under_a_name_the_old_release_does_not_know_stops_the_repair(
        updated_box, units_repair, monkeypatch, route, spoil, check):
    """The updating process checks the units it knows; when the new checkout's check gives no answer the repair runs
    (from the shell at once; after the button, once the helper has exited), meets the unit under the new unit's name
    first and writes nothing."""
    U = updater_units
    svc, _fake, ud, update, repairs = updated_box(route, check=check)
    spoil(ud, U.UNIT_REPAIR_UNIT)
    before = _unit_bytes(ud)
    import subprocess
    new_checkout = subprocess.run
    with monkeypatch.context() as m:
        m.setattr(U, "ALL_UNITS", tuple(k for k in U.ALL_UNITS if k != U.UNIT_REPAIR_UNIT))

        def run(argv, *a, **k):
            with monkeypatch.context() as now:
                now.setattr(U, "ALL_UNITS", U.ALL_UNITS + (U.UNIT_REPAIR_UNIT,))
                return new_checkout(argv, *a, **k)
        m.setattr(subprocess, "run", run)
        res = update()
    assert not res.ok and _REPAIR in res.next_commands, res.summary
    assert repairs == (["units-stale"] if route == "shell" else [])
    if route == "button":                                 # the repair unit starts once the helper has exited
        assert units_repair(svc)[0] == 1
    assert svc.units_stale() and _unit_bytes(ud) == before


@pytest.mark.parametrize("route", ["shell", "button"])
@pytest.mark.parametrize("right", [False, True], ids=["files old", "files right"])
def test_a_record_nobody_can_read_is_never_replaced(updated_box, route, right):
    """It says that some step is unfinished, not which one: no repair runs on it, and it stays byte for byte."""
    svc, _fake, ud, update, repairs = updated_box(route)
    if right:
        updater_units.write_set(ud, str(svc._paths.runtime_root))
    svc._incomplete_path().write_bytes(b"{cut off")
    res = update()
    assert svc._incomplete_path().read_bytes() == b"{cut off" and repairs == []
    assert res.ok is right, res.summary
    if not right:
        assert "recovery-required" in res.summary and str(svc._incomplete_path()) in res.summary
        assert "earlier state" not in res.summary and res.next_commands == [_REPAIR]


def test_a_failed_venv_sync_keeps_a_record_nobody_can_read_and_names_both_commands(updated_box, monkeypatch):
    svc, _fake, _ud, update, _repairs = updated_box("shell")
    svc._incomplete_path().write_bytes(b"{cut off")
    monkeypatch.setattr(selfupdate, "venv_sync", lambda *a, **k: CommandResult(1, "", "no network"))
    res = update()
    assert not res.ok and "recovery-required" in res.summary and "no network" in res.summary
    assert svc._incomplete_path().read_bytes() == b"{cut off"
    assert res.next_commands == [svc._pip_sync_cmd(), _REPAIR], res.next_commands


def test_without_a_record_the_shell_starts_no_repair(updated_box, monkeypatch):
    """The state cannot be written: a repair cut off now would leave nothing behind."""
    from lhpc.core import runtime_fs
    svc, _fake, ud, update, repairs = updated_box("shell")
    real = runtime_fs.write_marker

    def refused(paths, path, *a, **k):
        if path == svc._incomplete_path():
            raise OSError(28, "No space left on device")
        return real(paths, path, *a, **k)
    monkeypatch.setattr(runtime_fs, "write_marker", refused)
    res = update()
    assert not res.ok and repairs == [] and _verdicts(svc) == {"ok", "missing"}
    assert "No space left on device" in res.summary and res.next_commands == [_REPAIR]


# --- the line "Last update run" after a button run that could not refresh the units ------------

def _line(svc):
    """What the console shows under "Last update run", "" for nothing: only a run that is not ok has a line."""
    last = svc.self_update_status()["last_apply"]
    return "" if last is None or last["ok"] else last["summary"]


def _cache(svc):
    return svc._paths.under("state", "selfupdate.json").read_bytes()


@pytest.fixture
def after_the_button(updated_box, units_repair):
    """`after_the_button(**updated_box arguments) -> (svc, fake, unit_dir)`: the button's helper ran and ended."""
    def build(**kw):
        svc, fake, ud, update, _repairs = updated_box("button", **kw)
        assert not update().ok and svc.units_stale() and _REPAIR in _line(svc)
        return svc, fake, ud
    return build


def test_the_line_goes_with_the_repair_which_never_writes_the_status_file(after_the_button, units_repair):
    svc, _fake, _ud = after_the_button()
    before, at = _cache(svc), svc.self_update_status()["last_apply"]["finished_at"]
    assert units_repair(svc)[0] == 0
    assert _line(svc) == "" and _cache(svc) == before
    assert svc.self_update_status()["last_apply"]["finished_at"] == at


@pytest.mark.parametrize("route", ["hidden command", "shared repair"])
def test_a_shell_update_cannot_start_while_the_repair_after_the_button_runs(after_the_button, units_repair,
                                                                            monkeypatch, route):
    """The repair holds task admission from its record check through the clear: an update from a shell that starts
    just before the clear is refused as busy and records nothing, so the repair clears only the state it repaired.
    The shared repair holds it itself: every other route calls it."""
    import threading
    svc, _fake, _ud = after_the_button()
    monkeypatch.setattr(type(svc), "_SELF_LOCK_WAIT_S", 0.0)
    monkeypatch.delenv("INVOCATION_ID")
    records, real_clear, competitor = _records(svc), svc._incomplete_clear, []

    def clear(*args, **kw):
        shell = threading.Thread(target=lambda: competitor.append(svc.self_update_apply_operator()))
        shell.start()
        shell.join(30)
        assert competitor and _records(svc) == records
        return real_clear(*args, **kw)
    monkeypatch.setattr(svc, "_incomplete_clear", clear)
    if route == "hidden command":
        assert units_repair(svc)[0] == 0
    else:
        assert svc.self_update_repair_integration(restart=False).ok
    assert not competitor[0].ok and competitor[0].data.get("contended"), competitor[0].summary
    assert svc.self_update_incomplete() == ("", "")


def _held_elsewhere(svc, operation):
    """A context in which another thread holds task admission as `operation`."""
    import contextlib
    import threading

    @contextlib.contextmanager
    def ctx():
        held, done = threading.Event(), threading.Event()

        def other_task():
            with svc._admission_guard(operation):
                held.set()
                done.wait(30)
        other = threading.Thread(target=other_task)
        other.start()
        try:
            assert held.wait(30)
            yield
        finally:
            done.set()
            other.join(30)
    return ctx()


@pytest.mark.parametrize("operation", ["other-task", "self-update-operator"], ids=["another task", "an update"])
def test_the_repair_runs_beside_no_other_task(after_the_button, units_repair, monkeypatch, operation):
    """Another task holds admission: the repair does nothing and says so; the state and the units stay for later."""
    svc, fake, ud = after_the_button()
    monkeypatch.setattr(type(svc), "_SELF_LOCK_WAIT_S", 0.0)
    with _held_elsewhere(svc, operation):
        records, units = _records(svc), _unit_bytes(ud)
        del fake.calls[:]
        code, out = units_repair(svc)
    assert code == 1 and len(out) == 1 and "busy" in out[0], out
    assert _records(svc) == records and _unit_bytes(ud) == units and not fake.calls


@pytest.mark.parametrize("before", ["the shell update's", "none"])
def test_the_shell_updates_repair_ends_ok_when_the_record_before_it_cannot_be_put_back(after_the_button,
                                                                                       units_repair, monkeypatch,
                                                                                       before):
    """The owner record that names the repair is put back after it as far as it can be: a full disk then does not turn
    a finished repair into a failed one, whether the record before it is written back (the shell update's own) or
    removed (none)."""
    import fcntl
    import os
    from contextlib import ExitStack
    from lhpc.core import runtime_fs
    svc, _fake, _ud = after_the_button()
    fired = []

    def full_disk(real):
        def write(paths, path, *a, **kw):
            if path.name.endswith(".owner") and not svc.units_stale():   # after the repair's clear
                fired.append(path.name)
                raise OSError(28, "No space left on device")
            return real(paths, path, *a, **kw)
        return write
    with ExitStack() as held:
        if before == "none":
            parent = os.open(reslock.lock_file_path(svc._paths, svc.ADMISSION_KEY), os.O_RDWR | os.O_CREAT, 0o600)
            held.callback(os.close, parent)
            fcntl.flock(parent, fcntl.LOCK_EX)            # admission held, no owner record
            monkeypatch.setattr(runtime_fs, "unlink", full_disk(runtime_fs.unlink))
        else:                                             # the shell update holds admission as it does
            parent = held.enter_context(reslock.operation_lock(svc._paths, svc.ADMISSION_KEY,
                                                               "self-update-operator")).fileno()
            monkeypatch.setattr(runtime_fs, "write_marker", full_disk(runtime_fs.write_marker))
        code, out = units_repair(svc, "--lock-fd", str(parent))
    assert fired and code == 0, (fired, out)
    assert svc.self_update_incomplete() == ("", "") and _verdicts(svc) == {"ok"}, out


@pytest.mark.parametrize("route", ["shell", "repair unit", "console repair", "console update"])
def test_no_route_repairs_while_another_task_holds_admission(after_the_button, units_repair, monkeypatch, capsys,
                                                              route):
    """Every route runs the one shared repair, which holds task admission from its steps through the clear: while
    another task holds it, each refuses and changes nothing."""
    from lhpc.adapters.cli import main as cli
    svc, fake, ud = after_the_button()
    monkeypatch.setattr(type(svc), "_SELF_LOCK_WAIT_S", 0.0)
    monkeypatch.setattr(svc, "_user_bus_ok", lambda: True)
    if route == "shell":
        monkeypatch.delenv("INVOCATION_ID", raising=False)
    else:
        monkeypatch.setenv("INVOCATION_ID", "x")

    def run():
        if route == "shell":
            monkeypatch.setattr(cli, "ControllerService", lambda *a, **k: svc)
            return cli.main(["self-update", "--repair-integration"]), capsys.readouterr().out
        if route == "repair unit":
            return units_repair(svc)
        if route == "console repair":                     # what the console's repair button calls
            r = svc.self_update_repair_integration(restart=False, bus_check=True)
        else:                                             # what the console's update calls on old units
            r = svc.self_update_repair_and_trigger(queue=False)
        return r.ok, r.summary
    with _held_elsewhere(svc, "other-task"):
        records, units = _records(svc), _unit_bytes(ud)
        del fake.calls[:]
        result, said = run()
    assert (result == 1 if route in ("shell", "repair unit") else result is False) and "other-task" in str(said), said
    assert _records(svc) == records and _unit_bytes(ud) == units and not fake.calls


@pytest.mark.parametrize("fault", ["cannot read the record", "its result cannot be built"])
@pytest.mark.parametrize("route", ["shell", "repair unit", "shell update's child", "console repair", "console update"])
def test_no_route_reports_a_repair_whose_clear_fails(after_the_button, units_repair, monkeypatch, capsys, route, fault):
    """The repair's clear fails after its steps succeeded: it cannot read the record (EIO), or anything raises before
    its result is built (a path that escapes the root). No route reports success, the record and the line about the
    failed run stay, the shell update's child keeps the lock it inherited, the console's update starts nothing, and
    the next repair finishes."""
    import fcntl
    import os
    from lhpc.adapters.cli import main as cli
    from lhpc.core import runtime_fs
    from lhpc.core.paths import PathContainmentError
    svc, _fake, _ud = after_the_button()
    monkeypatch.setattr(svc, "_user_bus_ok", lambda: True)
    if "console" in route or route == "repair unit":
        monkeypatch.setenv("INVOCATION_ID", "x")
    else:
        monkeypatch.delenv("INVOCATION_ID", raising=False)
    rec, real_read, real_clear, fired = svc._incomplete_path(), runtime_fs.read_text_regular, svc._incomplete_clear, []

    def eio(paths, p, *a, **kw):
        if p == rec:
            fired.append(p)
            raise OSError(5, "Input/output error")
        return real_read(paths, p, *a, **kw)

    def clear(*args, **kw):                               # the fault hits only the clear
        if fault == "its result cannot be built":
            fired.append(args)
            raise PathContainmentError("path escapes runtime root via symlink: 'state/selfupdate.incomplete'")
        with monkeypatch.context() as m:
            m.setattr(runtime_fs, "read_text_regular", eio)
            return real_clear(*args, **kw)
    monkeypatch.setattr(svc, "_incomplete_clear", clear)
    records, parent = _records(svc), None
    try:
        if route == "shell":
            monkeypatch.setattr(cli, "ControllerService", lambda *a, **k: svc)
            result, said = cli.main(["self-update", "--repair-integration"]), capsys.readouterr().out
        elif route == "repair unit":
            result, said = units_repair(svc)
        elif route == "shell update's child":
            parent = os.open(reslock.lock_file_path(svc._paths, svc.ADMISSION_KEY), os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(parent, fcntl.LOCK_EX)            # the shell update holds admission and passes it on
            result, said = units_repair(svc, "--lock-fd", str(parent))
            assert reslock.owns(svc._paths, svc.ADMISSION_KEY, parent) and not _admission_free(svc._paths)
        else:                                             # the console's repair button, its update on old units
            r = (svc.self_update_repair_integration(restart=False, bus_check=True) if route == "console repair"
                 else svc.self_update_repair_and_trigger(queue=False))
            result, said = r.ok, r.summary
    finally:
        if parent is not None:
            os.close(parent)
    assert fired and (result is False if "console" in route else result == 1), (fired, result)
    answer = ("recovery-required: ", "Input/output error") if fault == "cannot read the record" else (
        "could not finish", "escapes runtime root")
    assert all(word in str(said) for word in answer), said   # the repair's own answer, no success line
    assert _records(svc) == records and svc.units_stale() and _REPAIR in _line(svc)
    assert svc.classify_request() == "absent"             # the console's update queued nothing
    monkeypatch.setattr(svc, "_incomplete_clear", real_clear)
    capsys.readouterr()
    assert svc.self_update_repair_integration(restart=False).ok and svc.self_update_incomplete() == ("", "")


def test_a_record_that_points_out_of_the_root_is_no_repaired_state(unit_box, tmp_path_factory):
    """The state record is a link to a file outside the runtime root: the shared repair's units are written, but its
    clear cannot read the record, so the result is recovery-required, never a finished repair, and the link and its
    file stay as they are."""
    svc, _fake, _ud = unit_box()
    rec = svc._incomplete_path()
    outside, before = tmp_path_factory.mktemp("outside") / "selfupdate.incomplete", rec.read_bytes()
    outside.write_bytes(before)
    rec.unlink()
    rec.symlink_to(outside)
    res = svc.self_update_repair_integration(restart=False)
    assert res.ok is False and "recovery-required: " in res.summary and "could not be read" in res.summary
    assert rec.is_symlink() and rec.readlink() == outside and outside.read_bytes() == before, res.summary


def _admission_free(paths):
    """True when a fresh descriptor can take the admission flock (it is let go at once)."""
    import fcntl
    import os
    fd = os.open(reslock.lock_file_path(paths, "controller-task-admission"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False
    finally:
        os.close(fd)                                      # closing the only descriptor drops its lock


def test_the_shell_updates_repair_keeps_the_admission_it_inherited_when_its_parent_is_gone(after_the_button,
                                                                                          units_repair, monkeypatch):
    """The shell update's own repair holds admission through the descriptor it inherited. Its parent killed (the
    descriptor closes, nothing unlocks): the lock stays with the repair, and an update started meanwhile is refused
    with the repair named as the holder; the repair never unlocks it either, and it is free once the last descriptor
    closes."""
    import fcntl
    import os
    import threading
    svc, _fake, _ud = after_the_button()
    monkeypatch.setattr(type(svc), "_SELF_LOCK_WAIT_S", 0.0)
    monkeypatch.delenv("INVOCATION_ID")
    parent = os.open(reslock.lock_file_path(svc._paths, svc.ADMISSION_KEY), os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(parent, fcntl.LOCK_EX)                    # the shell update holds admission
    child, real, competitor, owner = os.dup(parent), svc._repair_integration_steps, [], []

    def steps(**kw):
        os.close(parent)                                  # the parent is killed in the middle of its repair
        owner.append(reslock.read_owner(svc._paths, svc.ADMISSION_KEY))
        shell = threading.Thread(target=lambda: competitor.append(svc.self_update_apply_operator()))
        shell.start()
        shell.join(30)
        return real(**kw)
    monkeypatch.setattr(svc, "_repair_integration_steps", steps)
    try:
        code, out = units_repair(svc, "--lock-fd", str(child))
        assert code == 0 and svc.self_update_incomplete() == ("", ""), out
        assert not competitor[0].ok and competitor[0].data.get("contended"), competitor[0].summary
        assert "unit-repair" in competitor[0].summary and owner[0]["pid"] == os.getpid(), (competitor[0].summary, owner)
        assert not _admission_free(svc._paths)            # the repair let nothing go
        assert reslock.read_owner(svc._paths, svc.ADMISSION_KEY) is None   # the record before it: none
    finally:
        os.close(child)
    assert _admission_free(svc._paths)


@pytest.mark.parametrize("given", ["fresh", "other file", "closed", "too large", "fresh, lock free",
                                   "fresh, freed at the check"])
def test_the_repair_takes_no_descriptor_that_does_not_hold_admission(after_the_button, units_repair, monkeypatch,
                                                                     tmp_path, given):
    """`--lock-fd` names a descriptor of the admission lock file that holds its flock; any other (also a flock on
    another file) while another task holds admission: busy, nothing repaired. While nobody holds admission, the plain
    admission runs with every gate: a pending shutdown refuses it. A holder that lets go the moment a first try to take
    the lock finds it busy: the check of the descriptor takes no lock, so the plain admission decides."""
    import contextlib
    import fcntl
    import os
    svc, fake, ud = after_the_button()
    monkeypatch.setattr(type(svc), "_SELF_LOCK_WAIT_S", 0.0)
    free = given.startswith("fresh, ")
    if given == "fresh, lock free":
        monkeypatch.setattr(svc, "_power_pending_blocked", lambda: ("a shutdown is pending", "power-pending"))
    holder = []                                           # another process's descriptor, "freed at the check"
    if given == "fresh, freed at the check":
        holder.append(os.open(reslock.lock_file_path(svc._paths, svc.ADMISSION_KEY), os.O_RDWR | os.O_CREAT, 0o600))
        real_flock = fcntl.flock
        real_flock(holder[0], fcntl.LOCK_EX)              # another process holds it

        def flock(fd, how):
            try:
                return real_flock(fd, how)
            except BlockingIOError:
                if holder:                                # ... and lets it go when a first try finds it busy
                    os.close(holder.pop())
                raise
        monkeypatch.setattr(fcntl, "flock", flock)
    path = tmp_path / "other.lock" if given == "other file" else reslock.lock_file_path(svc._paths, svc.ADMISSION_KEY)
    fd = {"closed": 999_999, "too large": 2**40}.get(given) or os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    if given == "other file":
        fcntl.flock(fd, fcntl.LOCK_EX)                    # it holds a flock, but on another file
    try:
        with contextlib.nullcontext() if free else _held_elsewhere(svc, "other-task"):
            records, units = _records(svc), _unit_bytes(ud)
            del fake.calls[:]
            code, out = units_repair(svc, "--lock-fd", str(fd))
        left = list(holder)
    finally:
        if given not in ("closed", "too large"):
            os.close(fd)
        for other in holder:
            os.close(other)
    assert code == 1 and len(out) == 1 and "busy" in out[0] and not left, (out, left)
    if given == "fresh, lock free":
        assert "a shutdown is pending" in out[0], out
    assert _records(svc) == records and _unit_bytes(ud) == units and not fake.calls


@pytest.mark.parametrize("flag", ["--admitted", "--adm"])
def test_the_repair_takes_no_flag_that_skips_admission(tmp_path, monkeypatch, flag):
    from lhpc.adapters.cli import main as cli

    def never(*_a, **_k):
        raise AssertionError("the command ran")
    monkeypatch.setattr(cli, "ControllerService", never)
    assert cli.main(["_units-repair", "--root", str(tmp_path), flag]) != 0       # refused before it runs


@pytest.mark.parametrize("route", ["hidden command", "console or shell"])
@pytest.mark.parametrize("fault", ["full disk", "lock folder is a file"])
def test_a_full_disk_at_the_admission_lock_ends_the_repair_in_one_line(after_the_button, units_repair, monkeypatch,
                                                                       route, fault):
    """The shared repair the console, doctor and `--repair-integration` call: a result, not an exception."""
    import shutil

    from lhpc.core import runtime_fs
    svc, fake, ud = after_the_button()
    real = runtime_fs.write_marker

    def full_disk(paths, path, *a, **kw):
        if path.parent.name == "locks":
            raise OSError(28, "No space left on device")
        return real(paths, path, *a, **kw)
    if fault == "full disk":
        monkeypatch.setattr(runtime_fs, "write_marker", full_disk)
    else:
        locks = svc._paths.under("state", "locks")
        shutil.rmtree(locks, ignore_errors=True)
        locks.write_text("")
    records, units = _records(svc), _unit_bytes(ud)
    del fake.calls[:]
    if route == "hidden command":
        code, out = units_repair(svc)
        assert code == 1 and len(out) == 1 and "not finished: " in out[0], out
        assert ("No space left on device" in out[0]) == (fault == "full disk"), out
    else:
        res = svc.self_update_repair_integration(restart=False)
        assert not res.ok and "could not finish: " in res.summary, res.summary
        assert ("No space left on device" in res.summary) == (fault == "full disk"), res.summary
        assert res.next_commands == [_REPAIR]
    assert _records(svc) == records and _unit_bytes(ud) == units and not fake.calls


@pytest.mark.parametrize("route", ["shared repair", "hidden command"])
def test_a_finished_repair_stands_when_the_lock_owner_record_cannot_be_removed(after_the_button, units_repair,
                                                                               monkeypatch, route):
    """A full disk when the lock's owner record is removed after the clear: the repair stands; the hidden command says
    it in one line and exits 0."""
    from lhpc.core import runtime_fs
    svc, _fake, _ud = after_the_button()
    real, failed = runtime_fs.unlink, []

    def full_disk(paths, path, *a, **kw):
        if path.parent.name == "locks" and svc.self_update_incomplete() == ("", ""):     # after the clear
            failed.append(path.name)
            raise OSError(28, "No space left on device")
        return real(paths, path, *a, **kw)
    monkeypatch.setattr(runtime_fs, "unlink", full_disk)
    if route == "hidden command":
        code, out = units_repair(svc)
        assert code == 0 and len(out) == 1, out
    else:
        assert svc.self_update_repair_integration(restart=False).ok
    assert failed and _verdicts(svc) == {"ok"} and svc.self_update_incomplete() == ("", ""), failed


def test_the_line_stays_while_the_repair_fails_and_goes_with_the_shells_update(after_the_button, units_repair,
                                                                               monkeypatch):
    """Whoever repairs: here the next update from a shell."""
    svc, fake, _ud = after_the_button(over={_RELOAD: _FAILED})
    assert units_repair(svc)[0] == 1 and _REPAIR in _line(svc)
    fake.commands[_RELOAD] = CommandResult(0, "", "")
    monkeypatch.delenv("INVOCATION_ID")
    assert svc.self_update_apply_operator().ok
    assert _line(svc) == "" and svc.self_update_incomplete() == ("", "")


def _failed_repair(svc, fake, units_repair):
    """The repair after the button wrote the units but its reload failed: it fails and keeps the state. Then reloads
    work again."""
    assert units_repair(svc)[0] == 1 and _verdicts(svc) == {"ok"} and svc.units_stale()
    fake.commands[_RELOAD] = CommandResult(0, "", "")


def test_the_line_and_the_state_outlast_a_unit_of_someone_else(after_the_button, units_repair, monkeypatch):
    """An update that leaves such a unit alone repaired nothing."""
    svc, fake, ud = after_the_button(over={_RELOAD: _FAILED})
    _failed_repair(svc, fake, units_repair)
    _foreign(ud, updater_units.NGINX_UNIT)
    monkeypatch.delenv("INVOCATION_ID")
    assert svc.self_update_apply_operator().ok
    assert svc.units_stale() and _REPAIR in _line(svc)
    (ud / updater_units.NGINX_UNIT).unlink()
    assert svc.self_update_repair_integration(restart=False).ok
    assert _line(svc) == "" and svc.self_update_incomplete() == ("", "")


def test_an_own_override_after_the_repair_does_not_bring_the_line_back(after_the_button, units_repair):
    svc, _fake, ud = after_the_button()
    assert units_repair(svc)[0] == 0
    _overridden(ud, updater_units.WEB_UNIT)
    assert _line(svc) == ""


def test_a_sync_that_failed_in_between_does_not_hide_the_missing_reload(after_the_button, units_repair,
                                                                         monkeypatch):
    """Files right, never loaded; then an update whose venv sync fails takes the record's place. The next one
    still reloads."""
    svc, fake, _ud = after_the_button(over={_RELOAD: _FAILED})
    _failed_repair(svc, fake, units_repair)
    monkeypatch.delenv("INVOCATION_ID")
    with monkeypatch.context() as m:
        m.setattr(selfupdate, "venv_sync", lambda *a, **k: CommandResult(1, "", "no network"))
        res = svc.self_update_apply_operator()
        assert not res.ok and res.data.get("state") == "venv-unsynced"
    assert _REPAIR in _line(svc)
    del fake.calls[:]
    assert svc.self_update_apply_operator().ok
    assert fake.calls.count(list(_RELOAD)) == 1 and _line(svc) == "" and svc.self_update_incomplete() == ("", "")


@pytest.mark.parametrize("record", ['{"state": "venv-unsynced", "detail": "x"}', "{cut off"], ids=["venv", "unreadable"])
def test_the_line_stays_while_another_state_is_recorded(after_the_button, record):
    svc, _fake, _ud = after_the_button()
    svc._incomplete_path().write_text(record)
    assert _REPAIR in _line(svc)


def test_a_console_check_that_overlaps_the_repair_does_not_bring_the_line_back(after_the_button, units_repair,
                                                                               monkeypatch):
    """The check read the status file before the repair and writes it back after it."""
    from lhpc.core.probes.backends import FakeSystem
    svc, _fake, _ud = after_the_button()
    at = svc.self_update_status()["last_apply"]["finished_at"]
    real = selfupdate.write_cache

    def held(paths, data):
        assert units_repair(svc)[0] == 0
        real(paths, data)
    monkeypatch.setattr(selfupdate, "write_cache", held)
    selfupdate.refresh_cache(FakeSystem().system, svc._paths)
    last = svc.self_update_status()["last_apply"]
    assert svc.self_update_incomplete() == ("", "") and last["ok"] is True and last["finished_at"] == at


@pytest.mark.parametrize("data, left", [
    ({"cleanup_failed": True}, "untracked files could NOT be removed"), ({"firewall_reapply_required": True}, "")],
    ids=["clean-up failed", "firewall"])
def test_what_else_the_run_has_to_say_outlasts_the_repair(updated_box, units_repair, monkeypatch, data, left):
    """A clean-up that failed is still a failure then; the firewall sentence rides in both outcomes."""
    from lhpc.core.service_base import ActionResult
    from lhpc.core.services import ControllerService
    svc, _fake, _ud, update, _repairs = updated_box("button")
    monkeypatch.setattr(ControllerService, "self_update_apply", lambda self, *, force=False, stop_console=None:
                        ActionResult(not data.get("cleanup_failed"), "Update applied.", data={"already": False, **data}))
    assert not update().ok
    warning = "Re-apply the firewall" if "firewall_reapply_required" in data else ""
    assert _REPAIR in _line(svc) and warning in _line(svc)
    assert units_repair(svc)[0] == 0
    assert (left in _line(svc)) if left else _line(svc) == ""
    assert _REPAIR not in _line(svc) and warning in svc.self_update_status()["last_apply"]["summary"]


@pytest.mark.parametrize("field", [None, "x", {"ok": "yes", "summary": "x"}, {"ok": True}, {"ok": True, "summary": 7}])
def test_a_run_without_a_sound_second_outcome_shows_as_it_is(tmp_path, op_svc, field):
    import json
    svc, _fake = op_svc()
    (tmp_path / "state").mkdir()
    run = {"ok": False, "summary": "It failed.", "finished_at": 7, **({} if field is None else {"after_units": field})}
    svc._paths.under("state", "selfupdate.json").write_text(json.dumps({"schema_version": 1, "last_apply": run}))
    assert svc.self_update_status()["last_apply"] == {"ok": False, "summary": "It failed.", "finished_at": 7}


# --- from the button's helper to the repair ----------------------------------------------------

def _refusing(monkeypatch, *refused):
    """Every durable write of state/<name> in `refused` fails: the disk is full."""
    from lhpc.core import runtime_fs
    real = runtime_fs.write_marker

    def write(paths, path, *a, **k):
        if path.name in refused:
            raise OSError(28, "No space left on device")
        return real(paths, path, *a, **k)
    monkeypatch.setattr(runtime_fs, "write_marker", write)


def _records(svc):
    return {name: p.read_bytes() if (p := svc._paths.under("state", name)).exists() else None
            for name in ("selfupdate.incomplete", "selfupdate.inflight")}


@pytest.mark.parametrize("refused, older", [("selfupdate.json", ""), ("selfupdate.incomplete", "an older reason")],
                         ids=["its outcome", "its state, beside an older one"])
def test_no_repair_runs_for_a_run_that_could_not_record_itself(updated_box, units_repair, monkeypatch, refused, older):
    """The helper's in-flight record stays and the repair refuses on it: no unit and no record changes."""
    svc, _fake, ud, update, _repairs = updated_box("button")
    if older:
        assert svc._incomplete_mark("units-stale", older) == ""
    units = _unit_bytes(ud)
    with monkeypatch.context() as m:
        _refusing(m, refused)
        assert not update().ok
    before = _records(svc)
    assert before["selfupdate.inflight"] and svc.units_stale()
    code, out = units_repair(svc)
    assert code == 1 and "--recover-request" in out[0], out
    assert _records(svc) == before and _unit_bytes(ud) == units
    last = svc.self_update_status()["last_apply"]
    if refused == "selfupdate.json":                      # the run's outcome is what could not be written
        assert last is None
    else:
        assert last is not None and last["ok"] is False and "after_units" not in last


def test_a_run_that_could_not_record_its_state_ends_as_before_when_no_older_one_stands(updated_box, units_repair,
                                                                                         monkeypatch):
    """Nothing is recorded that a repair could act on, so the in-flight record goes and the line keeps the command."""
    svc, _fake, ud, update, _repairs = updated_box("button")
    units = _unit_bytes(ud)
    with monkeypatch.context() as m:
        _refusing(m, "selfupdate.incomplete")
        assert not update().ok
    assert _records(svc) == {"selfupdate.incomplete": None, "selfupdate.inflight": None}
    assert units_repair(svc)[0] == 0 and _unit_bytes(ud) == units
    assert _REPAIR in _line(svc)


def test_the_repair_takes_over_from_a_helper_that_recorded_everything(after_the_button, units_repair):
    svc, _fake, _ud = after_the_button()
    assert _records(svc)["selfupdate.inflight"] is None
    assert units_repair(svc)[0] == 0 and _verdicts(svc) == {"ok"}


# --- console self-repair-and-update (legacy same-root migration) ------------------------------

def _legacy_svc(tmp_path, op_svc, systemctl_ok_rows, *, seed_show=True):
    """A managed console (INVOCATION_ID) with LEGACY same-root units (modified_ours web+helper,
    no .path) -> fixable `incomplete`. Seeds the systemctl responses repair needs. Returns
    (svc, fake)."""
    U = updater_units
    svc, fake = op_svc(units=True, invocation=True)        # canonical units + INVOCATION_ID
    _seed_available(tmp_path, ok=True, status="ok", reason="ok", checked_at=1)
    (tmp_path / "src" / "loraham-pi-control" / ".git").mkdir(parents=True)   # self-hosted checkout
    ud = svc._user_unit_dir(); root = str(tmp_path)
    (ud / "lhpc-web.service").write_text(
        f"[Service]\nEnvironment=LHPC_RUNTIME_ROOT={root}\n"
        f"ExecStart={root}/venv/lhpc/bin/lhpc web --host 127.0.0.1 --port 8770\n")
    (ud / "lhpc-selfupdate.service").write_text(
        f"[Service]\nEnvironment=LHPC_RUNTIME_ROOT={root}\n"
        f"ExecStart={root}/venv/lhpc/bin/lhpc self-update --run-service\n")
    (ud / "lhpc-selfupdate.path").unlink()                   # -> missing
    if seed_show:
        fake.commands[("systemctl", "--user", "show", "-p", "Version")] = \
            CommandResult(returncode=0, stdout="Version=257\n", stderr="")
        for kind in U.ALL_UNITS:
            fake.commands[("systemctl", "--user", "show", "-p", "FragmentPath",
                                "-p", "DropInPaths", kind)] = \
                CommandResult(returncode=0, stdout=f"FragmentPath={ud/kind}\nDropInPaths=\n", stderr="")
        # Every integration step the repair checks succeeds by default; a test overrides one to fail.
        fake.commands.update(systemctl_ok_rows)
    return svc, fake


@pytest.mark.parametrize("bus_check", [False, True])
def test_repair_integration_restart_false_installs_starts_path_no_restart(tmp_path, op_svc, systemctl_ok_rows,
                                                                         bus_check):
    U = updater_units
    svc, fake = _legacy_svc(tmp_path, op_svc, systemctl_ok_rows)
    res = svc.self_update_repair_integration(restart=False, bus_check=bus_check)   # the bus answers: it runs
    assert res.ok, res.summary
    ud = svc._user_unit_dir()
    for k in U.ALL_UNITS:                                    # all three now canonical
        assert (ud / k).read_text() == U.render(k, *U.deployment_paths(str(tmp_path)))
    calls = fake.calls
    assert ["systemctl", "--user", "enable", "--now", "lhpc-selfupdate.path"] in calls
    assert not any(c[:3] == ["systemctl", "--user", "restart"] for c in calls)   # restart=False


def test_repair_and_trigger_migrates_then_writes_marker(tmp_path, op_svc, systemctl_ok_rows):
    svc, fake = _legacy_svc(tmp_path, op_svc, systemctl_ok_rows)
    assert svc.updater_integration()["fixable"] and svc.updater_integration()["status"] == "incomplete"
    res = svc.self_update_repair_and_trigger(overwrite=False)
    assert res.ok and res.data.get("triggered")
    assert (tmp_path / "state" / "selfupdate.request").read_text().strip() == "normal"
    assert svc.updater_integration()["status"] == "ok"       # units converged to canonical


def test_an_accepted_trigger_never_mutates_systemd(tmp_path, op_svc):
    """Past the trigger's first gate (a managed console, the canonical units, an update
    available) the trigger is accepted — its request marker written — and still changes no
    systemd state: the static .path unit starts the update. An allowlist, not a list of known
    mutations: the trigger runs NO systemd command at all, so any one (a `set-property`, say)
    fails."""
    svc, fake = op_svc(units=True, invocation=True)
    _seed_available(tmp_path, ok=True, status="ok", reason="ok", checked_at=1)
    n0 = len(fake.calls)
    res = svc.self_update_trigger()
    assert res.ok and res.data.get("triggered")
    assert (tmp_path / "state" / "selfupdate.request").exists()
    allowed: set = set()                         # the read-only systemd calls it may make: none
    assert [c for c in fake.calls[n0:] if c[:1] in (["systemctl"], ["systemd-run"])
            and tuple(c) not in allowed] == []


def test_repair_and_trigger_ok_delegates_without_repair(tmp_path, monkeypatch, op_svc):
    svc, fake = op_svc(units=True, invocation=True)        # already-canonical units
    _seed_available(tmp_path, ok=True, status="ok", reason="ok", checked_at=1)
    res = svc.self_update_repair_and_trigger()
    assert res.ok and res.data.get("triggered")
    assert not any("daemon-reload" in " ".join(c) for c in fake.calls)   # no repair happened


def test_repair_and_trigger_bus_unavailable_writes_nothing(tmp_path, op_svc, systemctl_ok_rows):
    svc, fake = _legacy_svc(tmp_path, op_svc, systemctl_ok_rows, seed_show=False)
    fake.commands[("systemctl", "--user", "show", "-p", "Version")] = \
        CommandResult(returncode=1, stdout="", stderr="Failed to connect to bus")
    res = svc.self_update_repair_and_trigger()
    assert not res.ok and res.data.get("bus_unavailable")
    assert not (tmp_path / "state" / "selfupdate.request").exists()           # nothing written
    assert not any(c[:3] == ["systemctl", "--user", "enable"] for c in fake.calls)


def test_a_bus_checked_repair_on_a_bus_blocked_console_writes_nothing(tmp_path, op_svc, systemctl_ok_rows):
    svc, fake = _legacy_svc(tmp_path, op_svc, systemctl_ok_rows, seed_show=False)
    fake.commands[("systemctl", "--user", "show", "-p", "Version")] = \
        CommandResult(returncode=1, stdout="", stderr="Failed to connect to bus")
    ud = svc._user_unit_dir()
    before = {p.name: p.read_text() for p in ud.iterdir()}
    res = svc.self_update_repair_integration(restart=False, bus_check=True)
    assert not res.ok and res.data.get("bus_unavailable")
    assert "From a shell on this machine run `lhpc self-update --repair-integration`" in res.summary
    assert {p.name: p.read_text() for p in ud.iterdir()} == before                 # no unit written
    assert not any("daemon-reload" in " ".join(c) for c in fake.calls)


def test_doctors_repair_route_on_a_bus_blocked_console_writes_nothing(tmp_path, op_svc, systemctl_ok_rows, web,
                                                                      csrf):
    """Doctor's repair through its public route on a console that cannot reach the user bus: refused before any unit
    write or daemon-reload, and the Doctor page's fix block names the shell command."""
    svc, fake = _legacy_svc(tmp_path, op_svc, systemctl_ok_rows, seed_show=False)
    blocked = CommandResult(returncode=1, stdout="", stderr="Failed to connect to bus")
    fake.commands[("systemctl", "--user", "show", "-p", "Version")] = blocked
    fake.commands[("systemctl", "--user", "daemon-reload")] = blocked
    ud = svc._user_unit_dir()
    before = {p.name: p.read_text() for p in ud.iterdir()}
    client = web(service_factory=lambda: svc)
    r = client.post("/doctor/repair-integration", data={"_csrf": csrf(client), "confirmed": "yes"})
    assert r.status_code == 302, r.status_code
    assert {p.name: p.read_text() for p in ud.iterdir()} == before                 # no unit written
    assert not any("daemon-reload" in " ".join(c) for c in fake.calls)
    doc = parse(client.get(r.headers["Location"]).get_data(as_text=True))
    block, = doc.find("div", class_="doctor-fix-result")
    scope = doc.within(block)
    banner, = scope.find("div", class_="panel-result")
    assert banner.has_class("depnote-bad")
    assert "lhpc self-update --repair-integration" in scope.text


def test_repair_and_trigger_refuses_unfixable(tmp_path, monkeypatch, op_svc):
    svc, fake = op_svc(units=True, invocation=True)
    _seed_available(tmp_path, ok=True, status="ok", reason="ok", checked_at=1)
    # one ambiguous unit -> not fixable
    (svc._user_unit_dir() / "lhpc-web.service").write_text("[Service]\nExecStart=/usr/bin/other\n")
    res = svc.self_update_repair_and_trigger()
    assert not res.ok and res.data.get("unfixable")
    assert not (tmp_path / "state" / "selfupdate.request").exists()
    assert not any("daemon-reload" in " ".join(c) for c in fake.calls)   # no writes/repair


def test_repair_and_trigger_names_the_shell_repair_for_a_newer_releases_units(tmp_path, op_svc):
    from lhpc.core import updater_units as U
    svc, fake = op_svc(units=True, invocation=True)
    _seed_available(tmp_path, ok=True, status="ok", reason="ok", checked_at=1)
    ud, root = svc._user_unit_dir(), str(tmp_path)
    _r, co, venv = U.deployment_paths(root)
    (ud / U.WEB_UNIT).write_text(U.render_compatible(U.WEB_UNIT, root, co, venv))
    res = svc.self_update_repair_and_trigger()
    assert not res.ok and res.data.get("compatible") is True
    assert res.next_commands == ["lhpc self-update --repair-integration"]
    assert "operator shell" in res.summary and "outside lhpc" not in " ".join(res.details)
    assert not (tmp_path / "state" / "selfupdate.request").exists()
    assert not any("daemon-reload" in " ".join(c) for c in fake.calls)


# --- the migration path: the managed gate, an active watcher, and overwrite identity ----------

def test_repair_and_trigger_refuses_foreground_no_writes(tmp_path, monkeypatch, op_svc, systemctl_ok_rows):
    """A FOREGROUND console (no INVOCATION_ID) must refuse BEFORE any unit write/enable/
    marker — even with fixable units and a reachable bus."""
    svc, fake = _legacy_svc(tmp_path, op_svc, systemctl_ok_rows)
    monkeypatch.delenv("INVOCATION_ID", raising=False)      # foreground console
    res = svc.self_update_repair_and_trigger()
    assert not res.ok and res.data.get("not_managed")
    assert not (tmp_path / "state" / "selfupdate.request").exists()
    assert not (tmp_path / ".lhpc-root").exists()
    assert not any("daemon-reload" in " ".join(c) or c[:4] == ["systemctl", "--user", "enable", "--now"]
                   for c in fake.calls)


@pytest.mark.parametrize("watcher, failed", [("lhpc-selfupdate.path", "path_watcher_failed"),
                                             ("lhpc-nginx-restart.path", "restart_watcher_failed")])
def test_repair_restart_false_fails_when_watcher_enable_nonzero(tmp_path, op_svc, systemctl_ok_rows, watcher, failed):
    """A nonzero `enable --now .path` fails the migration repair before the root marker."""
    svc, fake = _legacy_svc(tmp_path, op_svc, systemctl_ok_rows)
    fake.commands[("systemctl", "--user", "enable", "--now", watcher)] = \
        CommandResult(returncode=1, stdout="", stderr="boom")
    res = svc.self_update_repair_integration(restart=False)
    assert not res.ok and res.data.get(failed)
    assert res.next_commands == [f"systemctl --user status {watcher}", _REPAIR], res.next_commands
    assert not (tmp_path / ".lhpc-root").exists()           # marker not written


def test_repair_restart_false_fails_when_watcher_not_active(tmp_path, op_svc, systemctl_ok_rows):
    """A watcher that is not active after `enable` fails the repair, and queues no request."""
    svc, fake = _legacy_svc(tmp_path, op_svc, systemctl_ok_rows)
    fake.commands[("systemctl", "--user", "is-active", "--quiet", "lhpc-selfupdate.path")] = \
        CommandResult(returncode=3, stdout="inactive", stderr="")
    res = svc.self_update_repair_and_trigger()
    assert not res.ok and res.data.get("path_watcher_failed")
    assert not (tmp_path / "state" / "selfupdate.request").exists()
    assert not (tmp_path / ".lhpc-root").exists()


def test_repair_success_proves_path_active_before_marker(tmp_path, op_svc, systemctl_ok_rows):
    """The happy migration proves the watcher active AND queues the request."""
    svc, fake = _legacy_svc(tmp_path, op_svc, systemctl_ok_rows)
    res = svc.self_update_repair_and_trigger()
    assert res.ok and res.data.get("triggered")
    assert ["systemctl", "--user", "is-active", "--quiet", "lhpc-selfupdate.path"] in fake.calls
    assert (tmp_path / "state" / "selfupdate.request").exists()


@pytest.mark.parametrize("watcher, failed", [("lhpc-selfupdate.path", "path_watcher_failed"),
                                             ("lhpc-nginx-restart.path", "restart_watcher_failed")])
def test_repair_restart_true_also_verifies_watcher_active(tmp_path, op_svc, systemctl_ok_rows, watcher, failed):
    """The watcher-active check applies in BOTH modes. restart=True must NOT silently
    leave a watcher down — an inactive .path fails the repair and no root marker is written
    (a partial integration is never reported as success)."""
    svc, fake = _legacy_svc(tmp_path, op_svc, systemctl_ok_rows)
    fake.commands[("systemctl", "--user", "is-active", "--quiet", watcher)] = \
        CommandResult(returncode=3, stdout="inactive", stderr="")
    res = svc.self_update_repair_integration(restart=True)
    assert not res.ok and res.data.get(failed)
    assert res.next_commands == [f"systemctl --user status {watcher}", _REPAIR], res.next_commands
    assert not (tmp_path / ".lhpc-root").exists()


def test_check_upstream_follows_a_rewritten_upstream(env):
    """`git fetch <remote> <branch>` updates the remote-tracking ref only
    opportunistically, and NOT when upstream rewrote history. After a force-push we kept
    reading the OLD commit, so lhpc reported "update available" for a commit that no
    longer exists — and computed `ff_blocked` against that phantom."""
    up = env["up"]
    first = gitrepo.upstream_commit(up, version="0.9.9")
    assert selfupdate.check_upstream(env["sys"])["upstream_head"] == first

    # Upstream rewrites history (force-push), exactly like a re-cut release branch.
    gitrepo.git(up, "reset", "--hard", "HEAD~1")
    (up / "note.txt").write_text("rewritten\n")
    gitrepo.git(up, "add", "-A")
    gitrepo.git(up, "commit", "-m", "rewritten")
    gitrepo.git(up, "push", "--force", "origin", "main")
    rewritten = gitrepo.git(up, "rev-parse", "HEAD")
    assert rewritten != first

    out = selfupdate.check_upstream(env["sys"])
    assert out["ok"]
    assert out["upstream_head"] == rewritten, "must follow the rewritten upstream"
    assert out["upstream_head"] != first, "must not report the vanished commit"


def test_the_unit_refresh_runs_out_of_process(op_svc, monkeypatch):
    """The refresh must happen in a NEW interpreter: the running one still holds the PRE-update
    `updater_units`, so an in-process render would verify the OLD units and approve them. Proven
    by what the refresh actually executes, not by what its source says."""
    from lhpc.core.probes.backends import CommandResult as CR
    from lhpc.core.services import ControllerService

    svc, _fake = op_svc()
    seen = []

    def spy(argv, *a, **k):
        seen.append([str(x) for x in argv])
        return CR(0, "", "")

    # Production bypasses the injected System here on purpose — see the docstring of
    # `_refresh_units_post_update`: the verifier MUST be a fresh interpreter, so it is a real
    # `subprocess.run`. The root conftest's shell guard is not needed: `spy` executes nothing.
    monkeypatch.setattr("subprocess.run", lambda argv, *a, **k: spy(argv))
    monkeypatch.setattr(ControllerService, "updater_integration", lambda self: {"fixable": True})
    svc._refresh_units_post_update()          # the private IS the seam under test: what it executes
    assert seen, "the refresh executed nothing — it cannot have run out of process"
    argv = seen[-1]
    assert argv[0] != "", argv
    assert any("verify-set" in a for a in argv), (
        f"the refresh must ask a FRESH interpreter to verify the unit set, got {argv}")


def test_the_one_click_helper_verifies_the_units_it_refreshed(tmp_path, op_svc, monkeypatch):
    """The helper holds its OWN in-flight record for the whole run. It read as "recovery required",
    so the refresh skipped as "units not this deployment's" and reported them refreshed without
    ever running the out-of-process verifier."""
    from lhpc.core.probes.backends import CommandResult as CR
    from lhpc.core.service_base import ActionResult
    from lhpc.core.services import ControllerService

    svc, _fake = op_svc(units=True, invocation=True)
    _write_request(tmp_path, "normal")
    monkeypatch.setattr(ControllerService, "self_update_apply",
                        lambda self, *, force=False, stop_console=None: ActionResult(True, "applied", data={}))
    repaired = []
    monkeypatch.setattr(ControllerService, "self_update_repair_integration",
                        lambda self, *, restart=True: (repaired.append(restart),
                                                       ActionResult(False, "refused"))[1])
    seen = []
    # Production runs the verifier without the injected System on purpose (a FRESH interpreter);
    # the spy executes nothing and answers as a verifier that finds the units stale.
    monkeypatch.setattr("subprocess.run", lambda argv, *a, **k: (
        seen.append([str(x) for x in argv]), CR(1, "lhpc-web.service: modified_ours", ""))[1])
    res = svc.self_update_run_service()
    assert any("verify-set" in a for argv in seen for a in argv), seen
    assert res.ok is False and res.data.get("units_refreshed") is False
    assert "repair-integration" in res.summary
    assert repaired == [], "the helper's sandbox cannot write units: it verifies, it does not repair"


def test_a_failed_unit_refresh_makes_the_update_visibly_partial(op_svc, monkeypatch):
    """A failed refresh was stored only in ActionResult.data while ok stayed True, and the CLI
    renderer never shows that data — the operator saw a clean success."""
    from lhpc.core.service_base import ActionResult
    from lhpc.core.services import ControllerService

    svc, _fake = op_svc(_WEB_INACTIVE, invocation=False)
    monkeypatch.setattr(ControllerService, "self_update_apply",
                        lambda self, *, force=False, stop_console=None: ActionResult(True, "applied", data={}))
    monkeypatch.setattr(ControllerService, "_refresh_units_post_update",
                        lambda self: (False, "units still not canonical"))
    res = svc.self_update_apply_operator()
    assert res.ok is False
    assert res.data.get("reason") == "units-refresh-failed"
    assert res.data.get("units_refreshed") is False
    assert "repair-integration" in res.summary              # the command the operator is told to run
    assert res.next_commands == ["lhpc self-update --repair-integration"]


@pytest.mark.parametrize("path", ["operator", "one-click helper"])
def test_stale_units_after_an_applied_update_are_the_named_state_units_stale(
        tmp_path, op_svc, monkeypatch, path):
    """The checkout moved and the units could not be refreshed. Undoing that is not one existing
    operation (the old checkout, its venv and the config migrations already run), so it is the
    named state `units-stale`: journaled, shown by `status`, resolved by exactly one command —
    whose success clears it."""
    from lhpc.core.service_base import ActionResult
    from lhpc.core.services import ControllerService

    svc, _fake = op_svc(_WEB_INACTIVE, invocation=(path != "operator"))
    if path != "operator":
        _write_request(tmp_path, "normal")
    with monkeypatch.context() as faults:
        faults.setattr(ControllerService, "self_update_apply",
                       lambda self, *, force=False, stop_console=None: ActionResult(True, "applied", data={}))
        faults.setattr(ControllerService, "_refresh_units_post_update",
                       lambda self: (False, "units still not canonical"))
        res = (svc.self_update_apply_operator() if path == "operator"
               else svc.self_update_run_service())
        assert res.ok is False and "units-stale" in res.summary, res.summary
        assert res.next_commands == ["lhpc self-update --repair-integration"]
        assert svc.units_stale()                                      # journaled
        assert any("units-stale" in d and "lhpc self-update --repair-integration" in d
                   for d in svc.status().details), svc.status().details
    monkeypatch.setattr(ControllerService, "_repair_integration_steps",
                        lambda self, *, restart=True: ActionResult(False, "refused"))
    assert not svc.self_update_repair_integration(restart=False).ok
    assert svc.units_stale()                                      # a refused repair keeps the record
    monkeypatch.setattr(ControllerService, "_repair_integration_steps",
                        lambda self, *, restart=True: ActionResult(True, "repaired"))
    assert svc.self_update_repair_integration(restart=False).ok
    assert not svc.units_stale()
    assert not any("units-stale" in d for d in svc.status().details)




# The verdicts a box's check printed after `lhpc self-update --apply` from 0.12.10 to 0.13.3: the old
# code's repair left the 0.12.x units, the new code's verify-set read them as another release's.
_BOX_UNITS_DETAIL = ("units not canonical: lhpc-boot-restore.service: compatible; lhpc-nginx.service: "
                     "compatible; lhpc-web.service: compatible")


_RUNS, _SKIPPED = "boot restore runs on them until then", "boot restore is skipped until this is repaired"


@pytest.mark.parametrize("detail, says", [
    (_BOX_UNITS_DETAIL, _RUNS),
    ("units not canonical: lhpc-nginx.service: missing", _RUNS),        # the gate reads the web unit
    ("units not canonical: lhpc-web.service: modified_ours", _SKIPPED),
    ("units not canonical: lhpc-boot-restore.service: missing; lhpc-web.service: compatible", _SKIPPED),
    ("units not canonical: lhpc-boot-restore.service: foreign; lhpc-web.service: compatible", _SKIPPED),
    ("unit verification could not run: timed out", "boot restore may be skipped until this is repaired"),
    # a refused repair names only the unit that stopped it: not the check's list
    ("unit repair: not finished: lhpc-unit-repair.service: foreign", "boot restore may be skipped until this is repaired"),
])
def test_units_stale_says_what_boot_restore_does_with_those_units(op_svc, monkeypatch, detail, says):
    """units-stale said "boot restore is skipped until this is repaired" for every cause. Boot restore
    refuses only a web unit that is neither this release's nor another release's (the units-compatible
    gate), and cannot run without its own unit: on the box above it ran. Red before: "skipped" for all."""
    from lhpc.core.service_base import ActionResult
    from lhpc.core.services import ControllerService

    svc, _fake = op_svc(_WEB_INACTIVE, invocation=False)
    monkeypatch.setattr(ControllerService, "self_update_apply",
                        lambda self, *, force=False, stop_console=None: ActionResult(True, "applied", data={}))
    monkeypatch.setattr(ControllerService, "_refresh_units_post_update", lambda self: (False, detail))
    res = svc.self_update_apply_operator()
    assert res.ok is False and "units-stale" in res.summary, res.summary
    assert says in res.summary, res.summary
    assert sum(s in res.summary for s in (_RUNS, _SKIPPED, "may be skipped")) == 1, res.summary
    assert res.next_commands == ["lhpc self-update --repair-integration"]



def test_the_operations_row_states_the_rule_the_units_stale_message_follows():
    """docs/operations.md's units-stale row said boot restore is skipped unless the web unit is
    `compatible`; the cases above run it with only nginx missing and skip it with the web unit
    `compatible` but its own unit foreign. The row now names boot_restore_effect()'s verdicts.
    Red before: the row named `compatible` alone."""
    from pathlib import Path
    from lhpc.core.updater_units import COMPATIBLE, MODIFIED_OURS, OK
    row = next(line for line in (Path(__file__).resolve().parents[2] / "docs/operations.md").read_text()
               .splitlines() if line.startswith("| *units-stale* |"))
    assert f"while the web unit is `{OK}` or `{COMPATIBLE}`" in row
    assert f"its own unit is `{OK}`, `{COMPATIBLE}` or `{MODIFIED_OURS}`" in row
    assert "could not be checked it may be skipped" in row

_WEB_ACTIVE = {("systemctl", "--user", "is-active", "--quiet", "lhpc-web.service"):
               CommandResult(0, "", ""),
               ("systemctl", "--user", "stop", "lhpc-web.service"): CommandResult(0, "", ""),
               ("systemctl", "--user", "start", "lhpc-web.service"): CommandResult(0, "", "")}


@pytest.mark.parametrize("web", ["running", "stopped"])
def test_operator_apply_prints_what_it_did_not_steps_it_already_took(op_svc, monkeypatch, web):
    """`lhpc self-update --apply` in an operator shell stops the console, applies, syncs the venv
    and starts the console again — yet it printed the request path's advice: "Restart the web
    console to load the new version", the venv-sync command and the dependencies note, all for
    work it had just done (docs/backlog.md)."""
    from lhpc.core import selfupdate
    from lhpc.core.service_base import ActionResult
    from lhpc.core.services import ControllerService

    svc, _fake = op_svc(_WEB_ACTIVE if web == "running" else _WEB_INACTIVE, invocation=False)
    monkeypatch.setattr(ControllerService, "_web_answers", lambda self: True)   # the fake start brings the console up
    instr = selfupdate.restart_instructions(True, "/venv/bin/python -m pip install -e /repo")
    service_path_result = ActionResult(
        True, selfupdate.APPLIED_RESTART_MESSAGE,
        details=(instr["note"], "Restart the web console to load the new version:",
                 *("  " + c for c in instr["commands"]),
                 "Firewall integration will be refreshed automatically when the "
                 "console restarts under the new version."),
        next_commands=list(instr["commands"]),
        data={"restart": instr, "deps_changed": True})
    monkeypatch.setattr(ControllerService, "self_update_apply",
                        lambda self, *, force=False, stop_console=None: service_path_result)
    monkeypatch.setattr(ControllerService, "_refresh_units_post_update", lambda self: (True, ""))
    res = svc.self_update_apply_operator()
    text = "\n".join((res.summary, *res.details, *res.next_commands))
    assert res.ok, text
    assert "Restart the web console" not in text and "pip install" not in text, text
    assert "Dependencies changed" not in text, text
    assert res.next_commands == [], text
    assert res.summary == "Update applied.", text
    assert "Firewall integration will be refreshed" in text     # real information stays
    if web == "running":
        assert "The web console was restarted on the new version." in res.details
    else:
        assert "The web console is not running; it loads the new version when started." in res.details


def test_operator_apply_ending_units_stale_drops_the_advice_for_steps_it_took(op_svc, monkeypatch):
    """The same advice was still printed when the units refresh failed: on a box after 0.12.10 ->
    0.13.3 the units-stale result also said "run the venv sync command" and "stop the console (Ctrl-C)
    and re-run: lhpc web", although that command had synced the venv and restarted the console. The
    named state and its one command stay."""
    from lhpc.core import selfupdate
    from lhpc.core.service_base import ActionResult
    from lhpc.core.services import ControllerService

    svc, _fake = op_svc(_WEB_ACTIVE, invocation=False)
    monkeypatch.setattr(ControllerService, "_web_answers", lambda self: True)   # the fake start brings the console up
    instr = selfupdate.restart_instructions(True, "/venv/bin/python -m pip install -e /repo")
    monkeypatch.setattr(ControllerService, "self_update_apply", lambda self, *, force=False, stop_console=None: ActionResult(
        True, selfupdate.APPLIED_RESTART_MESSAGE,
        details=(instr["note"], "Restart the web console to load the new version:",
                 *("  " + c for c in instr["commands"])),
        next_commands=list(instr["commands"]), data={"restart": instr, "deps_changed": True}))
    monkeypatch.setattr(ControllerService, "_refresh_units_post_update",
                        lambda self: (False, _BOX_UNITS_DETAIL))
    res = svc.self_update_apply_operator()
    text = "\n".join((res.summary, *res.details, *res.next_commands))
    assert res.ok is False and "units-stale" in res.summary, text
    assert "pip install" not in text and "Dependencies changed" not in text, text
    assert "Restart the web console" not in text and "lhpc web" not in text, text
    assert "The web console was restarted on the new version." in res.details
    assert res.next_commands == ["lhpc self-update --repair-integration"]


def test_operator_apply_whose_venv_sync_failed_keeps_the_sync_advice(op_svc, monkeypatch):
    """The other side of the rule above: a sync that FAILED was not a step taken, so its advice stays."""
    from lhpc.core import selfupdate
    from lhpc.core.probes.backends import CommandResult as CR
    from lhpc.core.service_base import ActionResult
    from lhpc.core.services import ControllerService

    svc, _fake = op_svc(_WEB_ACTIVE, invocation=False)
    monkeypatch.setattr(ControllerService, "_web_answers", lambda self: True)   # the fake start brings the console up
    instr = selfupdate.restart_instructions(True, "/venv/bin/python -m pip install -e /repo")
    monkeypatch.setattr(ControllerService, "self_update_apply", lambda self, *, force=False, stop_console=None: ActionResult(
        True, selfupdate.APPLIED_RESTART_MESSAGE, details=(instr["note"],),
        data={"restart": instr, "deps_changed": True}))
    monkeypatch.setattr(selfupdate, "venv_sync", lambda *a, **k: CR(1, "", "no index"))
    res = svc.self_update_apply_operator()
    assert res.ok is False and res.data.get("venv_sync_failed"), res.summary
    assert instr["note"] in res.details


# --- the one-click helper and the reset+clean-failed partial (audit P1.3 round 1, finding 1) -----

def _partial_svc(tmp_path, monkeypatch, op_svc):
    from lhpc.core.services import ActionResult, ControllerService
    svc, fake = op_svc(units=True, invocation=True)
    msg = ("Update aligned to upstream, but some untracked files could NOT be removed "
           "— delete them manually, then restart the console.")
    monkeypatch.setattr(ControllerService, "self_update_apply",
                        lambda self, *, force=False, stop_console=None: ActionResult(
                            False, msg, details=("cannot unlink 'x'",),
                            data={"cleanup_failed": True, "cleanup_error": "cannot unlink 'x'",
                                  "message": msg}))
    pip = next(k for k in fake.commands if k[1:4] == ("-m", "pip", "install"))
    _write_request(tmp_path, "overwrite")
    return svc, fake, pip


def test_run_service_cleanup_partial_still_syncs_and_refreshes(tmp_path, monkeypatch, op_svc):
    svc, fake, pip = _partial_svc(tmp_path, monkeypatch, op_svc)
    refreshed = []
    monkeypatch.setattr(type(svc), "_refresh_units_post_update",
                        lambda self: (refreshed.append(1), (True, "ok"))[1])
    res = svc.self_update_run_service()
    assert list(pip) in fake.calls and refreshed == [1]            # the checkout DID advance
    assert not res.ok and res.data.get("cleanup_failed")            # still a truthful partial
    assert selfupdate.status_view(svc._paths)["last_apply"]["ok"] is False


def test_run_service_cleanup_partial_then_a_failed_sync_keeps_both_remedies(tmp_path, monkeypatch, op_svc):
    # Composition note: a later failure must not drop the "delete the leftovers" remedy.
    svc, fake, pip = _partial_svc(tmp_path, monkeypatch, op_svc)
    fake.commands[pip] = CommandResult(returncode=1, stdout="", stderr="boom")
    res = svc.self_update_run_service()
    assert not res.ok and res.data.get("venv_sync_failed") and res.data.get("cleanup_failed")
    assert "venv-unsynced" in res.summary and "untracked files" in res.summary


def test_run_service_cleanup_partial_does_not_ask_for_a_restart_systemd_does(tmp_path, monkeypatch, op_svc):
    # Audit P1.3 round 2 note: the helper unit restarts lhpc-web on success AND failure, so the
    # inherited "then restart the console" would ask for a restart that already happened.
    svc, fake, pip = _partial_svc(tmp_path, monkeypatch, op_svc)
    monkeypatch.setattr(type(svc), "_refresh_units_post_update", lambda self: (True, "ok"))
    res = svc.self_update_run_service()
    assert not res.ok and res.data.get("cleanup_failed")
    assert "delete them manually" in res.summary and "restarts automatically" in res.summary
    assert "then restart the console" not in res.summary
    assert "restarts automatically" in selfupdate.status_view(svc._paths)["last_apply"]["summary"]


# ---- refusal remedies: the behavioural twins of repo/test_refusal_remedy.py's guards ----------


def _identity_svc(tmp_path, monkeypatch, reason):
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService

    svc = ControllerService(system=FakeSystem(cmdlines_data={}).system,
                            paths=Paths(runtime_root=tmp_path))
    verdict = {"status": "unsafe", "ok": False, "reason": reason}
    # Stubbed collaborators: the live identity probe (it needs a real self-hosted checkout), the
    # job/auto-install/HMAC scan, and (trigger) the managed-unit gates in front of the cached
    # verdict; the refusal under test is the identity gate behind them.
    monkeypatch.setattr(ControllerService, "controller_identity_live", lambda self: verdict)
    monkeypatch.setattr(ControllerService, "_self_update_blockers", lambda self: None)
    monkeypatch.setattr(ControllerService, "updater_integration", lambda self: {"status": "ok"})
    monkeypatch.setattr(ControllerService, "self_update_status",
                        lambda self: {"available": True, "identity": verdict})
    monkeypatch.setenv("INVOCATION_ID", "test")
    return svc


@pytest.mark.contract
@pytest.mark.parametrize("entry", ["apply", "trigger"])
@pytest.mark.parametrize("cause", sorted(IDENTITY_CAUSES))
def test_unsafe_identity_refusal_names_the_remedy_for_its_cause(tmp_path, monkeypatch, cause,
                                                                entry):
    """`lhpc self-update --apply` (and the console's update button) on a checkout whose identity
    is unsafe — measured on a Pi Zero 2 W with a checkout left in detached HEAD: the refusal names
    the command that fixes that cause, or says there is nothing to run and who restores it."""
    reason, command = IDENTITY_CAUSES[cause]
    svc = _identity_svc(tmp_path, monkeypatch, reason)
    res = svc.self_update_apply() if entry == "apply" else svc.self_update_trigger()
    assert not res.ok and res.data.get("identity_unsafe")
    assert reason in res.summary
    if command is None:
        assert res.next_commands == []
        assert any(d.strip().startswith(NOTHING_TO_RUN.strip()) and "install.sh" in d    # rule-10: a sentence's opening; the result carries no typed field
                   for d in res.details)
    else:
        remote = svc.controller().remote
        assert res.next_commands == [command.format(root=tmp_path, remote=remote),
                                     "lhpc self-update --apply"]


@pytest.mark.contract
@pytest.mark.parametrize("entry", ["apply", "trigger"])
def test_writable_runtime_root_refusal_names_chmod_of_the_runtime_root(tmp_path, monkeypatch,
                                                                       entry):
    """A runtime root others can write: the refusal names `chmod go-w` of the runtime root
    itself, not of `src` or the checkout."""
    svc = _identity_svc(tmp_path, monkeypatch, "runtime root is group/other-writable")
    res = svc.self_update_apply() if entry == "apply" else svc.self_update_trigger()
    assert not res.ok and res.data.get("identity_unsafe")
    assert res.next_commands == [f"chmod go-w {tmp_path}", "lhpc self-update --apply"]


@pytest.mark.contract
@pytest.mark.parametrize("entry", ["apply", "trigger"])
def test_writable_checkout_refusal_names_chmod_of_the_checkout(tmp_path, monkeypatch, entry):
    """A checkout others can write: the refusal names `chmod go-w` of the checkout."""
    svc = _identity_svc(tmp_path, monkeypatch, "checkout is group/other-writable")
    res = svc.self_update_apply() if entry == "apply" else svc.self_update_trigger()
    assert not res.ok and res.data.get("identity_unsafe")
    assert res.next_commands == [f"chmod go-w {tmp_path}/src/loraham-pi-control",
                                 "lhpc self-update --apply"]


_GIT_ENV = {
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e", "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@e", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null",
    "GIT_TERMINAL_PROMPT": "0", "HOME": "/nonexistent", "PATH": "/usr/bin:/bin",
    "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "maintenance.autoDetach", "GIT_CONFIG_VALUE_0": "false",
}


@pytest.mark.contract
@pytest.mark.parametrize("origin, command", [
    (None, "remote add origin"),
])
def test_live_identity_refuses_a_checkout_without_origin(tmp_path, monkeypatch, origin, command):
    """`lhpc self-update --apply` on a real self-hosted checkout with no origin: refused, and the
    refusal names `git remote add`. (Any origin is accepted and named: test_selfupdate_origin.py.)"""
    import os
    import subprocess

    import lhpc
    from lhpc.core import selfupdate
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import RealSystem
    from lhpc.core.services import ControllerService

    def git(*args):
        subprocess.run(["git", *args], cwd=co, env=_GIT_ENV, check=True, capture_output=True)

    co = tmp_path / "src" / "loraham-pi-control"
    (co / "lhpc").mkdir(parents=True)
    (co / "lhpc" / "__init__.py").write_text("")
    for d in (tmp_path, tmp_path / "src", co):
        os.chmod(d, 0o700)
    git("init", "-q")
    git("checkout", "-q", "-b", "main")
    git("add", "-A")
    git("commit", "-q", "-m", "seed")
    if origin:
        git("remote", "add", "origin", origin)
    monkeypatch.setattr(selfupdate, "repo_root", lambda: co)
    monkeypatch.setattr(lhpc, "__file__", str(co / "lhpc" / "__init__.py"))
    monkeypatch.setattr(ControllerService, "_self_update_blockers", lambda self: None)
    svc = ControllerService(system=RealSystem(), paths=Paths(runtime_root=tmp_path))
    res = svc.self_update_apply()
    assert not res.ok and res.data.get("identity_unsafe")
    assert res.next_commands == [f"git -C {co} {command} {svc.controller().remote}",
                                 "lhpc self-update --apply"]
