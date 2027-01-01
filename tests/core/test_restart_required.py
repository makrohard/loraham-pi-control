"""M6 — durable restart-required state: written ATOMICALLY with the config save that
changed restart/build-mode params while the stack runs (config-txn target kind "state"),
truthful on failure (whole save rolls back), cleared on verified stop / successful start,
surfaced on the stack page + dashboard + CLI status."""

import json
import os

import pytest

from lhpc.core import instances as _instances
from lhpc.core.config import ConfigError, apply_config_transaction
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService


def _svc(tmp_path, cmdlines=None):
    return ControllerService(system=FakeSystem(cmdlines_data=cmdlines or {}).system,
                             paths=Paths(runtime_root=tmp_path))


def _marker(tmp_path, sid="chat@r1"):            # K5: an instance's own marker (chat's band 433 is r1's on the default list)
    p = tmp_path / "state" / "restart-required" / f"{sid}.json"
    return json.loads(p.read_text()) if p.exists() else None


def test_marker_set_when_running_param_changes(tmp_path):
    svc = _svc(tmp_path, cmdlines={555: ["loraham_chat"]})           # chat RUNNING
    res = svc.save_config_bundle("chat", values={"file_tx_freq": "434.500"})
    assert res.ok, res.details
    m = _marker(tmp_path)
    assert m and m["stack"] == "chat@r1" and m["mode"] == "restart"
    assert "tx_freq" in m["params"]
    assert svc.restart_required("chat") is not None
    assert "chat@r1" in svc.restart_required_stacks()


def test_marker_not_set_when_stopped_or_unchanged(tmp_path):
    svc = _svc(tmp_path)                                             # nothing running
    assert svc.save_config_bundle("chat", values={"file_tx_freq": "434.500"}).ok
    assert _marker(tmp_path) is None                                 # stopped -> no marker
    svc2 = _svc(tmp_path, cmdlines={555: ["loraham_chat"]})
    assert svc2.save_config_bundle("chat", values={"file_tx_freq": "434.500"}).ok
    assert _marker(tmp_path) is None                                 # unchanged value -> no marker


def test_restoring_the_launched_value_clears_the_marker(tmp_path):
    # F-M1: the marker says "saved settings differ from those of its last start", so a save that brings
    # the value back to what the stack was launched with must take it away again.
    assert _svc(tmp_path).save_config_bundle("chat", values={"file_tx_freq": "434.500"}).ok
    svc = _svc(tmp_path, cmdlines={555: ["loraham_chat"]})           # launched with 434.500
    assert svc.save_config_bundle("chat", values={"file_tx_freq": "434.600"}).ok
    assert _marker(tmp_path)["params"] == ["tx_freq"]
    assert svc.save_config_bundle("chat", values={"file_tx_freq": "434.600"}).ok
    assert _marker(tmp_path)["params"] == ["tx_freq"]                # a re-save keeps it
    res = svc.save_config_bundle("chat", values={"file_tx_freq": "434.500"})
    assert res.ok
    assert _marker(tmp_path) is None and svc.restart_required("chat") is None
    assert "chat" not in svc.restart_required_stacks()


def test_restoring_one_of_two_changed_params_keeps_the_other(tmp_path):
    assert _svc(tmp_path).save_config_bundle(
        "chat", values={"file_tx_freq": "434.500", "file_rx_freq": "434.500"}).ok
    svc = _svc(tmp_path, cmdlines={555: ["loraham_chat"]})
    assert svc.save_config_bundle(
        "chat", values={"file_tx_freq": "434.600", "file_rx_freq": "434.600"}).ok
    assert _marker(tmp_path)["params"] == ["rx_freq", "tx_freq"]
    assert svc.save_config_bundle("chat", values={"file_tx_freq": "434.500"}).ok
    assert _marker(tmp_path)["params"] == ["rx_freq"]


