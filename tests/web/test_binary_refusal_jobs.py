"""The console's detached CLI jobs and their child: the typed `none_compatible` refusal travels from the web
install job to the console (the job result's `refusal` field), and the web client's Build runs as
`lhpc build meshtastic-web --web-result …` (its line kept, its gates, its log, its banner)."""
import os

import pytest

from lhpc.core import jobresult, jobs, procident
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.service_base import ActionResult
from lhpc.core.services import ControllerService


def _svc(tmp_path):
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    svc.bootstrap(apply=True)
    return svc


def _child(tmp_path, monkeypatch, install_result, *, dep_gate_blocked=False, extra=()):
    """Run the real web install CHILD (`lhpc install … --web-result`) against a stubbed install."""
    from lhpc.adapters.cli import main as cli_main
    svc = _svc(tmp_path)
    aid, web = "c" * 32, "install-daemon.log"
    ident = procident.proc_identity(os.getpid())
    assert jobs.write_job_marker(svc._paths, web, os.getpid(), "daemon", "install", ident=ident,
                                 attempt_id=aid)
    assert jobresult.reserve(svc._paths, web, aid, "install", "daemon", "daemon", [])
    seen = {}

    def fake_install(self, stack_id=None, apply=False, source="pinned", on_admit=None, **kw):
        seen.update(kw)
        if apply and on_admit:
            on_admit()
        return install_result
    monkeypatch.setattr(ControllerService, "install", fake_install)
    monkeypatch.setattr(cli_main, "_print_install_dep_gate",
                        lambda svc, stack, check=False, source="": dep_gate_blocked)
    monkeypatch.setattr(cli_main, "ControllerService", lambda: svc)
    monkeypatch.setenv("LHPC_WEBJOB_GATE_TIMEOUT_S", "0.5")
    source = "pinned" if dep_gate_blocked else "binary"
    cli_main.main(["install", "daemon", "--yes", "--source", source, "--web-result", web,
                   "--attempt-id", aid, *extra])
    return jobresult._read_raw(svc._paths, web), seen


@pytest.mark.needs_session                 # the job marker carries this process's identity
def test_web_install_job_result_carries_the_typed_refusal(tmp_path, monkeypatch):
    res = ActionResult(False, "Binary install of 'daemon' refused",
                       data={"binary_failed": True, "binary_refusal": "none_compatible"})
    d, _seen = _child(tmp_path, monkeypatch, res)
    assert d["state"] == "failed"
    assert d["refusal"] == "none_compatible"


@pytest.mark.needs_session                 # the job marker carries this process's identity
def test_a_generic_install_failure_carries_no_refusal(tmp_path, monkeypatch):
    d, _seen = _child(tmp_path, monkeypatch,
                      ActionResult(False, "download failed", data={"binary_failed": True}))
    assert d["state"] == "failed" and "refusal" not in d


@pytest.mark.needs_session                 # the job marker carries this process's identity
def test_web_install_dep_gate_blocked_terminalizes_without_refusal(tmp_path, monkeypatch):
    d, _seen = _child(tmp_path, monkeypatch, ActionResult(True, "x"), dep_gate_blocked=True)
    assert d["state"] == "failed" and "refusal" not in d


def test_spawn_web_job_puts_no_override_on_the_install_argv(tmp_path, monkeypatch):
    monkeypatch.setattr(ControllerService, "binary_target", lambda self: "aarch64-trixie")
    svc = _svc(tmp_path)
    seen = {}

    def _spawn(self, name, argv, cwd, env=None):
        seen["argv"] = list(argv)
        return None, None                          # "could not start": the argv is what we check
    monkeypatch.setattr(type(svc._lifecycle()), "spawn_job", _spawn)
    svc.spawn_web_job("install", "daemon", source="binary")
    assert not any(a.startswith("--accept-pin-mismatch") for a in seen["argv"])  # rule-10: the option and its =value form are both absent


