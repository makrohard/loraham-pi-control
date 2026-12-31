"""Tests for CLI output and exit behaviour."""

from __future__ import annotations

import os
import re
import select
import signal
import subprocess
import sys

import pytest

from lhpc.adapters.cli.main import main
from lhpc.core.assets import asset_text
from lhpc.core.services import ActionResult, ControllerService

import repo_paths


@pytest.mark.contract
def test_list_exits_zero(capsys):
    assert main(["list"]) == 0
    assert "stacks defined" in capsys.readouterr().out


@pytest.mark.contract
def test_status_exits_zero_even_when_services_stopped(capsys):
    # Probing succeeded -> success, even though nothing is installed/running here.
    assert main(["status"]) == 0
    out = capsys.readouterr().out
    assert "Status collected" in out


@pytest.mark.contract
def test_status_unknown_stack_exits_one(capsys):
    assert main(["status", "does-not-exist"]) == 1


@pytest.mark.contract
def test_explain_shows_the_managed_tx_requirement(capsys):
    assert main(["explain", "meshcom"]) == 0
    assert "requirement = MANAGED" in capsys.readouterr().out


def test_status_versions_exits_zero(capsys):
    assert main(["status", "--versions"]) == 0
    assert "Source/lane status" in capsys.readouterr().out


def test_update_shows_plan(capsys):
    assert main(["update", "daemon"]) == 0
    out = capsys.readouterr().out
    assert "Update plan" in out and "refresh" in out


@pytest.mark.contract
def test_install_plan_is_dry_run(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path / "rt"))
    main(["bootstrap", "--yes"])
    capsys.readouterr()
    # Nothing installed -> install plans adoptions but does not act without --yes.
    # (explicit --source: `daemon` now DEFAULTS to the binary channel, whose plan is a
    # download plan — the source-adoption plan is what this test is about)
    assert main(["install", "daemon", "--check", "--source", "pinned"]) == 0
    assert "Install" in capsys.readouterr().out


def test_hmac_disable_cli_needs_confirm_phrase(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path / "rt"))
    main(["bootstrap", "--yes"])
    capsys.readouterr()
    phrase = ControllerService.HMAC_DISABLE_CONFIRM
    # dry-run (no --yes) instructs the phrase, does not apply
    assert main(["hmac", "disable", "meshcom"]) == 0
    assert phrase in capsys.readouterr().out
    # --yes alone no longer disables — the service gate refuses
    assert main(["hmac", "disable", "meshcom", "--yes"]) == 1
    assert phrase in capsys.readouterr().out
    # the correct phrase plumbs confirm=True into the foreground apply
    seen = {}
    monkeypatch.setattr(ControllerService, "hmac_apply_cli",
                        lambda self, sid, action, emit, confirm=False: seen.update(confirm=confirm) or 0)
    assert main(["hmac", "disable", "meshcom", "--yes", "--confirm-phrase", phrase]) == 0
    assert seen == {"confirm": True}


def test_cli_generic_config_cannot_set_password_file(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path / "rt"))
    main(["bootstrap", "--yes"])
    capsys.readouterr()
    assert main(["config", "meshcom", "password_file", ""]) == 1
    out = capsys.readouterr().out
    assert "HMAC" in out and "Enable/Disable/Renew" in out       # directed to the managed flow


def test_repair_and_rollback_are_not_commands(monkeypatch):
    # These verbs were removed (reinstall/update instead) -> argparse rejects them.
    import pytest
    for verb in ("repair", "rollback"):
        with pytest.raises(SystemExit):
            main([verb, "daemon"])


@pytest.mark.contract
def test_start_plan_is_dry_run_without_yes(tmp_path, monkeypatch, capsys):
    # Nothing installed in a fresh runtime root -> start plans nothing and does
    # not error or transmit.
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path / "rt"))
    main(["bootstrap", "--yes"])
    capsys.readouterr()
    assert main(["stack", "start", "daemon@r1"]) == 0
    assert "Run plan" in capsys.readouterr().out


def test_ctrl_c_ends_a_command_with_one_line_and_exit_130(tmp_path, monkeypatch, capsys):
    # Ctrl-C while a verb runs: every `finally` below has already run; the operator gets one line
    # naming where to look, never a Python traceback.
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path / "rt"))
    main(["bootstrap", "--yes"])
    capsys.readouterr()

    def _interrupted(self, *a, **k):                        # noqa: ANN001, ANN002, ANN003
        raise KeyboardInterrupt
    monkeypatch.setattr(ControllerService, "start", _interrupted)
    assert main(["stack", "start", "daemon@r1", "--yes"]) == 130
    err = capsys.readouterr().err
    assert "lhpc status" in err and "Traceback" not in err and len(err.splitlines()) == 1


@pytest.mark.parametrize("before, rc", [(signal.SIG_DFL, 130), (signal.SIG_IGN, 0)], ids=["terminal", "nohup"])
def test_a_lost_terminal_ends_a_command_as_ctrl_c_does(monkeypatch, before, rc):
    # SIGHUP's own default ends the process at once: no `finally`, and the running step goes on alone.
    cleaned = []

    def hang_up(self):
        assert signal.getsignal(signal.SIGHUP) is not signal.SIG_DFL     # its default would end this test run
        try:
            signal.raise_signal(signal.SIGHUP)
        finally:
            signal.raise_signal(signal.SIGHUP)     # a dropped session sends two: the clean-up outlives the second
            cleaned.append(True)
        return ActionResult(True, "listed")
    monkeypatch.setattr(ControllerService, "list_stacks", hang_up)
    was = signal.signal(signal.SIGHUP, before)
    try:
        assert main(["list"]) == rc and cleaned
    finally:
        signal.signal(signal.SIGHUP, was)


def _in_a_terminal_that_is_lost(child, *args):
    """The exit code of `child`, run as the leader of a real terminal's session with the command line's hang-up handler
    set; the terminal is closed at its word "ready"."""
    start = """if True:
        import fcntl, signal, sys, termios
        from lhpc.adapters.cli import main
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)
        signal.signal(signal.SIGHUP, signal.SIG_DFL)        # ignored when the tests run under nohup
        main._hang_up_as_ctrl_c()
    """
    terminal, tty = os.openpty()
    run = subprocess.Popen([sys.executable, "-c", start + child, *args], stdin=tty, stdout=tty, stderr=tty,
                           start_new_session=True)
    os.close(tty)
    try:
        with open(terminal, "rb", buffering=0) as seen:     # its end closes the terminal, as the SSH server does
            said = b""
            while b"ready" not in said:
                assert select.select([seen], [], [], 30)[0], said
                said += seen.read(100)
        return run.wait(timeout=30)
    finally:
        run.kill()
        run.wait()


@pytest.mark.wallclock("a real child waits for the signal of its closed terminal")
def test_a_lost_terminal_asks_an_apply_run_to_cancel_and_lets_it_report(tmp_path):
    # An apply run handles Ctrl-C itself: it stops at the next safe point and then writes how it ended.
    child = """
        import time
        from lhpc.core.abortflag import AbortFlag
        abort = AbortFlag()
        signal.signal(signal.SIGINT, abort.request)
        print("ready", flush=True)
        while not abort.requested():
            time.sleep(0.01)
        print("stopping", flush=True)
        print("stopping", file=sys.stderr, flush=True)
        open(sys.argv[1], "w").write("cancelled")
    """
    end = tmp_path / "end"
    assert _in_a_terminal_that_is_lost(child, str(end)) == 0 and end.read_text() == "cancelled"


@pytest.mark.parametrize("ctrl_c, step, ends", [(False, 3, 3), (True, 0, 130)], ids=["failed step", "after Ctrl-C"])
def test_a_terminal_lost_during_the_package_steps_does_not_break_what_comes_after_them(tmp_path, ctrl_c, step, ends):
    # The hang-up is held back there; how the update ended is still said, to a terminal that is gone.
    child = """
        import os
        from lhpc.core import selfupdate
        from lhpc.core.probes.backends import CommandResult
        end, ctrl_c, step = sys.argv[1], sys.argv[2] == "True", int(sys.argv[3])
        came, note = os.pipe()
        os.set_blocking(note, False)
        class Steps:
            def run(self, argv, timeout):
                if ctrl_c:
                    signal.raise_signal(signal.SIGINT)
                signal.set_wakeup_fd(note)
                print("ready", flush=True)
                os.read(came, 1)                            # the hang-up has arrived
                return CommandResult(step, "", "")
        selfupdate.venv_sync_argvs = lambda python, root: [["pip"]]
        try:
            rc = selfupdate.venv_sync(Steps(), sys.executable, ".", 60.0).returncode
        except KeyboardInterrupt:
            rc = 130
        print("how it ended", flush=True)
        print("how it ended", file=sys.stderr, flush=True)
        open(end, "w").write("said")
        sys.exit(rc)
    """
    end = tmp_path / "end"
    assert _in_a_terminal_that_is_lost(child, str(end), str(ctrl_c), str(step)) == ends and end.read_text() == "said"


def test_help_topic(capsys):
    assert main(["help", "safety"]) == 0
    assert "never auto-enables TX" in capsys.readouterr().out


def test_the_top_level_help_hides_internal_commands(capsys):
    with pytest.raises(SystemExit) as done:
        main(["--help"])
    out = capsys.readouterr().out
    # red-before (Python 3.11-3.14): "==SUPPRESS==" printed behind _stack-start, _webserver-rerender, _gps-bridge
    assert done.value.code == 0 and out.startswith("usage: lhpc") and "==SUPPRESS==" not in out
    assert not [name for name in ("_stack-start", "_webserver-rerender", "_gps-bridge") if name in out]


@pytest.mark.contract
def test_bootstrap_and_install_check(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path / "rt"))
    # This test exercises bootstrap ordering, not the dep gate — neutralise the gate so the outcome
    # doesn't depend on which apt packages this host happens to have.
    monkeypatch.setattr(ControllerService, "install_dep_gate", lambda self, t, source="": {"block": [], "warn": []})
    assert main(["bootstrap", "--yes"]) == 0
    assert (tmp_path / "rt" / "src").is_dir()      # start/ retired (no wrappers)
    capsys.readouterr()
    # install --check is a dry run (no copying); must succeed and plan adoptions.
    assert main(["install", "--check"]) == 0
    out = capsys.readouterr().out
    assert "planned" in out or "change(s) planned" in out


@pytest.mark.contract
def test_install_requires_bootstrap_first(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path / "absent"))
    # Neutralise the dep gate (host-independent): this asserts bootstrap ordering, not the gate.
    monkeypatch.setattr(ControllerService, "install_dep_gate", lambda self, t, source="": {"block": [], "warn": []})
    assert main(["install", "--check"]) == 1
    assert "bootstrap" in capsys.readouterr().out.lower()


@pytest.mark.contract
def test_install_gate_reports_on_check_but_refuses_on_apply(tmp_path, monkeypatch, capsys):
    # N-2: the dep gate must not preempt the bootstrap precondition or the --check plan. With one
    # mandatory dep stubbed missing:
    #  (i)  unbootstrapped + --check -> the bootstrap plan still renders (gate does not preempt);
    #  (ii) bootstrapped + --check   -> BOTH the blocked report AND the plan render, rc != 0;
    #  (iii) bootstrapped, apply     -> hard refusal, rc 1, and svc.install is never invoked.
    monkeypatch.setattr(ControllerService, "install_dep_gate",
                        lambda self, t, source="": {"block": [{"what": "socat",
                                                    "install": "sudo apt install -y socat"}],
                                         "warn": []})

    # (i) unbootstrapped: the plan (bootstrap message) wins; the gate is only reported.
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path / "absent"))
    assert main(["install", "--check"]) == 1
    out = capsys.readouterr().out
    assert "bootstrap" in out.lower()                       # gate did not preempt the plan
    assert "Install is blocked" in out                      # gate reported, not "Refusing"

    # (ii) bootstrapped: --check renders the plan AND reports the block; rc reflects the block.
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path / "rt"))
    assert main(["bootstrap", "--yes"]) == 0
    capsys.readouterr()
    assert main(["install", "--check"]) == 1
    out = capsys.readouterr().out
    assert "Install is blocked" in out and "socat" in out   # the blocked report
    assert "planned" in out or "change(s) planned" in out   # AND the rendered plan

    # (iii) apply path: hard refusal before anything runs — svc.install must never be called.
    called = {"n": 0}
    def _boom(self, *a, **k):                               # noqa: ANN001, ANN002, ANN003
        called["n"] += 1
        raise AssertionError("svc.install must not run when the gate blocks the apply path")
    monkeypatch.setattr(ControllerService, "install", _boom)
    capsys.readouterr()
    assert main(["install"]) == 1
    out = capsys.readouterr().out
    assert "Refusing to install" in out
    assert called["n"] == 0


def test_self_update_check_cli(capsys, monkeypatch):
    from lhpc.core.services import ControllerService, ActionResult
    monkeypatch.setattr(ControllerService, "self_update_check",
                        lambda self: ActionResult(True, "Update available — upstream abc123 (v9.9)."))
    assert main(["self-update"]) == 0
    assert "Update available" in capsys.readouterr().out


def test_the_helper_runs_under_the_units_budget_and_only_there(capsys, monkeypatch):
    """`--run-service` runs the helper under ONE budget, the unit's TimeoutStartSec less a margin: inside it a
    step is clipped to what is left; outside the helper (the operator's shell) nothing is."""
    import types
    from lhpc.core import selfupdate
    from lhpc.core.services import ControllerService, ActionResult
    seen = {}
    def fake(key):
        def run(self, **k):
            seen[key] = selfupdate.clip(10_000.0)
            return ActionResult(True, "done")
        return run
    monkeypatch.setattr(selfupdate, "time", types.SimpleNamespace(monotonic=lambda: 1000.0, time=selfupdate.time.time))
    monkeypatch.setattr(ControllerService, "self_update_run_service", fake("helper"))
    monkeypatch.setattr(ControllerService, "self_update_apply_operator", fake("operator"))
    monkeypatch.setenv("INVOCATION_ID", "test")
    assert main(["self-update", "--run-service"]) == 0
    monkeypatch.delenv("INVOCATION_ID")
    assert main(["self-update", "--apply", "--yes"]) == 0
    assert seen == {"helper": selfupdate.helper_budget_s(), "operator": 10_000.0}, seen   # a still clock: exact
    assert selfupdate.clip(10_000.0) == 10_000.0                       # the budget ends with the helper