def test_one_save_that_restores_one_param_and_changes_another(tmp_path):
    assert _svc(tmp_path).save_config_bundle(
        "chat", values={"file_tx_freq": "434.500", "file_rx_freq": "434.500"}).ok
    svc = _svc(tmp_path, cmdlines={555: ["loraham_chat"]})
    assert svc.save_config_bundle("chat", values={"file_tx_freq": "434.600"}).ok
    assert svc.save_config_bundle(
        "chat", values={"file_tx_freq": "434.500", "file_rx_freq": "434.700"}).ok
    m = _marker(tmp_path)
    assert m["params"] == ["rx_freq"]
    assert list(m["launched"].values()) == ["434.500"]              # rx's launch value, not tx's
    assert svc.save_config_bundle("chat", values={"file_rx_freq": "434.500"}).ok
    assert _marker(tmp_path) is None


def test_a_param_without_a_recorded_launch_value_is_never_cleared_by_a_revert(tmp_path):
    # A marker written before launch values were recorded (or by the identity path) cannot
    # know what the stack runs with: it stays until a restart, safe-side.
    assert _svc(tmp_path).save_config_bundle("chat", values={"file_tx_freq": "434.500"}).ok
    d = tmp_path / "state" / "restart-required"
    d.mkdir(parents=True)
    (d / "chat@r1.json").write_text(json.dumps({"version": 1, "stack": "chat@r1", "mode": "restart",
                                             "params": ["tx_freq"], "band": "",
                                             "created_at": 1.0}))
    svc = _svc(tmp_path, cmdlines={555: ["loraham_chat"]})
    assert svc.save_config_bundle("chat", values={"file_tx_freq": "434.600"}).ok
    assert svc.save_config_bundle("chat", values={"file_tx_freq": "434.500"}).ok
    assert _marker(tmp_path)["params"] == ["tx_freq"]


def test_a_removed_state_target_is_restored_on_rollback(tmp_path):
    # The marker's removal is part of the transaction: a later failing target puts it back.
    from lhpc.core.config import REMOVE
    paths = Paths(runtime_root=tmp_path)
    (tmp_path / "config").mkdir(parents=True)
    marker = tmp_path / "state" / "restart-required" / "s.json"
    marker.parent.mkdir(parents=True)
    marker.write_text('{"keep": 1}')

    def boom(_paths):
        raise ValueError("later target fails")

    with pytest.raises(ConfigError, match="rolled back"):
        apply_config_transaction(paths, [
            ("state", marker, lambda _p: REMOVE, 0o600),
            ("stack", tmp_path / "config" / "stacks" / "s.toml", boom, 0o644),
        ])
    assert marker.read_text() == '{"keep": 1}'
    apply_config_transaction(paths, [("state", marker, lambda _p: REMOVE, 0o600)])
    assert not marker.exists()


def test_only_a_state_target_can_be_removed(tmp_path):
    from lhpc.core.config import REMOVE
    paths = Paths(runtime_root=tmp_path)
    target = tmp_path / "config" / "stacks" / "s.toml"
    target.parent.mkdir(parents=True)
    target.write_text("x = 1\n")
    with pytest.raises(ConfigError):
        apply_config_transaction(paths, [("stack", target, lambda _p: REMOVE, 0o644)])
    assert target.read_text() == "x = 1\n"


def test_marker_write_failure_rolls_back_whole_save(tmp_path):
    # A symlinked marker leaf makes the transaction REFUSE — atomicity means the config
    # change is NOT applied either (never changed-settings-without-warning).
    from lhpc.core.config import load_stack_config
    d = tmp_path / "state" / "restart-required"
    d.mkdir(parents=True)
    (tmp_path / "evil.json").write_text("x")
    os.symlink(tmp_path / "evil.json", d / "chat@r1.json")
    svc = _svc(tmp_path, cmdlines={555: ["loraham_chat"]})
    res = svc.save_config_bundle("chat", values={"file_tx_freq": "434.500"})
    assert not res.ok                                                # typed failure
    assert load_stack_config(svc._paths, "chat") == {}               # config unchanged
    assert (tmp_path / "evil.json").read_text() == "x"               # nothing through the symlink