@pytest.mark.needs_session                 # the job marker carries this process's identity
def test_the_jobs_refusal_is_read_back_for_the_stack(tmp_path, monkeypatch):
    res = ActionResult(False, "Binary install of 'daemon' refused",
                       data={"binary_failed": True, "binary_refusal": "none_compatible"})
    _child(tmp_path, monkeypatch, res)
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    assert svc.binary_install_refusal("daemon") is True


# ---- the web client's console Build: the CLI child `lhpc build meshtastic-web --web-result …` ----

_WEB_LOG, _WEB_AID, _MTD = "build-meshtastic-web.log", "d" * 32, "a" * 40


def _web_box(tmp_path, monkeypatch, binary_receipt, line):
    """A box with meshtasticd from a binary (commit _MTD) and a web client recorded on `line`."""
    from lhpc.core import web_client
    monkeypatch.setattr(ControllerService, "binary_target", lambda self: "aarch64-trixie")
    svc = _svc(tmp_path)
    binary_receipt(svc, "meshtastic", commits=dict.fromkeys(svc.binary_spec("meshtastic").covers, _MTD))
    (tmp_path / web_client.ROOT_REL).mkdir(parents=True, exist_ok=True)
    web_client.write_provenance(svc._paths, {"web_version": "2.7.1", "selector": line, "meshtasticd": ""})
    return svc


def _web_calls(svc, monkeypatch, fetch=lambda: None, install_ok=True):
    """web_client.install and Lifecycle.build stubbed (real signatures); each call is recorded with the
    attempt's state at that moment."""
    from lhpc.core import web_client
    from lhpc.core.jobs import JobResult, JobState
    from lhpc.core.lifecycle import Lifecycle
    calls = []

    def install(svc_, selector_="", apply=False):
        calls.append(("install", selector_, apply, jobresult.read_one(svc._paths, _WEB_LOG)["state"]))
        return ActionResult(install_ok, f"Installed the web client ({selector_})." if install_ok
                            else "Could not install the web client: index unreachable.")

    def build(self, comp, timeout=None, log_base=None, redactor=None, should_cancel=None,
              on_log_open=None, marker_extra="", inputs=None, rev=None):
        calls.append(("build", comp.id))
        fetch()
        return JobResult(name=f"build-{comp.id}", state=JobState.SUCCEEDED, returncode=0, log_path="")
    monkeypatch.setattr(web_client, "install", install)
    monkeypatch.setattr(Lifecycle, "build", build)
    return calls


def _build_child(svc, monkeypatch, web=_WEB_LOG):
    """The real build CHILD after what its parent leaves: the job marker + the reserved attempt, under `web`."""
    from lhpc.adapters.cli import main as cli_main
    ident = procident.proc_identity(os.getpid())
    assert jobs.write_job_marker(svc._paths, web, os.getpid(), "meshtastic-web", "build", ident=ident,
                                 attempt_id=_WEB_AID)
    assert jobresult.reserve(svc._paths, web, _WEB_AID, "build", "meshtastic-web", "meshtastic", [])
    monkeypatch.setattr(cli_main, "ControllerService", lambda: svc)
    monkeypatch.setenv("LHPC_WEBJOB_GATE_TIMEOUT_S", "0.5")
    return cli_main.main(["build", "meshtastic-web", "--yes", "--web-result", web, "--attempt-id", _WEB_AID])


@pytest.mark.needs_session                 # the job marker carries this process's identity
def test_the_web_build_child_keeps_a_recorded_stable_line(tmp_path, monkeypatch, binary_receipt):
    """A recorded stable client is re-installed (not the pin fetched), admitted before it is."""
    svc = _web_box(tmp_path, monkeypatch, binary_receipt, "stable")
    calls = _web_calls(svc, monkeypatch)
    assert _build_child(svc, monkeypatch) == 0
    assert calls == [("install", "stable", True, "running")]
    assert jobresult.read_one(svc._paths, _WEB_LOG)["state"] == "done"


