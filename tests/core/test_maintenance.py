"""`lhpc.core.maintenance.run`: what the pass does when a task does not simply succeed or fail.
The task's service method is replaced by a fake with its real signature."""

import json
import time
from types import SimpleNamespace

import pytest

from lhpc.core import maintenance
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService


def _svc(tmp_path):
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    assert svc.bootstrap(apply=True).ok
    return svc


def test_ctrl_c_in_a_task_stops_the_pass(tmp_path, monkeypatch):
    """Only an `Exception` is a task's failure: a KeyboardInterrupt propagates, no later task
    runs and nothing is recorded."""
    svc = _svc(tmp_path)
    later = []

    def interrupted(self):
        raise KeyboardInterrupt
    monkeypatch.setattr(ControllerService, "crl_refresh_if_expired", interrupted)
    monkeypatch.setattr(ControllerService, "rflog_roll_native_all",
                        lambda self: later.append("rf-logs"))
    with pytest.raises(KeyboardInterrupt):
        maintenance.run(svc)
    assert later == [] and maintenance.read(svc._paths) == ("absent", {})


def test_a_record_that_cannot_be_written_is_the_passs_failure(tmp_path, monkeypatch):
    """Every task still ran; the pass returns, and says the record was not written."""
    svc = _svc(tmp_path)
    (tmp_path / "state" / "maintenance.json").mkdir()          # the record's place is taken
    out = maintenance.run(svc)
    assert [n for n in out if n != "record"] == [n for n, _ in maintenance.TASKS]
    outcome, message = out["record"]
    assert outcome is maintenance.Outcome.FAILED and message.startswith("maintenance.json not written: ")  # rule-10: no typed reason in this result; the sentence's lead names the refusal


def test_a_multi_line_error_is_recorded_as_one_line(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    monkeypatch.setattr(ControllerService, "cap_controller_logs",
                        lambda self: {"lhpc-web.log": "error: OSError\n  at\tline 2"})
    out = maintenance.run(svc)
    assert out["controller-logs"] == (maintenance.Outcome.FAILED,
                                      "lhpc-web.log: error: OSError at line 2")
    assert maintenance.failing(svc._paths)[0][2] == "lhpc-web.log: error: OSError at line 2"


def _up(monkeypatch, seconds):
    """The box runs for `seconds` since its boot, as the maintenance record counts it."""
    monkeypatch.setattr(maintenance, "time", SimpleNamespace(**{**vars(time), "monotonic": lambda: float(seconds)}))


@pytest.mark.parametrize("stamp, written, now, stale", [
    ("2020-01-01T00:00:00Z", 7200, 7260, False), ("2099-01-01T00:00:00Z", 7200, 8101, True),
    ("2099-01-01T00:00:00Z", 7200, 8100, False), ("2020-01-01T00:00:00Z", 90000, 900, False),
    ("2020-01-01T00:00:00Z", 90000, 901, True)],
    ids=["clock-stepped-forward", "clock-set-back", "three-cadences", "just-booted", "no-pass-since-the-boot"])
def test_the_records_age_does_not_follow_the_clock(tmp_path, monkeypatch, stamp, written, now, stale):
    """A clock change after a pass makes a current record neither stale nor an old one current."""
    paths = _svc(tmp_path)._paths
    _up(monkeypatch, written)
    maintenance.record(paths, {"clock-normalise": (maintenance.Outcome.OK, "")}, stamp)
    _up(monkeypatch, now)
    assert [(task, stamp in message) for task, _at, message in maintenance.failing(paths)] == [("record", True)] * stale


@pytest.mark.parametrize("up", [None, "7200", True, 7200.5], ids=["older-lhpc", "text", "bool", "fraction"])
def test_a_record_without_a_usable_pass_second_counts_from_the_boot(tmp_path, monkeypatch, up):
    """An older LHPC wrote none, a hand-edited file may hold anything: stale until a pass writes it, never an error."""
    paths = _svc(tmp_path)._paths
    tasks = {"clock-normalise": (maintenance.Outcome.OK, "")}
    _up(monkeypatch, 7260)
    maintenance.record(paths, tasks, "2026-12-01T10:00:00Z")
    file = tmp_path / "state" / "maintenance.json"
    data = json.loads(file.read_text())
    data.pop("up", None)
    file.write_text(json.dumps(data if up is None else {**data, "up": up}))
    assert [row[0] for row in maintenance.failing(paths)] == ["record"]
    maintenance.record(paths, tasks, "2026-12-01T10:05:00Z")
    assert maintenance.failing(paths) == []