def test_reset_of_a_running_stack_writes_the_restart_marker(tmp_path):
    # "Reset to defaults" changes saved settings like a save does: the running stack is flagged.
    assert _svc(tmp_path).save_config_bundle("chat", values={"file_tx_freq": "434.500"}).ok
    svc = _svc(tmp_path, cmdlines={555: ["loraham_chat"]})           # launched with 434.500
    assert svc.reset_config("chat").ok
    assert _marker(tmp_path)["params"] == ["tx_freq"]
    assert "chat@r1" in svc.restart_required_stacks()


def test_reset_marker_write_failure_resets_nothing(tmp_path):
    from lhpc.core.config import load_stack_config
    assert _svc(tmp_path).save_config_bundle("chat", values={"file_tx_freq": "434.500"}).ok
    d = tmp_path / "state" / "restart-required"
    d.mkdir(parents=True)
    (tmp_path / "evil.json").write_text("x")
    os.symlink(tmp_path / "evil.json", d / "chat@r1.json")
    svc = _svc(tmp_path, cmdlines={555: ["loraham_chat"]})
    assert not svc.reset_config("chat").ok                           # typed failure
    from lhpc.core.commands import Instance                           # K6: chat@r1's own file
    assert load_stack_config(svc._paths, "chat", inst=Instance("r1"))["file_tx_freq"] == "434.500"   # not reset
    assert (tmp_path / "evil.json").read_text() == "x"               # nothing through the symlink


def test_state_target_rolls_back_with_the_transaction(tmp_path):
    # Direct transaction-level check: a later target failing rolls the already-written
    # state marker back (pre-image = absent -> removed).
    paths = Paths(runtime_root=tmp_path)
    (tmp_path / "config").mkdir(parents=True)
    marker = tmp_path / "state" / "restart-required" / "s.json"

    def boom(_paths):
        raise ValueError("later target fails")

    with pytest.raises(ConfigError, match="rolled back"):
        apply_config_transaction(paths, [
            ("state", marker, json.dumps({"version": 1, "stack": "s"}), 0o600),
            ("stack", tmp_path / "config" / "stacks" / "s.toml", boom, 0o644),
        ])
    assert not marker.exists()                                       # state target rolled back


def test_state_journal_kind_validated(tmp_path):
    # kind "state" is allowlisted ONLY for state/restart-required/<name>.json.
    paths = Paths(runtime_root=tmp_path)
    with pytest.raises(ConfigError, match="state journal target"):
        apply_config_transaction(paths, [
            ("state", tmp_path / "state" / "evil.json", "{}", 0o600)])


def test_cleared_on_verified_stop_and_next_start_hint(tmp_path):
    svc = _svc(tmp_path, cmdlines={555: ["loraham_chat"]})
    assert svc.save_config_bundle("chat", values={"file_tx_freq": "434.500"}).ok
    assert _marker(tmp_path) is not None
    # verified stop of the (now faked-stopped) stack clears the marker
    svc2 = _svc(tmp_path)                                            # process gone
    assert svc2.stop("chat", apply=True).ok
    assert _marker(tmp_path) is None
    assert svc2.restart_required("chat") is None


def _seed_daemon_pending(tmp_path):
    """A change pending on 868 (restart marker) for the daemon."""
    from lhpc.core import restart_required as rr
    d = tmp_path / "state" / "restart-required"
    d.mkdir(parents=True)
    (d / "daemon.json").write_text(rr.merged_payload(None, "daemon", ["hipower_868"], "868", now=1.0))