@pytest.mark.needs_session                 # the job marker carries this process's identity
def test_a_failed_web_build_childs_banner_names_its_log_and_the_retry(tmp_path, monkeypatch, binary_receipt):
    """The banner of a failed console Build of the web client: no stored cause word (the log, which holds
    web_client.install's message, is the cause), then the exact retry and its log."""
    svc = _web_box(tmp_path, monkeypatch, binary_receipt, "stable")
    _web_calls(svc, monkeypatch, install_ok=False)
    assert _build_child(svc, monkeypatch) == 1
    rec = jobresult.read_one(svc._paths, _WEB_LOG)
    assert (rec["state"], rec["detail"]) == ("failed", "")
    head = svc._JOB_HINT[("build", "failed")]                # the static hint, computed (its wording is not asserted)
    assert [(t["state"], t["hint"]) for t in svc.running_tasks() if t.get("log") == _WEB_LOG] == [
        ("failed", f"{head} Retry: lhpc build meshtastic-web --yes — log: logs/build-meshtastic-web.log")]


@pytest.mark.needs_session                 # the job marker carries this process's identity
def test_the_web_build_child_records_the_binary_line_paired_with_meshtasticd(tmp_path, monkeypatch, binary_receipt):
    """A binary build records its line and the installed meshtasticd, so the row does not read unproven."""
    from lhpc.core import web_client
    svc = _web_box(tmp_path, monkeypatch, binary_receipt, "binary")
    assert web_client.daemon_commit(svc) == _MTD
    calls = _web_calls(svc, monkeypatch)
    assert _build_child(svc, monkeypatch) == 0
    assert calls == [("build", "meshtastic-web")]
    prov = web_client.read_provenance(svc._paths)
    assert (prov["selector"], prov["meshtasticd"]) == ("binary", _MTD)
    assert web_client.state(prov, web_client.pin(web_client.component(svc))[0], _MTD)[1] is False


@pytest.mark.needs_session                 # the job marker carries this process's identity
def test_the_web_build_child_refuses_a_result_not_bound_to_its_target(tmp_path, monkeypatch, binary_receipt):
    """Its own tracked attempt under another target's result name: refused, nothing run, never admitted."""
    svc = _web_box(tmp_path, monkeypatch, binary_receipt, "stable")
    calls = _web_calls(svc, monkeypatch)
    assert _build_child(svc, monkeypatch, web="build-meshtastic.log") == 3
    assert calls == []
    assert jobresult.read_one(svc._paths, "build-meshtastic.log")["state"] == "starting"


@pytest.mark.needs_session                 # the job marker carries this process's identity
def test_the_web_build_childs_log_is_the_step_then_its_result(tmp_path, monkeypatch, binary_receipt):
    """The child's stdout and the fetch step share logs/build-meshtastic-web.log: the step truncates it,
    then the child appends its rendered result — nothing printed before the step, nothing lost after."""
    import contextlib
    import io

    from lhpc.adapters.cli import main as cli_main
    from lhpc.core import runtime_fs
    svc = _web_box(tmp_path, monkeypatch, binary_receipt, "binary")
    path = svc._paths.under("logs", _WEB_LOG)

    def fetch():                                   # what the step does to its log (jobs.py open_log_truncate)
        with runtime_fs.open_log_truncate(svc._paths, path) as fh:
            fh.write("fetched\n")
    _web_calls(svc, monkeypatch, fetch)
    real, results = ControllerService.build, []

    def build(self, *a, **kw):
        results.append(real(self, *a, **kw))
        return results[-1]
    monkeypatch.setattr(ControllerService, "build", build)
    out = io.TextIOWrapper(runtime_fs.open_log_append(svc._paths, path), write_through=True)   # PYTHONUNBUFFERED
    with out, contextlib.redirect_stdout(out):
        assert _build_child(svc, monkeypatch) == 0
    rendered = io.StringIO()
    with contextlib.redirect_stdout(rendered):
        cli_main._render(results[0])
    assert path.read_text().splitlines() == ["fetched", *rendered.getvalue().splitlines()]