def test_self_update_run_service_cli_plumbing(capsys, monkeypatch):
    """`--run-service` (called by the updater unit) dispatches to self_update_run_service with
    NO arguments — the normal/overwrite mode is read from the claimed request marker, not a flag."""
    from lhpc.core.services import ControllerService, ActionResult
    called = {}
    def fake_run(self):
        called["ran"] = True
        return ActionResult(True, "Update applied; console back.")
    monkeypatch.setattr(ControllerService, "self_update_run_service", fake_run)
    monkeypatch.setenv("INVOCATION_ID", "test")            # as systemd sets it in the unit
    assert main(["self-update", "--run-service"]) == 0 and called.get("ran")
    assert "console back" in capsys.readouterr().out


def test_self_update_repair_and_recover_cli(capsys, monkeypatch):
    from lhpc.core.services import ControllerService, ActionResult
    monkeypatch.setattr(ControllerService, "self_update_repair_integration",
                        lambda self: ActionResult(True, "integration installed"))
    monkeypatch.setattr(ControllerService, "self_update_recover_request",
                        lambda self: ActionResult(True, "recovered"))
    assert main(["self-update", "--repair-integration"]) == 0
    assert "integration installed" in capsys.readouterr().out
    assert main(["self-update", "--recover-request"]) == 0
    assert "recovered" in capsys.readouterr().out


@pytest.mark.contract
def test_self_update_apply_cli_yes(capsys, monkeypatch, no_venv_sync):
    # DETERMINISM: `self_update_apply_operator` REFUSES inside a managed systemd unit, which it
    # detects via INVOCATION_ID. A hosted CI runner executes under systemd and therefore has that
    # variable set ambiently, so the refusal — not the stubbed apply — would be what this test
    # observed. Remove it here rather than weakening the product guard, which is load-bearing: a
    # managed process must never drive systemctl against its own unit.
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    from lhpc.core.services import ControllerService, ActionResult
    seen = {}
    def fake_apply(self, *, force=False, stop_console=None):
        seen["force"] = force
        from lhpc.core import selfupdate
        return ActionResult(True, selfupdate.APPLIED_RESTART_MESSAGE,
                            next_commands=["stop the console (Ctrl-C) and re-run:  lhpc web"])
    monkeypatch.setattr(ControllerService, "self_update_apply", fake_apply)
    assert main(["self-update", "--apply", "--overwrite", "--yes"]) == 0
    out = capsys.readouterr().out
    # The operator flow did the restart/sync itself: it reports that, not the steps (backlog item
    # "Operator self-update prints steps it already took").
    assert "Update applied." in out and seen["force"] is True
    assert "restart the web console" not in out and "lhpc web" not in out, out
    assert "not running" in out                 # the console was down: nothing was restarted


def test_self_update_overwrite_implies_apply(capsys, monkeypatch, no_venv_sync):
    """`--overwrite --yes` without `--apply` must APPLY (force), never silently degrade to the
    read-only check — an operator typing it believes they updated."""
    monkeypatch.delenv("INVOCATION_ID", raising=False)  # see test_self_update_apply_cli_yes
    from lhpc.core.services import ControllerService, ActionResult
    seen = {}
    def fake_apply(self, *, force=False, stop_console=None):
        seen["force"] = force
        return ActionResult(True, "Update applied — restart the web console to load it.")
    monkeypatch.setattr(ControllerService, "self_update_apply", fake_apply)
    monkeypatch.setattr(ControllerService, "self_update_check",
                        lambda self: (_ for _ in ()).throw(AssertionError("check must not run")))
    assert main(["self-update", "--overwrite", "--yes"]) == 0
    assert "Update applied" in capsys.readouterr().out and seen["force"] is True


@pytest.mark.contract
def test_self_update_apply_cli_aborts_without_yes(capsys, monkeypatch):
    # non-interactive stdin -> _confirm returns False -> aborts, never calls apply
    from lhpc.core.services import ControllerService
    called = {"apply": False}
    monkeypatch.setattr(ControllerService, "self_update_apply",
                        lambda self, *, force=False, stop_console=None: called.__setitem__("apply", True))
    assert main(["self-update", "--apply"]) == 0
    assert "Aborted." in capsys.readouterr().out and called["apply"] is False


@pytest.mark.contract
def test_self_update_busy_cli(capsys, monkeypatch):
    # See test_self_update_apply_cli_yes: strip the ambient systemd INVOCATION_ID so the managed-unit
    # refusal cannot pre-empt the busy path this test is about.
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    from lhpc.core.services import ControllerService, ActionResult
    monkeypatch.setattr(ControllerService, "self_update_apply", lambda self, *, force=False, stop_console=None:
        ActionResult(False, "A self-update is already in progress — try again shortly.",
                     data={"busy": True}))
    assert main(["self-update", "--apply", "--yes"]) == 1
    assert "already in progress" in capsys.readouterr().out


def test_update_source_flag_plumbs_through(monkeypatch, capsys):
    from lhpc.core.services import ControllerService, ActionResult
    seen = {}
    def fake_update(self, target="", apply=False, source="pinned", **_k):
        seen["source"], seen["apply"] = source, apply
        return ActionResult(True, "ok", data={"changes": 0})
    monkeypatch.setattr(ControllerService, "update", fake_update)
    assert main(["update", "daemon", "--source", "stable", "--yes"]) == 0
    assert seen["source"] == "stable"


def test_bare_update_of_a_component_uses_the_stack_channel(monkeypatch, capsys):
    """A bare update of a component follows its STACK's channel: binary while the stack is
    binary-installed (loraham-daemon belongs to the daemon stack)."""
    from lhpc.core.services import ControllerService, ActionResult
    seen = {}
    def fake_update(self, target="", apply=False, source="pinned", **_k):
        seen["source"] = source
        return ActionResult(True, "ok", data={"changes": 0})
    monkeypatch.setattr(ControllerService, "update", fake_update)
    monkeypatch.setattr(ControllerService, "on_binary_channel", lambda self, sid: sid == "daemon")
    assert main(["update", "loraham-daemon", "--yes"]) == 0
    assert seen["source"] == "binary"

def test_clean_requires_purge_and_yes(monkeypatch, capsys):
    from lhpc.core.services import ControllerService, ActionResult
    calls = {}
    def fake_clean(self, target, apply=False, purge=False):
        calls["apply"], calls["purge"] = apply, purge
        return ActionResult(purge or not apply, "clean", data={"changes": 1})
    monkeypatch.setattr(ControllerService, "clean", fake_clean)
    # without --yes: dry-run plan only (interactive confirm declines on closed stdin)
    assert main(["clean", "kiss", "--purge"]) == 0
    assert calls["apply"] is False                                   # never applied
    # with both flags: applied with purge=True
    assert main(["clean", "kiss", "--purge", "--yes"]) == 0
    assert calls["apply"] is True and calls["purge"] is True


def test_auto_install_verb_tx_implies_tests(monkeypatch):
    # Host tests are OFF by default; --tx implies --tests (a TX test runs the host test first), so
    # `--tx` alone plumbs tests=True (no separate flag, and never the old tx-without-tests refusal).
    from lhpc.adapters.cli import main as cli_main
    from lhpc.core.services import ActionResult, ControllerService
    seen = []
    def fake(self, source="pinned", tests=True, tx=False, run_id="", apply=False,
             emit=print, selection=None, load_plan=False):
        seen.append((tests, tx)); return ActionResult(True, "plan", data={"changes": 1})
    monkeypatch.setattr(ControllerService, "auto_install", fake)
    cli_main.main(["auto-install", "--tx", "--yes"])
    assert seen and all(t for t, _ in seen)            # --tx forced host tests on
    assert seen[-1][1] is True                          # …and tx on


def test_auto_install_verb_plumbs_flags(monkeypatch, tmp_path, capsys):
    from lhpc.adapters.cli import main as cli_main
    from lhpc.core.services import ActionResult, ControllerService
    seen = []
    def fake(self, source="pinned", tests=True, tx=False, run_id="", apply=False,
             emit=print, selection=None, load_plan=False):
        seen.append((source, tests, tx, run_id, apply, load_plan))
        return ActionResult(True, "plan", data={"changes": 1})
    monkeypatch.setattr(ControllerService, "auto_install", fake)
    # WEB-SPAWNED child: --run-id -> ONE call that loads+validates the plan (no dry-run, no flags)
    rc = cli_main.main(["auto-install", "--yes", "--run-id", "a" * 32])
    assert rc == 0 and len(seen) == 1
    assert seen[0][3:] == ("a" * 32, True, True)                 # run_id, apply, load_plan
    # DIRECT CLI (no --run-id): dry-run then apply, global flags plumbed, no plan load
    seen.clear()
    rc = cli_main.main(["auto-install", "--yes", "--source", "stable"])   # tests OFF by default now
    assert rc == 0
    assert seen[0] == ("stable", False, False, "", False, False)  # dry-run first (tests off)
    assert seen[1] == ("stable", False, False, "", True, False)   # then apply


def test_auto_install_unbootstrapped_cli_refuses(tmp_path, monkeypatch, capsys):
    import lhpc.core.paths as paths_mod
    from lhpc.adapters.cli.main import main
    absent = tmp_path / "absent-root"
    monkeypatch.setenv(paths_mod.ENV_RUNTIME_ROOT, str(absent))
    rc = main(["auto-install", "--yes"])
    out = capsys.readouterr().out
    assert rc != 0 and "not bootstrapped" in out
    assert not absent.exists()


def test_auto_install_default_source_is_per_stack(monkeypatch, capsys):
    from lhpc.adapters.cli import main as cli_main
    from lhpc.core.services import ActionResult, ControllerService
    seen = []
    monkeypatch.setattr(ControllerService, "auto_install",
                        lambda self, source="x", tests=True, tx=False, run_id="",
                        apply=False, emit=print:
                        (seen.append(source), ActionResult(True, "p", data={"changes": 0}))[1])
    cli_main.main(["auto-install", "--yes"])
    # An UNSET selector reaches the driver as "" and each stack resolves its OWN default
    # (binary where published, else pinned) — a uniform selector would either compile the heavy
    # stacks or drag every light one to a branch tip.
    assert seen and seen[0] == ""
    seen.clear()
    cli_main.main(["auto-install", "--yes", "--source", "dev"])
    assert seen and seen[0] == "dev"          # an explicit selector still wins


@pytest.mark.contract
def test_install_without_source_uses_the_pinned_default(monkeypatch, tmp_path, capsys):
    """A bare `lhpc install <stack>` on a stack with no published binary must plan the PINNED
    composition. This is the path the image builder and every fresh box take."""
    from lhpc.adapters.cli import main as cli_main
    from lhpc.core.services import ActionResult, ControllerService
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path / "rt"))
    cli_main.main(["bootstrap", "--yes"])
    capsys.readouterr()
    seen = []
    monkeypatch.setattr(ControllerService, "install",
                        lambda self, stack=None, apply=False, source="", **kw:
                        (seen.append(source), ActionResult(True, "p", data={"changes": 0}))[1])
    cli_main.main(["install", "kiss", "--yes"])
    assert seen and seen[-1] == "pinned"
    seen.clear()
    cli_main.main(["install", "kiss", "--yes", "--source", "dev"])
    assert seen and seen[-1] == "dev"          # an explicit selector still wins


def _upgraded_meshtastic(monkeypatch, tmp_path, capsys, lane):
    """A box where Meshtastic is published (binary by default) with Meshtastic installed from source on `lane`
    (its checkout + its record; None: no record) and no bridge yet."""
    import subprocess

    from lhpc.adapters.cli import main as cli_main
    from lhpc.core import source_registry
    from lhpc.core.paths import Paths
    from lhpc.core.services import ControllerService
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path / "rt"))
    cli_main.main(["bootstrap", "--yes"])
    capsys.readouterr()
    monkeypatch.setattr(ControllerService, "binary_target", lambda self: "aarch64-trixie")   # Meshtastic published
    monkeypatch.setattr(ControllerService, "install_dep_gate", lambda self, t, source="": {"block": [], "warn": []})
    checkout = tmp_path / "rt" / "src" / "meshtastic-firmware"
    checkout.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)
    assert lane is None or source_registry.write_record(Paths(runtime_root=tmp_path / "rt"),
        source_registry.RegistryRecord("src/meshtastic-firmware", "", lane, "", 1.0, "", ("meshtastic",)))
    return lambda: ControllerService(paths=Paths(runtime_root=tmp_path / "rt"))     # a fresh read per step


STEP = "lhpc install meshtastic --source dev --yes && lhpc build meshtastic-bridge"