class _StoppedLife:
    """The stop leg reports every component stopped (the observed process table is the test's)."""
    def owned_running(self):
        return {}                                        # no ownership records (status reads them)

    def owned_inventory(self):
        return [], [], None                              # (the instances' records are read too)

    def owned_records(self, comp_id, band=None, role="", rid=None):
        return []

    def stop(self, comp, band=None, rid=None, **_scope):
        from lhpc.core.outcomes import CompResult, Outcome
        return CompResult(component=comp.id, action="stop", outcome=Outcome.STOPPED,
                          summary="scripted")


def test_a_single_band_daemon_stop_keeps_the_marker_when_the_process_view_is_indeterminate(tmp_path):
    # The daemon serves 433 and 868 as two instances; a stop of 433 only (a client releasing its
    # band) proves nothing about 868 when the process table cannot be read ({}).
    svc = _svc(tmp_path)
    assert svc.radio_bands() == ("433", "868")
    _seed_daemon_pending(tmp_path)
    assert svc.stop("daemon", apply=True, band="433").ok
    assert _marker(tmp_path, "daemon") is not None
    assert svc.stop("daemon", apply=True).ok                         # a whole-daemon stop clears it
    assert _marker(tmp_path, "daemon") is None


def test_a_single_band_daemon_stop_clears_when_no_instance_remains(tmp_path):
    svc = _svc(tmp_path, cmdlines={1: ["init"]})
    _seed_daemon_pending(tmp_path)
    assert svc.stop("daemon", apply=True, band="433").ok
    assert _marker(tmp_path, "daemon") is None


def test_a_single_band_daemon_stop_keeps_while_another_instance_runs(tmp_path, monkeypatch):
    svc = _svc(tmp_path, cmdlines={1: ["init"],
                                   7: ["/opt/lhpc/bin/loraham_daemon", "--radio", "868"]})
    monkeypatch.setattr(type(svc), "_lifecycle", lambda self: _StoppedLife())
    _seed_daemon_pending(tmp_path)
    assert svc.stop("daemon", apply=True, band="433").ok
    assert _marker(tmp_path, "daemon") is not None


_ODD_DAEMONS = (
    ["/opt/lhpc/bin/loraham_daemon", "--radio", "915"],
    ["/opt/lhpc/bin/loraham_daemon", "--radio"],
    ["/opt/lhpc/bin/loraham_daemon", "--radio="],
    ["/opt/lhpc/bin/loraham_daemon"],
    ["stdbuf", "-oL", "/opt/lhpc/bin/loraham_daemon", "--radio", "868"],
)


@pytest.mark.parametrize("argv", _ODD_DAEMONS, ids=lambda a: " ".join(a))
def test_a_single_band_daemon_stop_keeps_while_a_daemon_with_unknown_or_malformed_radio_runs(
        tmp_path, monkeypatch, argv):
    svc = _svc(tmp_path, cmdlines={1: ["init"], 7: argv})
    monkeypatch.setattr(type(svc), "_lifecycle", lambda self: _StoppedLife())
    _seed_daemon_pending(tmp_path)
    assert svc.stop("daemon", apply=True, band="433").ok
    assert _marker(tmp_path, "daemon") is not None


def test_daemon_presence_is_tri_state():
    from lhpc.core.service_lifecycle_ops import _daemon_presence
    assert _daemon_presence({}) == "indeterminate"
    assert _daemon_presence({1: ["init"]}) == "none"
    for argv in _ODD_DAEMONS:
        assert _daemon_presence({1: ["init"], 7: argv}) == "some"


def test_unsafe_marker_is_safe_side_tri_state(tmp_path):
    # A PRESENT but unreadable/malformed/symlinked/mismatched marker must NOT look like
    # "no restart required": the read is TRI-STATE and unsafe states surface a safe-side
    # warning ({"unsafe": True, ...}) without clearing the marker (GET non-mutating).
    svc = _svc(tmp_path)
    d = tmp_path / "state" / "restart-required"
    d.mkdir(parents=True)
    assert svc.restart_required("chat") is None                      # SAFELY absent -> None
    for setup in (
        lambda: (d / "chat@r1.json").write_text("not json"),            # malformed
        lambda: os.symlink("real.json", d / "chat@r1.json"),            # symlink (dangling)
        lambda: (d / "chat@r1.json").mkdir(),                           # directory leaf
        lambda: (d / "chat@r1.json").write_text(
            json.dumps({"version": 1, "stack": "OTHER"})),           # wrong stack
    ):
        setup()
        m = svc.restart_required("chat")
        assert m is not None and m.get("unsafe") is True             # SAFE-SIDE, never absent
        assert "chat@r1" in svc.restart_required_stacks()
        assert (d / "chat@r1.json").exists() or (d / "chat@r1.json").is_symlink() \
            or (d / "chat@r1.json").is_dir()                            # never silently cleared
        # cleanup for the next shape
        p = d / "chat@r1.json"
        (p.rmdir() if p.is_dir() else p.unlink())
    assert svc.restart_required("chat") is None                      # absent again -> no warning


def test_unsafe_marker_renders_safe_side_on_stack_and_dashboard(tmp_path):
    d = tmp_path / "state" / "restart-required"
    d.mkdir(parents=True)
    (d / "chat@r1.json").write_text("not json")                         # unsafe present marker
    from lhpc.adapters.web.app import create_app
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService
    from lhpc.core.paths import Paths
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    c = create_app(service_factory=lambda: svc).test_client()
    body = c.get("/stacks?open=chat").get_data(as_text=True)     # banner now in the stack's (lazy) Install section
    assert "Restart required" in body and "marker is malformed" in body and "Restart now" in body
    dash = c.get("/").get_data(as_text=True)
    assert "Restart required" in dash and "Restart chat@r1 now" in dash        # K5: the instance's key, as rendered
    assert (d / "chat@r1.json").read_text() == "not json"               # GET did not mutate


def test_dash_signature_includes_flags(tmp_path):
    svc = _svc(tmp_path, cmdlines={555: ["loraham_chat"]})
    before = svc.dash_signature()
    assert svc.save_config_bundle("chat", values={"file_tx_freq": "434.500"}).ok
    after = svc.dash_signature()
    assert before != after and "RR:chat" in after


def test_cli_status_reports_restart_required(tmp_path):
    svc = _svc(tmp_path, cmdlines={555: ["loraham_chat"]})
    assert svc.save_config_bundle("chat", values={"file_tx_freq": "434.500"}).ok
    res = svc.status()
    assert any("RESTART REQUIRED" in d and "chat" in d for d in res.details)


def test_the_notice_is_true_for_an_app_whose_terminal_was_closed_after_its_start(tmp_path):
    """Chat's prepared command still opens it with the settings of that start, so the notice stays; it speaks of the
    last start, as no stack runs."""
    from lhpc.adapters.web.app import create_app
    svc = _svc(tmp_path)
    assert svc.mark_shown("chat", _instances.copy_of(svc, "chat", "r1")[0], "433") and not svc.stack_running("chat")
    assert svc.save_config_bundle("chat", values={"file_tx_freq": "434.500"}).ok
    said = [d for d in svc.status().details if "RESTART REQUIRED" in d]
    home = create_app(service_factory=lambda: svc).test_client().get("/").get_data(as_text=True)
    assert len(said) == 1 and "Restart chat@r1 now" in home
    for text in (said[0], home):
        assert "settings differ from those of" in text and "last start" in text and "running stack" not in text
    assert svc.stop("chat", apply=True).ok and _marker(tmp_path) is None


# ---- the marker module itself (path, tri-state read, merge, clear) ------------------------------

def test_deeply_nested_marker_reads_unsafe(tmp_path):
    from lhpc.core import restart_required as rr
    from lhpc.core.paths import Paths
    paths = Paths(runtime_root=tmp_path)
    p = rr.marker_path(paths, "chat"); p.parent.mkdir(parents=True)
    p.write_text("[" * 3000)                              # RecursionError inside json.loads
    assert rr.read_marker(paths, "chat")["unsafe"] is True