def test_the_upgrade_step_is_the_start_refusals_remedy_and_makes_the_bridge_startable(monkeypatch, tmp_path, capsys):
    """CHANGELOG "Upgrading from 0.14.4": a Meshtastic installed before has no bridge. The start refusal and the step
    name ONE remedy: the install on its recorded lane (the bare form takes the binary channel where Meshtastic is
    published), which adopts the bridge alone and keeps the installed checkout, then the bridge's own build (a stack
    build would rebuild meshtasticd). Walked to the start gate passing."""
    import re
    import subprocess
    from pathlib import Path

    from lhpc.adapters.cli import main as cli_main
    from lhpc.core.lifecycle import BUILD_MARKER_TEXT
    svc = _upgraded_meshtastic(monkeypatch, tmp_path, capsys, "dev")
    bridge = svc().stack("meshtastic").component("meshtastic-bridge")
    assert svc().install_blocker(bridge) == f"not installed — run: {STEP}"
    log = (Path(__file__).resolve().parents[2] / "CHANGELOG.md").read_text(encoding="utf-8")
    # the section that carries the step, whatever its heading (Unreleased, then the release's version)
    sections = [" ".join(s.split()) for s in re.split(r"^## ", log, flags=re.M) if "\nUpgrading from 0.14.4\n" in s]
    assert len(sections) == 1 and f"`{STEP}`" in sections[0], sections
    assert cli_main.main(["install", "meshtastic", "--source", "dev", "--check"]) == 0     # the step's first command
    lines = capsys.readouterr().out.splitlines()
    assert lines == [
        "OK    Install (adopt/verify sources): 1 change(s) planned (dry run).",
        "  [exists] meshtastic: source present (unknown) — unknown",
        "  [planned] meshtastic-bridge: adopt loraham-meshtastic-bridge -> src/loraham-meshtastic-bridge",
        "", "Next:", "  lhpc install meshtastic --source dev --yes"], lines
    src = svc()._lifecycle().source_dir(bridge)
    subprocess.run(["git", "init", "-q", str(src)], check=True)               # its apply: the bridge adopted
    subprocess.run(["git", "-C", str(src), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
                    "--allow-empty", "-m", "bridge"], check=True)
    assert svc().install_blocker(bridge) == "not built — run: lhpc build meshtastic-bridge"
    plan = svc().build("meshtastic-bridge", apply=False)                       # the step's second command, its plan
    assert plan.ok and [d.split(":")[0] for d in plan.details] == ["  [build] meshtastic-bridge"], plan.details
    (src / bridge.build_marker).parent.mkdir(parents=True)
    (src / bridge.build_marker).write_text(BUILD_MARKER_TEXT + svc()._consumed_source_lines(bridge))  # its build
    assert svc().install_blocker(bridge) == ""


def test_a_missing_part_without_build_steps_names_the_install_on_its_lane_alone(tmp_path):
    """An absent part with nothing to build (libch341, a pure checkout) on a stack installed from source: the install
    on the stack's recorded lane is the whole remedy, no build after it."""
    from lhpc.core import source_registry
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    daemon, part = svc.stack("daemon").main_component, svc.stack("daemon").component("libch341")
    assert part.source and not part.build_steps and not svc._source_present(part)
    assert source_registry.write_record(svc._paths, source_registry.RegistryRecord(
        daemon.source.path, "", "stable", "", 1.0, "", (daemon.id,)))
    assert svc.install_blocker(part) == "not installed — run: lhpc install daemon --source stable --yes"


@pytest.mark.parametrize("lane, remedy", [
    ("pinned", "lhpc install meshtastic --source pinned --yes && lhpc build meshtastic"),   # a required part
    (None, "lhpc install meshtastic"),          # nothing recorded: the bare form, its default channel (binary here)
])
def test_a_missing_source_part_names_its_stacks_recorded_lane_else_the_bare_install(monkeypatch, tmp_path, capsys,
                                                                                    lane, remedy):
    svc = _upgraded_meshtastic(monkeypatch, tmp_path, capsys, lane)
    (tmp_path / "rt" / "src" / "meshtastic-firmware" / ".git").rename(tmp_path / "rt" / "moved")
    (tmp_path / "rt" / "src" / "meshtastic-firmware").rmdir()                 # Meshtastic's own checkout gone
    assert svc().install_blocker(svc().stack("meshtastic").component("meshtastic")) == f"not installed — run: {remedy}"


# --------------------------------------------------------------------------------------------------
# `lhpc config` — per-stack settings + operator identity (the reported gap)
# --------------------------------------------------------------------------------------------------

def _rt(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path / "rt"))
    main(["bootstrap", "--yes"])
    capsys.readouterr()


def test_config_list_marks_identity(tmp_path, monkeypatch, capsys):
    _rt(monkeypatch, tmp_path, capsys)
    assert main(["config", "meshcom"]) == 0
    out = capsys.readouterr().out
    assert "mc_callsign" in out and "*" in out and "identity" in out


def test_config_set_and_show(tmp_path, monkeypatch, capsys):
    _rt(monkeypatch, tmp_path, capsys)
    assert main(["config", "meshcom", "mc_callsign", "XX0XXB-7"]) == 0
    capsys.readouterr()
    assert main(["config", "meshcom", "mc_callsign"]) == 0
    assert "XX0XXB-7" in capsys.readouterr().out


def test_config_set_n0call_is_refused_at_save(tmp_path, monkeypatch, capsys):
    # callsign-identities: the placeholder never even saves — the validator refuses it with
    # the stack-specific accepted form, instead of saving it and warning afterwards.
    _rt(monkeypatch, tmp_path, capsys)
    assert main(["config", "meshcom", "mc_callsign", "N0CALL"]) == 1
    out = capsys.readouterr().out
    assert "digit-bearing callsign" in out or "placeholder" in out


def test_config_operator_sets_and_normalizes_callsign(tmp_path, monkeypatch, capsys):
    _rt(monkeypatch, tmp_path, capsys)
    assert main(["config", "operator", "--callsign", "xx0xxb"]) == 0    # normalizes to upper
    from lhpc.core.services import ControllerService
    op = ControllerService().config().operator
    assert op.callsign == "XX0XXB"


@pytest.mark.parametrize("argv,rc,msg", [
    pytest.param(["config", "meshcom", "mc_callsign", "bad!!call"], 1,
                 "numeric suffix -1..-99",
                 id="test_config_set_invalid_value_rejected"),
    pytest.param(["config", "meshcom", "nosuchparam"], 1, "unknown parameter",
                 id="test_config_unknown_param"),
    pytest.param(["config", "does-not-exist", "call", "XX0XXB"], 1, "unknown stack",
                 id="test_config_unknown_stack"),
    pytest.param(["config", "operator", "call", "X"], 2, "only --callsign",
                 id="test_config_operator_reserved_rejects_positional"),
    pytest.param(["config", "meshcom", "--callsign", "X"], 2, "applies only to 'lhpc config operator'",
                 id="test_config_stack_rejects_operator_flags"),
    pytest.param(["config", "meshcom", "--reset", "mc_callsign", "X"], 2, "conflicting options",
                 id="test_config_conflicting_modes_rejected"),
    pytest.param(["config", "daemon@r1", "--daemon-param", "NOPE=1"], 2, "unknown daemon parameter",
                 id="test_config_daemon_param_unknown_key_rejected"),
])
def test_config_cli_rejected(tmp_path, monkeypatch, capsys, argv, rc, msg):
    _rt(monkeypatch, tmp_path, capsys)
    assert main(argv) == rc
    assert msg in capsys.readouterr().out


def test_config_daemon_param_saves(tmp_path, monkeypatch, capsys):
    _rt(monkeypatch, tmp_path, capsys)
    assert main(["config", "daemon@r1", "--daemon-param", "TXMODE=DIRECT"]) == 0       # K8e: radio r1's own row
    assert "OK    saved the daemon settings of r1" in capsys.readouterr().out


def test_config_ambiguous_param_refuses_without_mutating(monkeypatch):
    # No stack in the shipped manifest has a duplicated param name, so drive the guard directly with
    # a fake service: a bare name owned by two components must REFUSE (print component.param) and
    # never call save_config_bundle.
    import argparse
    from lhpc.adapters.cli import main as cli_main
    from lhpc.core.services import ActionResult

    from lhpc.core import instances, radios
    monkeypatch.setattr(instances, "radios_able", lambda svc, sid, band="": [])     # a stack no radio runs: global
    monkeypatch.setattr(radios, "load", lambda paths: radios.State(radios.ABSENT))   # ... because there is no list

    class _Fake:
        _paths = None
        paths = None

        def __init__(self):
            self.saved = []

        def stack(self, s):
            return object()

        def _is_daemon_target(self, s):
            return False

        def config_param_fields(self, stack, inst=None):
            return [{"component": "a", "name": "call", "kind": "run", "key": "a.call", "default": ""},
                    {"component": "b", "name": "call", "kind": "run", "key": "b.call", "default": ""}]

        def config_param_groups(self, stack, band="", inst=None):
            return []

        def save_config_bundle(self, *a, **k):
            self.saved.append((a, k))
            return ActionResult(True, "should not happen")

    fake = _Fake()
    args = argparse.Namespace(stack="x", param="call", value="V", band="", reset=False,
                              daemon_param=None, apply_daemon=False, reset_daemon=False,
                              callsign=None, yes=False)
    import io
    import contextlib
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = cli_main._cmd_config(fake, args)
    out = buf.getvalue()
    assert rc == 1 and "a.call" in out and "b.call" in out
    assert fake.saved == []                                  # NO mutation on ambiguity


# --------------------------------------------------------------------------------------------------
# restart, source-check, and the broken-hint regression guard
# --------------------------------------------------------------------------------------------------

@pytest.mark.contract
def test_stack_restart_is_a_command(short_tmp_path, monkeypatch, capsys):
    _rt(monkeypatch, short_tmp_path, capsys)
    # The PLAN enforces the saved identity: without a callsign the restart is refused
    # before anything runs, with the `lhpc config` remedy — the same truth the web shows.
    assert main(["stack", "restart", "meshcom@r1"]) == 1
    out = capsys.readouterr().out
    assert "callsign is required" in out and "lhpc config meshcom@r1 mc_callsign" in out
    assert main(["config", "operator", "--callsign", "DL1ABC"]) == 0
    capsys.readouterr()
    assert main(["stack", "restart", "meshcom@r1"]) == 0        # not argparse rc 2
    assert "Restart plan" in capsys.readouterr().out


def test_stack_poststart_is_a_command(tmp_path, monkeypatch, capsys):
    # Re-apply post-start (e.g. the MeshCom callsign) against a running stack — the
    # dry-run plan lists what would re-run without argparse rejecting the verb.
    _rt(monkeypatch, tmp_path, capsys)
    assert main(["stack", "poststart", "meshcom@r1"]) == 0      # not argparse rc 2
    assert "re-run post-start" in capsys.readouterr().out


@pytest.mark.contract
def test_stack_start_passes_its_instance_never_a_band(monkeypatch, capsys):
    # K3 (W323), G4-web: `<stack>@<rid>` hands its instance to the plan AND the apply; the core takes the band from
    # the instance's radio row (instances.radio_band), the adapter never passes one (was F-A2's --band).
    from lhpc.core.services import ControllerService, ActionResult
    calls = []
    def cap(self, op, target, **kw):
        calls.append((op, target, kw.get("apply"), kw.get("band"), getattr(kw.get("inst"), "rid", None)))
        return ActionResult(True, "ok", data={"changes": 1})
    monkeypatch.setattr(ControllerService, "run_action", cap)
    assert main(["stack", "start", "kiss@r2", "--yes"]) == 0
    assert calls == [("start", "kiss", False, None, "r2"), ("start", "kiss", True, None, "r2")]


@pytest.mark.parametrize("verb", ["start", "stop", "restart"])
def test_k3_the_band_form_is_gone(monkeypatch, capsys, verb):
    # DoD test 2 (CLEANUP-DESIGN-v13 13.12.3): `--band` is no option of a stack verb any more: refused by name with the
    # instance form (K8, W308/W310), exit 2, nothing run. RED before K3: it was accepted.
    calls = []
    monkeypatch.setattr(ControllerService, "run_action", lambda self, op, target, **kw: calls.append(op))
    assert main(["stack", verb, "kiss@r1", "--band", "433", "--yes"]) == 2
    out = capsys.readouterr().out
    assert calls == [] and "--band is gone" in out and "name the instance, `<stack>@<rid>`" in out, out


@pytest.mark.contract
def test_the_held_band_question_names_the_daemon_by_radio(monkeypatch):
    # Finding 140: the question names what --yes stops: the app, then the daemon on that band.
    import builtins
    import sys as _sys

    from lhpc.core.services import ActionResult
    prompts = []
    monkeypatch.setattr(ControllerService, "run_action", lambda self, op, target, **kw: (
        ActionResult(True, "plan", data={"changes": 1, "blockers": [
            {"resource": "loraham.radio.r2", "holder_stack": "daemon", "holder": "d", "band": "868"},
            {"resource": "loraham.radio.r2", "holder_stack": "meshcore", "holder": "m",
             "band": "868"}]})))
    for stream in (_sys.stdin, _sys.stdout):
        monkeypatch.setattr(stream, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(builtins, "input", lambda prompt: (prompts.append(prompt), "n")[1])
    assert main(["stack", "start", "reticulum@r2"]) == 1
    assert len(prompts) == 1
    p = prompts[0]
    who = p.split("held by", 1)[1].split("—", 1)[0]      # the holders named, not the resource
    assert "meshcore@r2" in who and "daemon@r2" in who and "reticulum" in p      # G1-C60: by instance
    assert who.index("meshcore") < who.index("daemon")


@pytest.mark.contract
def test_stack_stop_of_a_radios_daemon(monkeypatch):
    # The radio-scoped remedy a held band names (`lhpc stack stop daemon@r2`, finding 140)
    # must be a command the CLI accepts and passes on.
    from lhpc.core.services import ActionResult
    calls = []

    def cap(self, op, target, **kw):
        calls.append((op, target, kw.get("apply"), kw.get("band"), getattr(kw.get("inst"), "rid", None)))
        return ActionResult(True, "ok", data={"changes": 1})
    monkeypatch.setattr(ControllerService, "run_action", cap)
    assert main(["stack", "stop", "daemon@r2", "--yes"]) == 0
    assert calls[-1] == ("stop", "daemon", True, None, "r2")       # G4-web, K8f: its instance only (radio_band)


@pytest.mark.contract
def test_stack_start_of_an_interactive_main_is_success(monkeypatch, capsys):
    # chat: the daemon is ensured and the TUI's command printed — the expected outcome of an
    # interactive stack (outcomes.manual_required_only). The CLI shows it as success, like the web
    # job and like voice, whose interactive part is a sidecar; `ok` itself stays strict.
    from lhpc.core.outcomes import CompResult, Outcome
    from lhpc.core.services import ActionResult

    def result(*outcomes):
        return tuple(CompResult(component=f"c{i}", action="start", outcome=o)
                     for i, o in enumerate(outcomes))

    def fake(apply_results):
        def run(self, op, target, **kw):
            if not kw.get("apply"):
                return ActionResult(True, "Run plan", data={"changes": 1})
            return ActionResult(False, f"Run for '{target}': manual start required for c1 — see "
                                "the dashboard.", results=apply_results)
        return run

    monkeypatch.setattr(ControllerService, "run_action",
                        fake(result(Outcome.VERIFIED, Outcome.MANUAL_REQUIRED)))
    assert main(["stack", "start", "chat@r1", "--yes"]) == 0
    assert "OK    Run for 'chat': manual start required" in capsys.readouterr().out
    assert main(["stack", "restart", "chat@r1", "--yes"]) == 0          # a restart ends like a start
    assert "OK    Run for 'chat': manual start required" in capsys.readouterr().out
    # a real failure beside the manual step is still a failure
    monkeypatch.setattr(ControllerService, "run_action",
                        fake(result(Outcome.FAILED, Outcome.MANUAL_REQUIRED)))
    assert main(["stack", "start", "chat@r1", "--yes"]) == 1
    assert "ERR" in capsys.readouterr().out


def _held_band(monkeypatch, *, tty, answer=""):
    """`lhpc stack start kiss@r1` whose plan lists meshtastic holding the 433 radio; returns the
    applies run_action received (their stop_owners flags) and the questions asked."""
    import builtins
    import sys as _sys

    from lhpc.core.services import ActionResult
    applies, prompts = [], []

    def run(self, op, target, **kw):
        if not kw.get("apply"):
            return ActionResult(True, "Run plan for 'kiss'.", data={"changes": 2, "blockers": [
                {"resource": "loraham.radio.r1", "holder_stack": "meshtastic",
                 "holder": "meshtasticd"}]})
        applies.append(kw.get("stop_owners"))
        return ActionResult(True, "Run applied for 'kiss'.")
    monkeypatch.setattr(ControllerService, "run_action", run)
    for stream in (_sys.stdin, _sys.stdout):
        monkeypatch.setattr(stream, "isatty", lambda: tty, raising=False)
    monkeypatch.setattr(builtins, "input", lambda prompt: (prompts.append(prompt), answer)[1])
    return applies, prompts


@pytest.mark.contract
@pytest.mark.parametrize("argv, tty, answer, rc, applies", [
    (["--yes"], False, "", 0, [True]),         # --yes answers the question, also without a terminal
    ([], True, "y", 0, [True]),
    ([], True, "n", 1, []),
    ([], False, "y", 1, []),                   # no terminal to ask on: refused, nothing stopped
])
def test_a_start_on_a_held_band_asks_to_stop_the_holder(monkeypatch, capsys, argv, tty, answer,
                                                        rc, applies):
    seen, prompts = _held_band(monkeypatch, tty=tty, answer=answer)
    assert main(["stack", "start", "kiss@r1", *argv]) == rc
    assert seen == applies
    assert prompts == (["\nloraham.radio.r1 held by meshtastic@r1 — stop them and start kiss@r1? [y/N] "]
                       if tty and not argv else [])
    if rc:
        out = capsys.readouterr().out
        assert "Cannot run 'kiss@r1': meshtastic@r1 must be stopped first." in out
        assert "lhpc stack stop meshtastic@r1" in out and "lhpc stack start kiss@r1 --yes" in out


@pytest.mark.contract
def test_the_held_band_refusal_repeats_the_band(monkeypatch, capsys):
    # A suggested retry repeats the operator's explicit selections (finding 129): without the
    # band, following it would start on the saved band instead.
    from lhpc.adapters.cli import main as cli_main
    _held_band(monkeypatch, tty=False)
    rendered = []
    monkeypatch.setattr(cli_main, "_render", lambda res: (rendered.append(res), 1)[1])
    assert main(["stack", "start", "kiss@r2"]) == 1
    assert rendered[-1].next_commands == ["lhpc stack stop meshtastic@r1",
                                          "lhpc stack start kiss@r2 --yes"]


@pytest.mark.contract
def test_the_held_radio_refusal_repeats_the_join(monkeypatch, capsys):
    # Without --join the suggested start is refused: the node runs on another radio.
    from lhpc.core import reticulum_members
    _held_band(monkeypatch, tty=False)
    monkeypatch.setattr(reticulum_members, "save_join", lambda svc, sid, inst: (True, ""))
    monkeypatch.setattr(reticulum_members, "drop_join", lambda svc, inst, saved_before: None)
    assert main(["stack", "start", "reticulum@r2", "--join"]) == 1
    assert "lhpc stack start reticulum@r2 --join --yes" in capsys.readouterr().out


@pytest.mark.contract
def test_stack_start_refuses_a_radio_the_box_does_not_have(tmp_path, monkeypatch, capsys):
    # A 433-only board: `--band 868` is refused in the PLAN, before anything starts.
    _rt(monkeypatch, tmp_path, capsys)
    assert main(["hardware", "waveshare-433"]) == 0
    capsys.readouterr()
    assert main(["stack", "start", "daemon@r2"]) == 1                # K3: a radio the list does not have
    err = capsys.readouterr().err
    assert "daemon@r2: r2 " in err and "hardware list" in err


@pytest.mark.contract
def test_stack_start_plan_repeats_the_band_in_its_next_command(tmp_path, monkeypatch, capsys):
    # The plan's copyable "Next:" line must keep --band: without it, pasting the line starts the
    # stack on its SAVED band, not the one the operator asked for.
    import lhpc.adapters.cli.main as cli
    _rt(monkeypatch, tmp_path, capsys)
    assert main(["hardware", "waveshare-433"]) == 0
    capsys.readouterr()
    monkeypatch.setattr(cli, "_confirm", lambda _prompt: False)   # show the plan, apply nothing
    assert main(["stack", "start", "daemon@r1"]) == 0
    assert "lhpc stack start daemon@r1 --yes" in capsys.readouterr().out
    assert main(["stack", "start", "daemon@r1"]) == 0
    out = capsys.readouterr().out
    assert "lhpc stack start daemon@r1 --yes" in out and "--band" not in out


def test_stack_poststart_dispatches_run_action(monkeypatch, capsys):
    from lhpc.core.services import ControllerService, ActionResult
    calls = []
    def cap(self, op, target, **kw):
        calls.append((op, target, kw.get("apply")))
        return ActionResult(True, "ok", details=["  re-run post-start: meshcom-qemu"],
                            data={"changes": 1})
    monkeypatch.setattr(ControllerService, "run_action", cap)
    assert main(["stack", "poststart", "meshcom@r1", "--yes"]) == 0
    assert calls[-1] == ("poststart", "meshcom", True)       # plan, then applied


def test_source_check_dispatch(monkeypatch, capsys):
    from lhpc.core.services import ControllerService, ActionResult
    monkeypatch.setattr(ControllerService, "source_check",
                        lambda self, t="": ActionResult(True, "sources checked"))
    assert main(["source-check"]) == 0
    assert "sources checked" in capsys.readouterr().out


def test_identity_hint_points_at_a_real_command(tmp_path, monkeypatch):
    # The reported bug: the callsign-failure hint pointed at `lhpc config <stack>`, which argparse
    # rejected. The fixed hint must be a copy-pasteable, PARSEABLE command — in BOTH regimes: with no
    # operator callsign the licensed hint is the SUPPORTED one-time fix (`lhpc config operator
    # --callsign <CALL>`, inherited by every licensed stack); with the operator configured the
    # per-stack command returns (a refusal then means a bad saved per-stack value).
    import shlex
    _ = monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path / "rt"))
    main(["bootstrap", "--yes"])
    from lhpc.core.services import ControllerService
    from lhpc.core.config import save_operator_config
    from lhpc.adapters.cli.main import build_parser

    def parses(hint):
        toks = [("XX0XXB" if t.startswith("<") else t) for t in shlex.split(hint)[1:]]
        build_parser().parse_args(toks)                      # must NOT SystemExit

    svc = ControllerService()
    # callsign-identities: the hint leads with the LOCAL field in BOTH regimes (the operator
    # asked for this stack); the optional global command rides along as a comment.
    hint = svc._identity_config_hints("chat")[0]
    assert hint.startswith("lhpc config chat ")    # rule-10: a command template's lead; parses() below checks the command
    assert "lhpc config operator --callsign" in hint         # the global option, second
    parses(hint.split("   #", 1)[0])
    save_operator_config(svc._paths, "XX0XXA"); svc._invalidate_config()
    hint2 = svc._identity_config_hints("chat")[0]
    assert hint2.startswith("lhpc config chat ")    # rule-10: a command template's lead; parses() below checks the command
    parses(hint2.split("   #", 1)[0])


def test_docs_cli_lists_every_command():
    import argparse
    from lhpc.adapters.cli.main import build_parser
    subs = [a for a in build_parser()._actions if isinstance(a, argparse._SubParsersAction)][0]
    doc = (repo_paths.REPO / "docs" / "cli.md").read_text()
    headings = re.findall(r"^### (.+?)\s*$", doc, re.MULTILINE)
    assert sorted(headings) == sorted(subs.choices), "docs/cli.md needs exactly one '### <verb>' per command"


def test_update_source_help_names_the_real_default(capsys):
    # K1 (audit round 7), then U2: without --source the CLI keeps the installed lane (`stack_lane`: binary while
    # binary-installed, else each source's recorded selector), so the help may not say "default: pinned".
    def help_of(*argv):
        with pytest.raises(SystemExit):
            main([*argv, "--help"])
        return " ".join(capsys.readouterr().out.split())   # argparse wraps the help text

    update = help_of("update")
    assert "keep the stack's current channel" not in update
    assert "--source {pinned,dev,stable,manual,binary}" in update and "each source was installed from" in update \
        and "pinned if unknown" in update, update                         # U2: a bare update keeps the lane
    # K1b: auto-install's --source help named "else dev"; default_channel() returns binary where
    # published, else pinned.
    auto = help_of("auto-install")
    assert "binary where published, else pinned" in auto, auto


def test_self_update_help_leaves_the_console_restart_to_the_command(capsys):
    # The help once told the reader to restart the console after `--apply`, which stops and starts it itself.
    with pytest.raises(SystemExit):
        main(["self-update", "--help"])
    said = " ".join(capsys.readouterr().out.split())
    assert "restart the console" not in said and "stopped" in said and "started again" in said, said
    assert "a running console" in said, said                      # a console that does not run is not started


# --- auto-install --recover / --status (item R: headless recovery parity) -------------------------
# After an interrupted run the leftover reservation/lease/marker block a new run, and ack was
# exposed ONLY in the web console. The CLI now recovers in one command, and every refusal names it.

def _dead_reservation(rt):
    # A bound-then-dead child reservation (pid that cannot be ours), as a crashed run leaves behind.
    from lhpc.core import auto_install as ai_mod
    from lhpc.core.paths import Paths
    dead = {"starttime": 1, "pgid": 1, "sid": 1, "exec": "/bin/false", "argv_fp": "x", "argv_len": 1}
    ok, _ = ai_mod.write_reservation(Paths(runtime_root=rt), "f" * 32, 999999, dead, phase="spawned")
    assert ok


@pytest.mark.contract
def test_auto_install_status_reports_recovery_and_names_the_command(tmp_path, monkeypatch, capsys):
    rt = tmp_path / "rt"
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(rt))
    main(["bootstrap", "--yes"]); capsys.readouterr()
    _dead_reservation(rt)
    rc = main(["auto-install", "--status"])
    out = capsys.readouterr().out
    assert rc == 1                                             # recovery required -> nonzero
    assert "recovery required" in out and "died holding its reservation" in out
    assert "lhpc auto-install --recover" in out                # names the exact command


@pytest.mark.contract
def test_auto_install_recover_clears_all_state_in_one_action(tmp_path, monkeypatch, capsys):
    from lhpc.core import auto_install as ai_mod
    from lhpc.core.paths import Paths
    rt = tmp_path / "rt"
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(rt))
    main(["bootstrap", "--yes"]); capsys.readouterr()
    _dead_reservation(rt)
    rc = main(["auto-install", "--recover"])
    out = capsys.readouterr().out
    assert rc == 0 and "acknowledged" in out.lower()
    assert ai_mod.read_reservation(Paths(runtime_root=rt))[0] == "absent"   # reservation cleared
    # and a fresh --status is clean again
    assert main(["auto-install", "--status"]) == 0
    assert "no run on record" in capsys.readouterr().out.lower()


def test_auto_install_start_refusal_names_the_recover_command(tmp_path, monkeypatch, capsys):
    # The field path: operator re-runs `lhpc auto-install` after a crash and is refused. The refusal
    # itself must name the recovery command, not just "acknowledge (recover)".
    rt = tmp_path / "rt"
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(rt))
    main(["bootstrap", "--yes"]); capsys.readouterr()
    _dead_reservation(rt)
    rc = main(["auto-install", "--yes"])
    out = capsys.readouterr().out
    assert rc == 1
    assert "lhpc auto-install --recover" in out