def test_module_read_is_tri_state(tmp_path):
    import json as _json
    import os as _os
    from lhpc.core import restart_required as rr
    from lhpc.core.paths import Paths
    paths = Paths(runtime_root=tmp_path)
    assert rr.read_marker(paths, "chat") is None                      # safely absent
    p = rr.marker_path(paths, "chat"); p.parent.mkdir(parents=True)
    good = {"version": 1, "stack": "chat", "mode": "build", "params": ["call"], "band": "433",
            "created_at": 12.5}
    p.write_text(_json.dumps(good))
    assert rr.read_marker(paths, "chat") == good                      # safely valid, unmodified
    p.write_text(_json.dumps({**good, "version": 2}))
    assert rr.read_marker(paths, "chat")["unsafe"] is True            # a version this code does not know
    p.unlink(); _os.symlink(tmp_path / "elsewhere", p)               # symlink leaf -> unsafe, never followed
    got = rr.read_marker(paths, "chat")
    assert got["unsafe"] is True and got["stack"] == "chat" and got["params"] == []
    assert p.is_symlink()                                             # a read never clears


def test_module_merge_rules(tmp_path):
    import json as _json
    from lhpc.core import restart_required as rr
    cur = {"version": 1, "stack": "chat", "mode": "build", "params": ["a", "b"], "band": "868",
           "created_at": 1.0}
    out = _json.loads(rr.merged_payload(cur, "chat", ["b", "c"], "433", mode="restart", now=7.0))
    assert out == {"version": 1, "stack": "chat", "mode": "build", "params": ["a", "b", "c"],
                   "band": "868", "created_at": 7.0}                  # build outranks, union, band kept
    fresh = _json.loads(rr.merged_payload(None, "chat", ["x"], "433", now=1.0))
    assert fresh["mode"] == "restart" and fresh["params"] == ["x"] and fresh["band"] == "433"
    unsafe = {"unsafe": True, "stack": "chat", "mode": "restart", "params": ["junk"], "reason": "r"}
    assert _json.loads(rr.merged_payload(unsafe, "chat", ["y"], "", now=1.0))["params"] == ["y"]
    assert _json.loads(rr.merged_payload(None, "chat", [], "", mode="build", now=1.0))["mode"] == "build"


def test_module_launched_values_validated_and_merged(tmp_path):
    import json as _json
    from lhpc.core import restart_required as rr
    from lhpc.core.paths import Paths
    paths = Paths(runtime_root=tmp_path)
    p = rr.marker_path(paths, "chat"); p.parent.mkdir(parents=True)
    good = {"version": 1, "stack": "chat", "mode": "restart", "params": ["tx_freq"], "band": "",
            "created_at": 1.0, "launched": {"|loraham-chat|tx_freq": "434.500"}}
    p.write_text(_json.dumps(good))
    assert rr.read_marker(paths, "chat") == good
    for bad in ([], {"k": 1}, {"": "v"}, {"k\x01": "v"}):
        p.write_text(_json.dumps({**good, "launched": bad}))
        assert rr.read_marker(paths, "chat")["unsafe"] is True
    # The FIRST recorded value is the launch value: a later change never overwrites it.
    out = _json.loads(rr.merged_payload(good, "chat", ["tx_freq"], "", now=2.0,
                                        launched={"|loraham-chat|tx_freq": "434.600"}))
    assert out["launched"] == {"|loraham-chat|tx_freq": "434.500"}
    # A name added WITHOUT a launch value (the identity path) makes that name untracked.
    out = _json.loads(rr.merged_payload(good, "chat", ["tx_freq"], "", now=2.0))
    assert "launched" not in out and out["params"] == ["tx_freq"]