@pytest.mark.contract
def test_auto_install_recover_orphan_risk_needs_confirm_orphan(tmp_path, monkeypatch, capsys):
    # The confirm_orphan path: a run whose spawned child's termination was never proven (ORPHAN
    # RISK) must NOT be cleared by a plain --recover — a possibly-live process requires the explicit
    # --confirm-orphan, exactly as the web checkbox does.
    from lhpc.core import auto_install as ai_mod
    from lhpc.core.paths import Paths
    rt = tmp_path / "rt"
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(rt))
    main(["bootstrap", "--yes"]); capsys.readouterr()
    paths = Paths(runtime_root=rt)
    dead = {"starttime": 1, "pgid": 1, "sid": 1, "exec": "/bin/false", "argv_fp": "x", "argv_len": 1}
    ok, _ = ai_mod.write_reservation(paths, "a" * 32, 999999, dead, phase="orphan-risk")
    assert ok

    # --status surfaces the orphan risk and names the confirm variant of the command
    assert main(["auto-install", "--status"]) == 1
    sout = capsys.readouterr().out
    assert "ORPHAN RISK" in sout and "lhpc auto-install --recover --confirm-orphan" in sout

    # plain --recover REFUSES and clears nothing
    assert main(["auto-install", "--recover"]) == 1
    rout = capsys.readouterr().out
    assert "confirmation" in rout.lower()
    assert ai_mod.read_reservation(paths)[0] == "valid"        # untouched

    # --recover --confirm-orphan acknowledges and clears it
    assert main(["auto-install", "--recover", "--confirm-orphan"]) == 0
    assert "acknowledged" in capsys.readouterr().out.lower()
    assert ai_mod.read_reservation(paths)[0] == "absent"


# --- firewall policy from the CLI (parity with the console's firewall panel) -----------------
# The AP allowance was console-only, and that is exactly the setting a headless operator cannot
# reach: without its DHCP/DNS rules a phone cannot join the access point, and the console you
# would need in order to enable it is only reachable OVER that access point.

def _fw_cfg(rt):
    from lhpc.core import config as cfgmod
    from lhpc.core.paths import Paths
    return cfgmod.load_config(Paths(runtime_root=rt)).firewall


@pytest.mark.contract
def test_firewall_cli_sets_the_ap_allowance(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    assert main(["bootstrap", "--yes"]) == 0
    capsys.readouterr()

    # Fail closed: an AP without both coordinates saves NOTHING.
    assert main(["firewall", "--ap", "on"]) == 1
    assert "requires both an interface" in capsys.readouterr().out
    assert _fw_cfg(tmp_path).ap_enabled is False

    assert main(["firewall", "--ap", "on", "--ap-interface", "wlan0",
                 "--ap-cidr", "10.42.0.0/24"]) == 0
    cfg = _fw_cfg(tmp_path)
    assert (cfg.ap_enabled, cfg.ap_interface, cfg.ap_cidr) == (True, "wlan0", "10.42.0.0/24")
    assert "firewall-apply.sh" in capsys.readouterr().out          # names how to activate it


@pytest.mark.contract
def test_firewall_cli_leaves_untouched_fields_alone(tmp_path, monkeypatch, capsys):
    """An omitted flag must never clear a setting — the argparse default is None, not []."""
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    assert main(["bootstrap", "--yes"]) == 0
    assert main(["firewall", "--ap", "on", "--ap-interface", "wlan0",
                 "--ap-cidr", "10.42.0.0/24"]) == 0
    assert main(["firewall", "--mode", "compatibility"]) == 0
    cfg = _fw_cfg(tmp_path)
    assert cfg.mode == "compatibility"
    assert (cfg.ap_enabled, cfg.ap_interface) == (True, "wlan0")   # untouched
    capsys.readouterr()
    from lhpc.adapters.cli.main import build_parser
    with pytest.raises(SystemExit):                                # SSH is an open-port row now
        build_parser().parse_args(["firewall", "--ssh-ports", "22"])


def _rows(rt):                       # the saved rows, else the seeded ones (no etc root here: SSH 22)
    from lhpc.core.open_ports import rows_of
    return {r["name"]: r for r in rows_of(_fw_cfg(rt), None)}


@pytest.mark.safety("firewall-fail-closed")
def test_the_firewall_is_switched_off_and_on_by_a_command(tmp_path, monkeypatch, capsys):
    """Off says what it means once it is live; neither position touches another setting or takes another flag."""
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    assert main(["firewall", "--mode", "compatibility"]) == 0
    capsys.readouterr()
    status = ControllerService.firewall_status
    for word, enabled, reason in (("off", False, "changes-pending"), ("off", False, "off"),
                                  ("off", False, "active"), ("on", True, "active")):       # active: on again meanwhile
        monkeypatch.setattr(ControllerService, "firewall_status", lambda self, reason=reason: {
            **status(self), "live_ok": reason != "changes-pending", "reason": reason})
        assert main(["firewall", word]) == 0
        assert ("no longer filters incoming connections" in capsys.readouterr().out) is (reason == "off")
        saved = _fw_cfg(tmp_path)
        assert (saved.enabled, saved.mode) == (enabled, "compatibility")
        assert main(["firewall", "--mode", "secure-default", word]) == 2
    assert main(["firewall"]) == 0 and "Run the apply command once" in capsys.readouterr().out


@pytest.mark.contract
def test_firewall_cli_open_port_add_switch_remove_list(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    assert main(["bootstrap", "--yes"]) == 0
    capsys.readouterr()
    assert main(["firewall", "open-port", "add", "Waev", "8792"]) == 0
    assert main(["firewall", "open-port", "add", "Outpost", "8000-8010", "--proto", "udp",
                 "--from", "anywhere"]) == 0
    assert _rows(tmp_path) == {
        "SSH": {"name": "SSH", "port": "22", "proto": "tcp", "from": "anywhere", "on": True},
        "Waev": {"name": "Waev", "port": "8792", "proto": "tcp", "from": "home", "on": True},
        "Outpost": {"name": "Outpost", "port": "8000-8010", "proto": "udp", "from": "anywhere", "on": True}}
    capsys.readouterr()

    assert main(["firewall", "open-port", "add", "waev", "9000"]) == 1        # names are unique, case ignored
    out = capsys.readouterr().out
    assert "used twice" in out and "close-ssh" not in out                     # the SSH confirm hint only on SSH
    assert main(["firewall", "open-port", "off", "waev"]) == 0
    assert _rows(tmp_path)["Waev"]["on"] is False
    assert main(["firewall", "open-port", "on", "Waev"]) == 0
    assert _rows(tmp_path)["Waev"]["on"] is True
    assert main(["firewall", "open-port", "remove", "Outpost"]) == 0
    assert set(_rows(tmp_path)) == {"SSH", "Waev"}
    capsys.readouterr()

    assert main(["firewall", "open-port", "list"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"on   {'SSH':<20} 22/tcp  from anywhere", f"on   {'Waev':<20} 8792/tcp  from home"]
    assert main(["firewall", "open-port", "off", "Nope"]) == 1                # unknown name: nothing saved
    assert main(["firewall", "open-port", "add", "Bare"]) == 2                # add needs a port
    assert main(["firewall", "--mode", "compatibility", "open-port", "off", "Waev"]) == 2
    assert _fw_cfg(tmp_path).mode == "secure-default" and _rows(tmp_path)["Waev"]["on"] is True


@pytest.mark.contract
def test_firewall_cli_open_port_ssh_off_needs_the_confirm_phrase(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    assert main(["bootstrap", "--yes"]) == 0
    capsys.readouterr()
    for extra in ([], ["--confirm-phrase", "yes"]):
        assert main(["firewall", "open-port", "off", "SSH", *extra]) == 1
        out = capsys.readouterr().out
        assert "this limits SSH" in out and "port 22: nobody" in out
        assert 'lhpc firewall open-port off "SSH" --confirm-phrase close-ssh' in out
        assert _rows(tmp_path)["SSH"]["on"] is True
    assert main(["firewall", "open-port", "off", "SSH", "--confirm-phrase", "close-ssh"]) == 0
    assert _rows(tmp_path)["SSH"]["on"] is False


@pytest.mark.contract
def test_firewall_cli_recommended_is_exclusive_and_resets(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    monkeypatch.setattr(ControllerService, "_nm_installed", lambda self: False)     # no access point here
    assert main(["bootstrap", "--yes"]) == 0
    assert main(["firewall", "--ap", "on", "--ap-interface", "wlan0",
                 "--ap-cidr", "10.42.0.0/24", "--mode", "compatibility"]) == 0
    capsys.readouterr()

    # Combining them would silently discard the individual flags — refuse instead.
    assert main(["firewall", "--recommended", "--mode", "compatibility"]) == 2
    assert "do not combine" in capsys.readouterr().out
    assert _fw_cfg(tmp_path).mode == "compatibility"               # nothing changed

    assert main(["firewall", "--recommended"]) == 0
    cfg = _fw_cfg(tmp_path)
    assert (cfg.mode, cfg.ap_enabled) == ("secure-default", False)


@pytest.mark.contract
def test_firewall_cli_status_and_script_paths_unchanged(tmp_path, monkeypatch, capsys):
    """No policy flag = the old behaviour (status). A REFUSED policy change must not go on to
    print a script that would apply an intent which was never saved."""
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    assert main(["bootstrap", "--yes"]) == 0
    capsys.readouterr()
    assert main(["firewall"]) == 0
    assert "Firewall:" in capsys.readouterr().out

    assert main(["firewall", "--mode", "compatibility", "--script"]) == 0
    out = capsys.readouterr().out
    assert "firewall settings saved" in out and "#!/usr/bin/env bash" in out

    assert main(["firewall", "--ap", "on", "--script"]) == 1
    out = capsys.readouterr().out
    assert "#!/usr/bin/env bash" not in out


def test_firewall_cli_status_prints_the_reapply_notice(tmp_path, monkeypatch, capsys):
    """After an update that replaced the firewall helper, `lhpc firewall` says to re-apply before
    the reboot and lists the notice's commands (incl. the re-render step) under Apply."""
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    assert main(["bootstrap", "--yes"]) == 0
    capsys.readouterr()
    note = {"why": "w", "text": "Re-apply the firewall before you reboot.", "remote": True,
            "commands": ["not printed: they are the sequence below Apply"]}
    monkeypatch.setattr(ControllerService, "firewall_reapply_notice", lambda self, st=None: note)
    assert main(["firewall"]) == 0
    out = capsys.readouterr().out
    assert note["text"] in out
    script = tmp_path / "config/files/firewall/firewall-apply.sh"
    assert out.split("Apply:\n", 1)[1].split("\n")[0] == f"  lhpc firewall --script > /dev/null && sudo bash {script}"


@pytest.mark.parametrize("status, ready, why, says, command", [
    ({"installed": True, "config_ok": False, "live_ok": False}, True, "", "Not applied yet", False),
    ({"installed": True, "config_ok": False, "live_ok": False, "settings_error": "port 0 is out of range"}, True, "",
     "Do not run the apply command", False),
    ({"installed": True, "config_ok": True, "live_ok": True}, False, "", "Run the apply command once", True),
    ({"installed": True, "config_ok": False, "live_ok": True}, True, "lock-busy", "Not applied automatically", True),
], ids=["LHPC applies it", "settings LHPC cannot build", "live verified, LHPC cannot ask",
        "live verified, the change refused"])
def test_firewall_cli_prints_the_apply_command_only_when_the_advice_asks_for_it(tmp_path, monkeypatch, capsys,
                                                                                 status, ready, why, says, command):
    """`lhpc firewall` says who applies the change, and the Apply block with the command follows exactly where the
    advice gives the command, Live verified or not."""
    from lhpc.core import firewall_auto
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    assert main(["bootstrap", "--yes"]) == 0
    capsys.readouterr()
    real = ControllerService.firewall_status
    monkeypatch.setattr(ControllerService, "firewall_status", lambda self, *a, **k: {**real(self, *a, **k), **status})
    monkeypatch.setattr(firewall_auto, "ready", lambda svc: ready)
    monkeypatch.setattr(firewall_auto, "refusal", lambda svc, st=None: why)
    assert main(["firewall"]) == 0
    out = capsys.readouterr().out
    assert says in out, out
    if command:
        script = tmp_path / "config/files/firewall/firewall-apply.sh"
        assert "Apply:\n" in out, out
        assert out.split("Apply:\n", 1)[1].split("\n")[0] == f"  lhpc firewall --script > /dev/null && sudo bash {script}"
    else:
        assert "Apply:" not in out, out


def test_a_failed_write_of_the_apply_script_ends_the_chain_before_the_old_one_runs(tmp_path, monkeypatch, capsys):
    """`lhpc firewall --script > /dev/null && sudo bash ...`: the script on disk is of older settings."""
    from lhpc.core import service_firewall
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    assert main(["bootstrap", "--yes"]) == 0
    script = tmp_path / "config/files/firewall/firewall-apply.sh"
    script.write_text("# older settings\n")
    capsys.readouterr()

    def full(*args, **kwargs):
        raise OSError("no space left")
    with monkeypatch.context() as disk:
        disk.setattr(service_firewall, "_atomic_write_script", full)
        assert main(["firewall", "--script"]) == 1
    assert "no space left" in capsys.readouterr().err and script.read_text() == "# older settings\n"
    assert main(["firewall", "--script"]) == 0 and script.read_text() == capsys.readouterr().out


def test_a_missing_stack_action_is_a_usage_error(capsys):
    """`lhpc stack` routed its usage error through argparse's --help action, which
    calls sys.exit(0) — so a missing action exited 0 and `lhpc stack || fail` passed
    silently. Every sibling group exits 2; this must too, and on stderr."""
    from lhpc.adapters.cli.main import main

    rc = main(["stack"])
    err = capsys.readouterr().err
    assert rc == 2
    assert "usage:" in err and "action is required" in err


def test_a_missing_webserver_action_is_a_usage_error(capsys):
    """Same shape as argparse: lowercase `usage:`, on stderr, exit 2."""
    from lhpc.adapters.cli.main import main

    rc = main(["webserver"])
    err = capsys.readouterr().err
    assert rc == 2
    assert re.match(r"^usage: lhpc webserver(?=\s|$)", err), err   # rule-10: argparse's usage line, anchored at the prog name



def test_the_cli_init_command_has_no_clock_override():
    # Commissioning may not depend on a clock (0.7.0): `webserver init` has no override to give.
    from lhpc.adapters.cli.main import build_parser
    parser = build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["webserver", "init", "--accept-unverified-clock"])
    # ...while the gated commands keep it
    ns = parser.parse_args(["webserver", "tls-renew", "--accept-unverified-clock"])
    assert ns.accept_unverified_clock is True


@pytest.mark.contract
def test_firewall_cli_points_at_the_deferred_webserver_apply(tmp_path, monkeypatch, capsys):
    # The Apply block ends with `lhpc webserver apply` (the line that activates the gated
    # listeners); the DEFERRED-apply note and its `Next:` appear only while one is actually pending.
    from lhpc.core.services import ControllerService
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    assert main(["bootstrap", "--yes"]) == 0
    capsys.readouterr()
    monkeypatch.setattr(ControllerService, "webserver_apply_pending", lambda self: False)
    assert main(["firewall"]) == 0
    out = capsys.readouterr().out
    assert "Apply:\n" in out and out.split("Apply:\n", 1)[1].splitlines()[2].strip() == "lhpc webserver apply"
    assert "Next:\n  lhpc webserver apply" not in out and "completes it automatically" not in out
    monkeypatch.setattr(ControllerService, "webserver_apply_pending", lambda self: True)
    assert main(["firewall"]) == 0
    out = capsys.readouterr().out
    assert "Next:\n  lhpc webserver apply" in out            # bare command under Next:, as everywhere
    assert "the running console completes it automatically" in out


def test_firewall_cli_names_an_ap_the_firewall_drops(tmp_path, monkeypatch, capsys):
    """CO-16 (round 1 F4): `lhpc firewall` prints the AP gap and the commands that close it, and
    nothing about the AP when there is none."""
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    assert main(["bootstrap", "--yes"]) == 0
    capsys.readouterr()
    line = ("AP profile lhpc-ap present but the firewall's AP rules are off (wlan0, 10.42.0.0/24): "
            "AP clients get no DHCP/DNS")
    gap = {"interface": "wlan0", "cidr": "10.42.0.0/24", "saved": False, "live": False, "line": line,
           "commands": ["lhpc firewall --ap on --ap-interface wlan0 --ap-cidr 10.42.0.0/24",
                        "sudo bash /x/firewall-apply.sh"]}
    monkeypatch.setattr(ControllerService, "ap_firewall_gap", lambda self: gap, raising=False)
    assert main(["firewall"]) == 0
    out = capsys.readouterr().out
    assert f"\nWARN  {line}\n" in out
    assert ("To make the AP usable:\n  lhpc firewall --ap on --ap-interface wlan0 --ap-cidr "
            "10.42.0.0/24\n  sudo bash /x/firewall-apply.sh") in out
    monkeypatch.setattr(ControllerService, "ap_firewall_gap", lambda self: None, raising=False)
    assert main(["firewall"]) == 0
    assert "AP profile" not in capsys.readouterr().out


def test_explain_models_the_meshtastic_cli_as_tx_capable(tmp_path, monkeypatch, capsys):
    # the manifest is the capability model — the managed CLI can transmit through the
    # node, so `lhpc explain` must not call it RX-only (as the MeshCore CLI is not).
    _rt(monkeypatch, tmp_path, capsys)
    assert main(["explain", "meshtastic"]) == 0
    out = capsys.readouterr().out
    line = next(ln for ln in out.splitlines() if "meshtastic-cli" in ln)
    assert "TX-capable" in line and "RX-only" not in line


def test_daemon_unreachable_hint_names_a_real_target(capsys):
    from types import SimpleNamespace
    from lhpc.adapters.cli.main import _render_daemon
    view = SimpleNamespace(reachable=False, band="433", error="no CONF socket")
    assert _render_daemon(view, start="daemon@r1") == 1          # the caller names the band's radio (K3)
    out = capsys.readouterr().out
    assert "lhpc stack start daemon@r1" in out and "loraham-daemon-433" not in out


@pytest.mark.no_default_hardware
def test_install_source_fallback_is_gated_and_confirmed(tmp_path, monkeypatch, capsys, lane_split_manifest):
    """The 'Build from source instead?' fallback after a failed binary install goes through the
    same gates as any source install: the system-dependency gate and the plan confirmation —
    and it is offered for a NAMED stack only (the all-stacks form has no binary channel)."""
    from lhpc.adapters.cli import main as m
    from lhpc.core.service_base import ActionResult
    from lhpc.core.services import ControllerService
    real_gate = m._print_install_dep_gate
    calls = []
    monkeypatch.setattr(ControllerService, "default_channel", lambda self, sid: "binary")
    monkeypatch.setattr(ControllerService, "install",
                        lambda self, sid=None, apply=False, source="pinned", **_k: (
                            calls.append((sid, apply, source)),
                            ActionResult(True, "source plan", data={"changes": 1}) if source == "pinned" else
                            ActionResult(False, f"Binary install of '{sid}' refused: no index.",
                                         data={"binary_failed": True, "offer_source": True}))[1])
    asked = []
    monkeypatch.setattr(m, "_confirm", lambda prompt: (asked.append(prompt), True)[1])
    # (i) dependency gate blocks the fallback: nothing applied from source
    monkeypatch.setattr(m, "_print_install_dep_gate", lambda svc, sid, check=False, source="": True)
    assert m.main(["install", "daemon"]) == 1
    assert asked and "Build from source" in asked[0]
    assert all(src == "binary" for _, _, src in calls), calls
    # (ii) gate passes: the SOURCE plan is rendered and confirmed like any other apply
    calls.clear(); asked.clear()
    monkeypatch.setattr(m, "_print_install_dep_gate", lambda svc, sid, check=False, source="": False)
    m.main(["install", "daemon"])
    assert ("daemon", True, "pinned") in calls and len(asked) == 2        # fallback + plan confirm
    # (iii) all-stacks form with the binary channel forced: refused, never a fallback prompt
    calls.clear(); asked.clear()
    assert m.main(["install", "--source", "binary"]) != 0
    assert not asked
    # (iv) the REAL gate judges the fallback on pinned, the lane it builds from: a dev-recorded meshtastic box
    # without curl and the jsoncpp header (the yaml-cpp set present, no radio) is asked for curl only (on the
    # lane-split manifest: jsoncpp on stable + dev only)
    import shutil
    from lhpc.core import source_registry
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import FakeSystem
    monkeypatch.setattr(shutil, "which", lambda n, *a, **k: None if n == "curl" else "/usr/bin/" + n)
    svc = ControllerService(manifest_path=lane_split_manifest, paths=Paths(runtime_root=tmp_path),
                            system=FakeSystem(paths={"/usr/include/yaml-cpp/yaml.h"}).system)
    for c in svc.stack("meshtastic").components:
        if c.source:
            assert source_registry.write_record(svc._paths, source_registry.RegistryRecord(
                c.source.path, "", "dev", "", 1.0, "", (c.id,)))
            assert source_registry.recorded_selector(svc._paths, c.source.path) == "dev"
    svc.invalidate_snapshot()
    monkeypatch.setattr(m, "ControllerService", lambda *a, **k: svc)
    monkeypatch.setattr(m, "_print_install_dep_gate", real_gate)
    calls.clear(); asked.clear(); capsys.readouterr()
    assert m.main(["install", "meshtastic"]) == 1
    lines = capsys.readouterr().out.splitlines()
    retry = lines[lines.index("Install them, then retry:") + 1:]
    assert [ln.strip() for ln in retry if ln.startswith("  ")] == ["sudo apt install -y ca-certificates curl"], lines
    assert asked and all(src == "binary" for _, _, src in calls), calls     # nothing built from source


# ---- rflog: the registry, not the generic log command ------------------------------------------

@pytest.mark.parametrize("argv", [["rflog", "daemon"],                     # per radio: a radio required
                                  ["rflog", "reticulum"],                  # B3b: RF log per radio (plan reti v21 §1)
                                  ["rflog", "chat"]])                      # no RF log
def test_rflog_usage_errors_exit_two(tmp_path, monkeypatch, capsys, argv):
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path / "rt"))
    assert main(argv) == 2
    assert capsys.readouterr().out.startswith("ERR ")    # rule-10: the status token, anchored; no typed field


@pytest.mark.parametrize("argv", [["rflog"],                                    # a stack, --all or --clear-all
                                  ["rflog", "graywolf", "--all", "on"],         # every stack: no stack
                                  ["rflog", "meshcom", "--clear-all"],
                                  ["rflog", "--all", "on", "--clear-all"]])     # one of the two
def test_rflog_bulk_flags_take_no_stack_and_exclude_each_other(tmp_path, monkeypatch, capsys, argv):
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path / "rt"))
    assert main(argv) == 2
    assert capsys.readouterr().err.startswith("usage: ")    # rule-10: argparse's usage line, anchored; no typed field
    assert not (tmp_path / "rt" / "config" / "stacks").exists()