def test_module_clear_is_silent_on_a_missing_marker(tmp_path):
    from lhpc.core import restart_required as rr
    from lhpc.core.paths import Paths
    paths = Paths(runtime_root=tmp_path)
    rr.clear_marker(paths, "chat")                                    # nothing there: no error
    p = rr.marker_path(paths, "chat"); p.parent.mkdir(parents=True); p.write_text("{}")
    rr.clear_marker(paths, "chat")
    assert not p.exists()


def test_marker_path_is_the_config_transactions_one_state_target(tmp_path):
    # config's journal allowlist and this module name the same directory: a marker path round-trips
    # through `_resolve_journal_target` as kind "state".
    from lhpc.core import config as cfg
    from lhpc.core import restart_required as rr
    from lhpc.core.paths import Paths
    paths = Paths(runtime_root=tmp_path)
    (tmp_path / "state" / "restart-required").mkdir(parents=True)
    rel = rr.marker_path(paths, "chat").relative_to(tmp_path)
    assert tuple(rel.parts[:2]) == rr.MARKER_DIR and rel.suffix == ".json"
    assert cfg._resolve_journal_target(paths, {"kind": "state", "rel": rel.as_posix()}) == rr.marker_path(paths, "chat")


# A stack whose main has a REQUIRED post-start step: the one step a start runs with the config
# guard released (`_config_unstable`), so a save can land while the launch is still running.
_POST_START_MANIFEST = (
    '[[stack]]\nid = "s"\nname = "s"\nmain = "m"\n'
    '[[stack.component]]\nid = "m"\nname = "m"\nkind = "service"\nrun_argv = ["sleep", "60"]\n'
    'readiness = "process"\n'
    'post_steps = [{ kind = "exec", label = "p", required = true, argv = ["true"] }]\n')


@pytest.mark.needs_session
@pytest.mark.parametrize("save_during_launch", [True, False])
def test_a_restart_marker_saved_during_the_launch_survives_the_start(tmp_path, monkeypatch,
                                                                     save_during_launch):
    """A save that lands while the required post-start runs writes a newer restart marker: it
    describes configuration this launch never applied, so the start keeps it. A marker that was
    already there and did not change is the one this launch satisfies, so the start clears it."""
    from lhpc.core import restart_required as rr
    from lhpc.core import runtime_fs
    from lhpc.core.jobs import JobResult, JobState
    from lhpc.core.lifecycle import Lifecycle
    from lhpc.core.probes import RealSystem
    manifest = tmp_path / "m.toml"
    manifest.write_text(_POST_START_MANIFEST)
    svc = ControllerService(manifest_path=manifest, system=RealSystem(),
                            paths=Paths(runtime_root=tmp_path / "rt"))
    path = rr.marker_path(svc._paths, "s@r1")          # K5: the instance's own (a stack without bands: the first radio)
    runtime_fs.write_marker(svc._paths, path, svc.restart_marker_payload("s@r1", ["old"], ""))
    newer = svc.restart_marker_payload("s@r1", ["old", "newer"], "")

    # Stubbed collaborator, and why: the step's own process (it would run `true`); the start's
    # real `_run_post_start` hands it the released guard, and the save is the marker write a
    # concurrent Settings save makes there.
    def required_step(self, stack, comp, params=None, band="", timeout=0, on_log_open=None,
                      require_all=False, while_running=None, inst=None, daemon=None):
        with while_running:
            if save_during_launch:
                runtime_fs.write_marker(svc._paths, path, newer)
        return JobResult(name=f"post-{comp.id}", state=JobState.SUCCEEDED, returncode=0,
                         log_path="")
    monkeypatch.setattr(Lifecycle, "run_required_post_start", required_step)
    try:
        assert svc.start("s", apply=True).ok
        if save_during_launch:
            assert path.read_text() == newer                  # kept: newer than the launch
        else:
            assert not path.exists()                          # satisfied by this launch
    finally:
        assert svc.stop("s", apply=True).ok