@pytest.mark.parametrize("argv", [["rflog", "daemon", "--band", "868"], ["config", "kiss", "--band=868", "tx_freq", "1"],
                                  ["_stack-start", "kiss", "--band", "433"],
                                  ["--band", "433", "stack", "start", "kiss"]])       # G1-K8A 7: before the command too
def test_k8_a_band_option_anywhere_is_refused_by_name(tmp_path, monkeypatch, capsys, argv):
    # K8 (W308/W310, DEC-W384ab): every command refuses `--band` by name and shows the instance form; nothing runs
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path / "rt"))
    assert main(argv) == 2
    out = capsys.readouterr().out
    assert "--band is gone" in out and "name the instance, `<stack>@<rid>`" in out, out
    assert not (tmp_path / "rt" / "config" / "stacks").exists()


def test_rflog_all_and_clear_all_reach_every_registered_log(tmp_path, monkeypatch, capsys):
    from lhpc.core import config as cfgmod, rflog
    from lhpc.core.paths import Paths
    rt = tmp_path / "rt"
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(rt))
    assert main(["rflog", "--all", "off"]) == 0
    assert capsys.readouterr().out.startswith("OK ")    # rule-10: the status token, anchored; no typed field
    from lhpc.core.commands import stack_instances      # K6 (DEC-W384k): every instance's own switch
    from lhpc.core.manifest import load_manifest
    stacks = {s.id: s for s in load_manifest()}
    for e in rflog.REGISTRY:
        insts = stack_instances(stacks[e.owner], Paths(runtime_root=rt))
        assert insts and all(cfgmod.load_stack_config(Paths(runtime_root=rt), e.owner, inst=i)[e.key] == "off"
                             for i in insts), e.owner
    (rt / "logs").mkdir(parents=True, exist_ok=True)
    jobs = [j for e in rflog.REGISTRY for _b, j in e.jobs]
    for j in jobs:
        (rt / "logs" / j).write_text("x\n")
        (rt / "logs" / (j + ".1")).write_text("old\n")
    (rt / "logs" / "start-loraham-daemon-433.log").write_text("keep\n")
    assert main(["rflog", "--clear-all"]) == 0
    assert all((rt / "logs" / j).read_text() == "" and not (rt / "logs" / (j + ".1")).exists() for j in jobs)
    assert (rt / "logs" / "start-loraham-daemon-433.log").read_text() == "keep\n"


def test_rflog_graywolf_reads_the_kiss_file_and_clears_it(tmp_path, monkeypatch, capsys):
    rt = tmp_path / "rt"
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(rt))
    assert main(["rflog", "graywolf@r1"]) == 0
    assert "(no log file yet)" in capsys.readouterr().out
    (rt / "logs" / "r1").mkdir(parents=True)                         # K8: kiss@r1's own file
    (rt / "logs" / "r1" / "rf-kiss.log").write_text("frame 1\nframe 2\n")
    (rt / "logs" / "r1" / "rf-kiss.log.1").write_text("older\n")
    assert main(["rflog", "graywolf@r1", "--lines", "2"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0].endswith("/logs/r1/rf-kiss.log") and out[1:] == ["frame 1", "frame 2"]
    assert main(["rflog", "daemon@r2"]) == 0
    assert "rf-daemon" not in (rt / "logs" / "r1" / "rf-kiss.log").read_text()
    assert main(["rflog", "graywolf@r1", "--clear"]) == 0
    assert (rt / "logs" / "r1" / "rf-kiss.log").read_text() == "" and not (rt / "logs" / "r1" / "rf-kiss.log.1").exists()


def test_rflog_clear_never_reads_first(tmp_path, monkeypatch):
    """Clear is Clear. Reading the meshtastic trace is an active operation (an oversized file is
    rolled into `.1` on read), so `--clear` must resolve and clear without tailing: no `.1` is
    written and immediately deleted, no 5 MB copied for nothing."""
    from lhpc.core import rflog
    from lhpc.core.services import ControllerService
    rt = tmp_path / "rt"
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(rt))
    (rt / "logs" / "r2").mkdir(parents=True)                         # K7: meshtastic@r2's own trace
    trace = rt / "logs" / "r2" / "rf-meshtastic.log"
    trace.write_bytes(b"{}\n" * (rflog.MAX_BYTES // 3 + 10))          # over the cap
    calls = []
    monkeypatch.setattr(ControllerService, "rflog_tail",
                        lambda self, *a, **k: calls.append(("tail", a)) or ("", []))
    monkeypatch.setattr(ControllerService, "_rflog_roll_native",
                        lambda self, p: calls.append(("roll", p)))
    assert main(["rflog", "meshtastic@r2", "--clear"]) == 0
    assert calls == []                                              # neither read nor rolled
    assert trace.stat().st_size == 0
    assert not (rt / "logs" / "r2" / "rf-meshtastic.log.1").exists()
    # The usage rules still apply on the --clear path.
    assert main(["rflog", "daemon", "--clear"]) == 2
    assert main(["rflog", "meshtastic", "--band", "868", "--clear"]) == 2


# ---- rflog --decrypt: the decoder's records on the terminal, never in a file -------------------

def _decoded(records, error=""):
    return {"records": [{**r, "status": "ok", "kind": "text", "peer": "!433f648c", "decoded": "hi \x1b[31mred\x1b[0m"}
                        for r in records], "error": error}


def test_rflog_decrypt_is_refused_on_plaintext_logs(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path / "rt"))
    for surface in ("graywolf@r1", "meshcom@r1"):
        assert main(["rflog", surface, "--decrypt"]) == 2
        out = capsys.readouterr().out
        assert out.startswith("ERR ") and "plaintext already" in out   # rule-10: the status token; the sentence is the contract
    assert main(["rflog", "daemon", "--band", "433", "--decrypt"]) == 2


def test_rflog_decrypt_prints_decoded_frames_with_control_characters_escaped(tmp_path, monkeypatch, capsys):
    from lhpc.core.services import ControllerService
    rt = tmp_path / "rt"
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(rt))
    (rt / "logs" / "r2").mkdir(parents=True)                         # meshcore@r2's own file
    line = '2026-09-12T18:36:49.968Z RX rssi=-67.00 snr=11.25 len=4 hex=01020304 ascii="...."'
    (rt / "logs" / "r2" / "rf-meshcore.log").write_text(line + "\nnot a frame \x07\n")
    monkeypatch.setattr(ControllerService, "rflog_decode", lambda self, t, j, recs: _decoded(recs))
    assert main(["rflog", "meshcore@r2", "--decrypt"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0].endswith("/logs/r2/rf-meshcore.log")
    assert out[1] == "2026-09-12T18:36:49.968Z RX rssi=-67.00 snr=11.25 len=4 text !433f648c: hi \\x1b[31mred\\x1b[0m"
    assert out[2] == "not a frame \\x07"                                   # an unparsed line stays raw
    assert "\x1b" not in "\n".join(out) and "\x07" not in "\n".join(out)
    assert sorted(os.listdir(rt / "logs" / "r2")) == ["rf-meshcore.log"]    # nothing written


def test_rflog_decrypt_reports_a_decoder_error_and_exits_one(tmp_path, monkeypatch, capsys):
    from lhpc.core.services import ControllerService
    rt = tmp_path / "rt"
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(rt))
    (rt / "logs" / "r1").mkdir(parents=True)
    (rt / "logs" / "r1" / "rf-reticulum.log").write_text("x\n")    # B3b: RF log per radio (plan reti v21 §1)
    monkeypatch.setattr(ControllerService, "rflog_decode",
                        lambda self, t, j, recs: _decoded([], "reticulum is not built — nothing to decode with"))
    assert main(["rflog", "reticulum@r1", "--decrypt"]) == 1          # B3b: RF log per radio (plan reti v21 §1)
    out = capsys.readouterr().out
    assert out.startswith("ERR   reticulum is not built")    # rule-10: the decoder error right after the status token


def test_rflog_decrypt_follow_prints_each_new_frame_once(tmp_path, monkeypatch, capsys):
    from lhpc.core.services import ControllerService
    rt = tmp_path / "rt"
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(rt))
    (rt / "logs" / "r2").mkdir(parents=True)
    log = rt / "logs" / "r2" / "rf-meshtastic.log"
    log.write_text('{"timestamp":1,"rssi":-60,"snr":5,"from":1,"to":2,"size":1,"bytes":"01"}\n')
    monkeypatch.setattr(ControllerService, "rflog_decode", lambda self, t, j, recs: _decoded(recs))
    polls = []

    def sleep(_s):
        polls.append(1)
        if len(polls) == 1:                      # a burst of three between two polls, --lines 1
            with open(log, "a") as f:
                for ts in (2, 3, 4):
                    f.write('{"timestamp":%d,"rssi":-61,"snr":5,"from":1,"to":2,"size":1,"bytes":"02"}\n' % ts)
        elif len(polls) == 3:
            raise KeyboardInterrupt
    import time as _time
    monkeypatch.setattr(_time, "sleep", sleep)      # the follow loop imports `time` locally: this IS the seam
    assert main(["rflog", "meshtastic@r2", "--decrypt", "--follow", "--lines", "1"]) == 0
    out = [ln for ln in capsys.readouterr().out.splitlines() if " text " in ln]
    assert [ln[:20] for ln in out] == [f"1970-01-01T00:00:0{i}Z" for i in (1, 2, 3, 4)]   # none lost, none twice


# ---- hidden unit plumbing needs the systemd invocation marker --------------------------------
_PLUMBING = [
    (["self-update", "--run-service"], "self_update_run_service",
     "lhpc-selfupdate.service", "lhpc self-update --apply"),
    (["webserver", "--run-restart-service"], "webserver_run_restart_service",
     "lhpc-nginx-restart.service", "lhpc webserver apply"),
    (["autostart", "--run-service"], "boot_restore_run",
     "lhpc-boot-restore.service", "systemctl --user restart lhpc-boot-restore.service"),
    (["webserver", "--firewall-boot-gate"], "firewall_boot_gate",
     "lhpc-nginx.service", "systemctl --user restart lhpc-nginx.service"),
]
_IDS = ["self-update", "webserver", "autostart", "firewall-boot-gate"]


@pytest.mark.parametrize("argv,method,unit,use", _PLUMBING, ids=_IDS)
def test_plumbing_flag_refuses_without_invocation_id(argv, method, unit, use, tmp_path, monkeypatch, capsys):
    """Without the invocation marker (a hand-run in a shell) the flag is refused before any
    service call, so a request marker stays for its unit to claim."""
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    called = []
    monkeypatch.setattr(ControllerService, method, lambda self, *a, **k: called.append(1))
    requests = [tmp_path / "state" / "selfupdate.request", tmp_path / "state" / "nginx-restart.request"]
    for r in requests:
        r.parent.mkdir(parents=True, exist_ok=True)
        r.write_text("request\n")
    nginx_conf = tmp_path / "config" / "nginx" / "lhpc.conf"          # the ACTIVE nginx config
    nginx_conf.parent.mkdir(parents=True, exist_ok=True)
    nginx_conf.write_bytes(b"server { listen 0.0.0.0:8443; }\n")

    assert main(argv) == 2
    out = capsys.readouterr().out
    assert f"is for {unit}" in out and unit in out and use in out and "INVOCATION_ID" in out, out
    assert not called                                          # no service call at all
    assert all(r.read_text() == "request\n" for r in requests)  # nothing claimed
    assert nginx_conf.read_bytes() == b"server { listen 0.0.0.0:8443; }\n"  # nginx config untouched


@pytest.mark.parametrize("argv,method,unit,use", _PLUMBING, ids=_IDS)
def test_plumbing_flag_runs_with_invocation_id(argv, method, unit, use, tmp_path, monkeypatch, capsys):
    """With the marker set, as systemd sets it in the unit, the dispatch is unchanged."""
    from lhpc.core.services import ActionResult
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    monkeypatch.setenv("INVOCATION_ID", "test")
    called = []

    def fake(self, *a, **k):
        called.append(1)
        return ActionResult(True, "ok", data={"driver_completed": True})
    monkeypatch.setattr(ControllerService, method, fake)
    assert main(argv) == 0
    assert called == [1]


@pytest.mark.parametrize("gate_ok, start, rc", [(True, "unit repair: not started: systemd-run exited 1: x", 0),
                                                (False, "unit repair: started as lhpc-unit-repair-start", 1)])
def test_the_firewall_boot_gate_starts_the_unit_repair_after_it_and_keeps_its_exit_code(
        gate_ok, start, rc, tmp_path, monkeypatch, capsys):
    from lhpc.core.services import ActionResult
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    monkeypatch.setenv("INVOCATION_ID", "test")
    order = []
    monkeypatch.setattr(ControllerService, "firewall_boot_gate",
                        lambda self: order.append("gate") or ActionResult(gate_ok, "gate"))
    monkeypatch.setattr(ControllerService, "self_update_start_repair", lambda self: order.append("start") or start,
                        raising=False)                     # the parent has no such method: its red is the order
    assert main(["webserver", "--firewall-boot-gate"]) == rc
    assert order == ["gate", "start"] and start in capsys.readouterr().out


@pytest.mark.safety("config-transaction")
def test_a_pending_config_journal_is_cleaned_up_when_lhpc_starts(capsys, monkeypatch):
    """EAGER CLEANUP, not the invariant (that is `config_lock`, tests/core/test_config.py): a
    journal a crashed process left behind is finished and reported when the next `lhpc` process
    starts; with the config lock busy the start goes on and leaves it for `config_lock`."""
    import json

    from lhpc.core import config
    from lhpc.core.paths import resolve_paths
    paths = resolve_paths()
    local = paths.runtime_root / "config" / "local.toml"
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_text("# before the crash\n")
    journal = paths.runtime_root / "state" / "config-txn.json"
    journal.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps({"version": 1, "targets": [
        {"kind": "local", "rel": "config/local.toml", "pre": local.read_text(),
         "existed": True, "mode": 0o600}]})
    journal.write_text(body)

    monkeypatch.setattr(config, "WEB_SESSION_LOCK_S", 0.05)  # the start's bounded wait, shortened
    with config._config_flock(paths):                       # held elsewhere: start is not stalled
        assert config.recover_config_journal_at_startup(paths) is None
    assert journal.exists()

    assert main(["list"]) == 0
    assert not journal.exists()
    assert "recovered an unfinished config save" in capsys.readouterr().err


SETTINGS = '# mine\n[operator]\ncallsign = "XX0XXA"\n'


# LHPC's own copy is known by this line: with another one, the copies on every box would stay as they are.
OLDER = "# LoRaHAM Pi Control: the settings of config/local.toml, with the values that hold without it.\n# from an older LHPC\n"


def test_every_start_brings_the_valid_example_beside_the_settings_up_to_date(tmp_path, monkeypatch):
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    example, mine = tmp_path / "config" / "local.toml.default", tmp_path / "config" / "local.toml"
    assert main(["list"]) == 0 and not example.parent.exists()                    # nothing is installed here
    example.parent.mkdir()
    mine.write_text(SETTINGS)
    assert main(["list"]) == 0 and example.is_file() and example.read_text() == asset_text("defaults.toml")
    as_written = example.stat().st_ctime_ns
    assert main(["list"]) == 0 and example.stat().st_ctime_ns == as_written         # a second start writes nothing
    example.write_text(OLDER)
    assert main(["list"]) == 0 and example.read_text() == asset_text("defaults.toml")
    assert mine.read_text() == SETTINGS and len(list(example.parent.iterdir())) == 2


@pytest.mark.parametrize("text, mode", [(SETTINGS, 0o400), (SETTINGS, 0o000), ("", 0o644), (OLDER + "#" * (1 << 23), 0o644)],
                         ids=["read-only", "no rights", "empty", "over the 8 MiB of a read"])
def test_a_file_of_the_users_own_in_the_valid_examples_place_stays(tmp_path, monkeypatch, text, mode):
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    own = tmp_path / "config" / "local.toml.default"
    own.parent.mkdir()
    own.write_text(text)
    own.chmod(mode)

    def written():                                # not the time of the last reading: LHPC reads it to see whose it is
        return own.stat().st_ino, own.stat().st_ctime_ns
    before = written()
    assert main(["list"]) == 0 and written() == before
    own.chmod(0o600)
    assert own.read_text() == text


@pytest.mark.parametrize("moment, there", [("fsync", None), ("fsync", OLDER), ("read", OLDER)],
                         ids=["while the first is written", "while a newer is written", "after LHPC read its older one"])
def test_a_file_of_the_users_own_that_comes_during_a_start_stays(tmp_path, monkeypatch, moment, there):
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    example, call = tmp_path / "config" / "local.toml.default", getattr(os, moment)
    example.parent.mkdir()
    if there:
        example.write_text(there)

    def then_the_users(fd, *a):                    # on LHPC's file in that place, or the new one it writes beside it
        done = call(fd, *a)
        if example.name in os.path.basename(os.readlink(f"/proc/self/fd/{fd}")):
            (tmp_path / "own").write_text(SETTINGS)
            (tmp_path / "own").replace(example)
        return done
    monkeypatch.setattr(os, moment, then_the_users)
    assert main(["list"]) == 0
    assert example.read_text() == SETTINGS and [p.name for p in example.parent.iterdir()] == [example.name]


@pytest.mark.parametrize("fault", ["full disk", "a link in its place"])
def test_a_command_goes_on_when_the_valid_example_cannot_be_written(tmp_path, monkeypatch, capsys, fault):
    from lhpc.core import runtime_fs
    tried = []

    def full(paths, path, *a, **kw):
        tried.append(path.name)
        raise OSError(28, "No space left on device")
    if fault == "full disk":
        monkeypatch.setattr(runtime_fs, "create_exclusive_bytes", full)
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    mine = tmp_path / "config" / "local.toml"
    mine.parent.mkdir()
    mine.write_text(SETTINGS)
    if fault != "full disk":
        mine.with_name("local.toml.default").symlink_to("local.toml")
    assert main(["list"]) == 0 and "meshcore" in capsys.readouterr().out
    assert mine.read_text() == SETTINGS
    assert tried == ["local.toml.default"] if fault == "full disk" else mine.with_name("local.toml.default").is_symlink()


@pytest.mark.parametrize("refresh", ["works", "full disk"])
def test_autostart_names_the_settings_file_that_does_not_read_and_a_valid_one(tmp_path, monkeypatch, capsys, refresh):
    from lhpc.core import runtime_fs

    def full(*a, **kw):
        raise OSError(28, "No space left on device")
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "local.toml").write_text("[operator\n")
    (tmp_path / "config" / "local.toml.default").write_text(OLDER)
    if refresh == "full disk":
        monkeypatch.setattr(runtime_fs, "create_exclusive_bytes", full)
    assert main(["autostart"]) == 0
    said, valid = capsys.readouterr().out, "config/local.toml.default" if refresh == "works" else "LHPC's own lhpc/data/defaults.toml"
    assert "OFF (config/local.toml cannot be read" in said and f"; compare with {valid})" in said


def test_hardware_ocp_saves_the_radios_limit_and_refuses_with_a_setup(tmp_path, monkeypatch, capsys):
    _rt(monkeypatch, tmp_path, capsys)
    assert main(["hardware", "waveshare-433"]) == 0
    capsys.readouterr()
    assert main(["hardware", "--ocp", "r1", "120"]) == 0              # K2: per radio, in its row
    assert "OCP for r1: 120" in capsys.readouterr().out
    assert main(["hardware", "--ocp", "r1", "150"]) != 0              # SX1262 tops out at 140
    assert "5..140 in steps of 5" in capsys.readouterr().out
    assert main(["hardware", "waveshare-433", "--ocp", "r1", "auto"]) == 2
    assert "--ocp and a hardware setup are separate settings" in capsys.readouterr().out


def test_hardware_high_power_and_ocp_together_are_refused_not_half_applied(tmp_path, monkeypatch, capsys):
    # Each sets its own saved value: given together, --ocp was silently dropped behind --high-power.
    _rt(monkeypatch, tmp_path, capsys)
    assert main(["hardware", "waveshare-433"]) == 0
    capsys.readouterr()
    assert main(["hardware", "--high-power", "r1", "on", "--ocp", "r1", "140"]) == 2
    assert "--high-power and --ocp are separate settings — one at a time" in capsys.readouterr().out
    from lhpc.core import radios
    from lhpc.core.paths import Paths
    row = radios.load(Paths(runtime_root=tmp_path / "rt")).radios[0]
    assert (row.high_power, row.ocp_ma) == (None, None)                 # neither half applied


@pytest.mark.parametrize("band", ["433", "868"])
def test_g1_k8a_lhpc_daemon_of_a_band_is_refused_by_name(tmp_path, monkeypatch, capsys, band):
    # handler W290 (4): `lhpc daemon <band>` is gone with --band (W308/W310): the same named refusal, the radio form
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path / "rt"))
    assert main(["daemon", band]) == 2
    out = capsys.readouterr().out
    assert "ERR" in out and "not a band" in out and "lhpc daemon <rid>" in out, out


def test_g1_k8a_the_daemon_monitors_next_names_its_radio(capsys):
    # K8 (W308/W310): the monitor of radio r2's daemon offers `lhpc daemon r2 …`, never the refused band form
    from lhpc.adapters.cli.main import _render_daemon
    from lhpc.core.daemon_control import DaemonView
    view = DaemonView(band="868", reachable=True, status={"RADIO": "READY"})
    assert _render_daemon(view, start="daemon@r2") == 0
    out = capsys.readouterr().out
    assert "lhpc daemon r2 --feed" in out and "lhpc daemon r2 --set TXMODE=DIRECT" in out and "lhpc daemon 868" not in out


def test_g1_k8a_re_c_the_daemon_monitor_needs_its_radio():
    # its Next commands name the radio: a caller without one is a programming error, never a literal `<rid>`
    from lhpc.adapters.cli.main import _render_daemon
    from lhpc.core.daemon_control import DaemonView
    with pytest.raises(TypeError):
        _render_daemon(DaemonView(band="868", reachable=True, status={"RADIO": "READY"}))


def test_dec_w384ci_the_proxy_help_names_the_forms_the_proxy_takes(tmp_path, capsys):
    # DEC-W384ci (2), measured: a page is `<stack>@<rid>` or `<stack>-<component>@<rid>`; a bare id names no page.
    # red on a5a047ce: the help said "the stack id"
    from lhpc.adapters.cli import main as cli
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService
    try:
        cli.main(["webserver", "proxy", "--help"])
    except SystemExit:
        pass
    text = " ".join(capsys.readouterr().out.split())
    assert "<stack>@<rid>, or <stack>-<component>@<rid> for a stack's further web UIs" in text, text
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    ids = [p.page_id for p in svc.web_pages()]
    assert "meshcore@r2" in ids and "meshcore-meshcore-node@r2" in ids
    assert svc.stack_web_configure("meshcore", mode="local").summary == "'meshcore' names no web UI to proxy"


@pytest.mark.parametrize("state, selector, remedy", [
    ("differs", "pinned", "lhpc update reticulum"),   # off the pin it follows: the update moves it back and builds
    ("differs", "dev", "lhpc build reticulum"),       # a chosen dev checkout: an update would fetch the lane's tip
    ("differs", "stable", "lhpc build reticulum"),    # a chosen stable checkout: the same
    ("differs", None, "lhpc build reticulum"),        # no ownership record: whose selection it is cannot be told
    ("match", "pinned", "lhpc build reticulum"),      # at its pin: the build is enough
    ("dirty", "pinned", "lhpc build reticulum"),      # local edits: never an update over them
])
def test_a_stale_build_names_the_update_when_the_checkout_is_off_its_pinned_selection(box, tmp_path, monkeypatch,
                                                                                      state, selector, remedy):
    # The box role on the Zero: a checkout BEHIND its pin was told `lhpc build`, which rebuilds the old sources.
    from radios_fixture import R1, R2_868, reticulum_backend
    from lhpc.core import source_registry
    from lhpc.core.manifest import load_manifest
    from lhpc.core.model import SourceState
    from lhpc.core.paths import Paths
    run = box((R1, R2_868))
    reticulum_backend(tmp_path, ["r1", "r2"])           # the direct-SPI node (B1): no daemon start first
    rel = next(s for s in load_manifest() if s.id == "reticulum").component("rns").source.path
    assert selector is None or source_registry.write_record(Paths(runtime_root=tmp_path), source_registry.RegistryRecord(
        rel, "", selector, "", 1.0, "", ("rns",)))   # adopted_at: any time; it is not read
    monkeypatch.setattr(ControllerService, "_build_complete", lambda self, c: c.id != "rns")
    real = ControllerService.build_snapshot

    def snapshot(self, *a, **k):
        snap = real(self, *a, **k)
        for ss in snap.stacks:
            if "rns" in ss.components:
                ss.components["rns"].source_state = SourceState(state)
        return snap
    monkeypatch.setattr(ControllerService, "build_snapshot", snapshot)
    rc, out, launches = run("start", "reticulum@r2")
    assert (rc, launches) == (1, []), out
    assert f"  [blocked] rns: its sources changed since the last build — rebuild first ({remedy})\n" in out, out


def _no_meshchat(tmp_path):
    """MeshChat (selected to start with Reticulum by default) saved off on r2: this box models no MeshChat process."""
    from lhpc.core import config as cfgmod
    from lhpc.core.commands import Instance
    from lhpc.core.paths import Paths
    cfgmod.update_stack_config(Paths(runtime_root=tmp_path), "reticulum", {"autostart_meshchat": "off"},
                               inst=Instance("r2"))


def test_the_changelog_upgrade_steps_work_in_their_printed_form(box, tmp_path, capsys, monkeypatch):
    """The 0.14.0 CHANGELOG switch, exactly as printed: `lhpc config reticulum@<rid> rnode_framing
    yes`, then `lhpc stack restart reticulum@<rid>`, on a box whose built driver has the framing
    module (the box fixture's). The restart launches the node on that radio with a framed config.
    The PC has no SPI device: the host requirements are the box's, not this test's."""
    from lhpc.core.lifecycle import Lifecycle
    from radios_fixture import R1, R2_868
    run = box((R1, R2_868), paths=[str(tmp_path / "state" / "reticulum" / "ready")])     # the node reports ready
    _no_meshchat(tmp_path)
    monkeypatch.setattr(Lifecycle, "missing_requirements", lambda self, comp: [])
    assert main(["config", "reticulum@r2", "rnode_framing", "yes"]) == 0, capsys.readouterr().out
    capsys.readouterr()
    rc, out, launches = run("restart", "reticulum@r2")
    assert rc == 0, out
    assert ("rns", "", "r2") in launches, launches          # one band (868): the launch carries none, its radio r2
    conf = (tmp_path / "state" / "reticulum" / "config").read_text()
    assert "rnode_framing = yes" in conf.split("[[LoRa r2]]", 1)[1]


def test_the_changelog_upgrade_sequence_runs_in_its_printed_order(box, tmp_path, capsys, monkeypatch):
    """The 0.14.0 CHANGELOG Reticulum block (v3), each step in its printed form and order, on a box
    whose Reticulum runs on r2: (1) the update is refused while it runs and names the stop; after
    `lhpc stack stop reticulum@r2 --yes` (3) `lhpc config reticulum@r2 rnode_framing yes` comes before
    (4) the update, whose running refusal is gone, so the update already plans with framing wanted;
    (6) `lhpc stack start reticulum@r2` launches the node on r2, framed. An update never stops a stack
    itself (service_maintenance.py), so the stop comes first. The running state is the fixture's: the
    node's process and instance as the box reports them."""
    from lhpc.core import instances
    from lhpc.core.lifecycle import Lifecycle
    from radios_fixture import R1, R2_868
    run = box((R1, R2_868), paths=[str(tmp_path / "state" / "reticulum" / "ready")])     # the node reports ready
    _no_meshchat(tmp_path)
    monkeypatch.setattr(Lifecycle, "missing_requirements", lambda self, comp: [])
    running = {"rns": True}
    monkeypatch.setattr(ControllerService, "_running_source_consumers",
                        lambda self, paths: ["rns"] if running["rns"] else [])
    monkeypatch.setattr(instances, "running_keys",
                        lambda svc, sid: ["reticulum@r2"] if sid == "reticulum" and running["rns"] else [])
    assert main(["update", "reticulum", "--source", "pinned", "--yes"]) == 1
    out = capsys.readouterr().out
    assert "stop them first" in out and "lhpc stack stop reticulum@r2 --yes" in out, out
    rc, out, _ = run("stop", "reticulum@r2")
    assert rc == 0, out
    running["rns"] = False                                     # the stop's effect on the box
    assert main(["config", "reticulum@r2", "rnode_framing", "yes"]) == 0
    capsys.readouterr()
    rc_up = main(["update", "reticulum", "--source", "pinned", "--yes"])
    up = capsys.readouterr()
    assert "are running" not in up.out + up.err
    # Measured: past the running gate the update plans its refresh, then stops at the source check,
    # because this fixture's sources are no git checkouts (rc 1); on a box it applies (live row L8b).
    assert rc_up == 1, (up.out, up.err)
    assert up.out.splitlines()[0] == "OK    Update plan for 'reticulum': refresh 2 source(s) from the remote.", up.out
    rc, out, launches = run("start", "reticulum@r2")
    assert rc == 0, out
    assert ("rns", "", "r2") in launches, launches          # one band (868): the launch carries none, its radio r2
    assert "rnode_framing = yes" in (tmp_path / "state" / "reticulum" / "config").read_text().split("[[LoRa r2]]", 1)[1]


@pytest.mark.contract
@pytest.mark.parametrize("cmd, saved", [
    (["on"], ["--mode", "secure-default"]), (["--recommended"], ["--mode", "compatibility"]),
    (["--mode", "secure-default"], ["--mode", "compatibility"])])
def test_firewall_cli_starts_to_limit_ssh_only_with_the_confirm_phrase(tmp_path, monkeypatch, capsys, cmd, saved):
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    assert main(["firewall", "open-port", "add", "SSH home", "22"]) == 0
    assert main(["firewall", "open-port", "off", "SSH", "--confirm-phrase", "close-ssh"]) == 0
    assert main(["firewall", *saved]) == 0 and (cmd != ["on"] or main(["firewall", "off"]) == 0)
    before = _fw_cfg(tmp_path)
    capsys.readouterr()
    assert main(["firewall", *cmd]) == 1 and _fw_cfg(tmp_path) == before
    out = capsys.readouterr().out
    assert "port 22: home." in out
    command = out.splitlines()[-1].split()                                    # the next command it names works as it is
    assert command == ["lhpc", "firewall", *cmd, "--confirm-phrase", "close-ssh"]
    assert main(command[1:]) == 0
    now = _fw_cfg(tmp_path)
    assert (now.enabled, now.mode) == (True, "secure-default")


@pytest.mark.contract
def test_the_confirm_phrase_counts_before_the_word_too(tmp_path, monkeypatch):
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    assert main(["firewall", "off"]) == 0
    assert main(["firewall", "open-port", "off", "SSH"]) == 0                 # off: nothing is limited yet
    assert main(["firewall", "on"]) == 1 and not _fw_cfg(tmp_path).enabled
    assert main(["firewall", "--confirm-phrase", "close-ssh", "on"]) == 0 and _fw_cfg(tmp_path).enabled


@pytest.mark.contract
def test_lhpc_config_saves_a_port_of_ssh_only_with_the_confirm_phrase(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    assert main(["bootstrap", "--yes"]) == 0
    assert main(["firewall", "open-port", "add", "SSH 2222", "2222"]) == 0
    capsys.readouterr()
    assert main(["config", "kiss@r1", "kiss_port"]) == 0
    before = capsys.readouterr().out
    assert main(["config", "kiss@r1", "kiss_port", "2222"]) == 1
    out = capsys.readouterr().out
    command = out.splitlines()[-1].split()                                    # the next command it names works as it is
    assert "port 2222 is this box's SSH port" in out
    assert command == ["lhpc", "config", "kiss@r1", "kiss_port", "2222", "--confirm-phrase", "close-ssh"]
    assert main(["config", "kiss@r1", "kiss_port"]) == 0 and capsys.readouterr().out == before
    assert main(command[1:]) == 0
    assert main(["config", "kiss@r1", "kiss_port"]) == 0 and "  value   = 2222" in capsys.readouterr().out.splitlines()
