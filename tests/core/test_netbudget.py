"""A console request's network budget: on a request thread a network command gets at most the time left of the
45 s, and once less than 1 s is left nothing starts (answered as a timed-out command); outside a request, and under
`patient()`, every timeout is passed as given."""
from __future__ import annotations

import pytest

from lhpc.core import netbudget


@pytest.fixture
def clock(monkeypatch, fake_clock):
    monkeypatch.setattr(netbudget, "clock", fake_clock.monotonic)
    return fake_clock


def _runner(calls):
    def run(argv, timeout, **kw):
        calls.append((argv, timeout, kw))
        return "ran"
    return run


def test_outside_a_request_a_command_gets_its_whole_timeout(clock):
    calls = []
    assert (netbudget.limit(120.0), netbudget.fail_fast()) == (120.0, False)
    assert netbudget.run(_runner(calls), ["git", "fetch"], 120.0, env={"A": "1"}) == "ran"
    assert calls == [(["git", "fetch"], 120.0, {"env": {"A": "1"}})]


def test_on_a_request_a_command_gets_at_most_the_time_left(clock):
    calls = []
    with netbudget.request():
        assert netbudget.fail_fast()
        assert netbudget.limit(15.0) == 15.0
        clock.advance(40.0)
        netbudget.bounded(_runner(calls))(["git", "ls-remote"], timeout=15.0)
    assert calls == [(["git", "ls-remote"], 5.0, {})]


@pytest.mark.parametrize("spent", [45.0, 44.5])           # spent, and less than 1 s left
def test_a_spent_budget_starts_nothing_and_answers_as_timed_out(clock, spent):
    calls = []
    with netbudget.request():
        clock.advance(spent)
        res = netbudget.run(_runner(calls), ["git", "ls-remote"], 15.0)
        assert netbudget.limit(10.0) is None
    assert calls == []
    assert (res.returncode, res.timed_out) == (124, True)


def test_patient_keeps_whole_timeouts_and_the_request_resumes_after_it(clock):
    with netbudget.request():
        clock.advance(45.0)
        with netbudget.patient():
            assert (netbudget.limit(120.0), netbudget.fail_fast()) == (120.0, False)
        assert netbudget.limit(120.0) is None


def test_a_request_ends_unmarked_also_when_it_raises(clock):
    with pytest.raises(RuntimeError), netbudget.request():
        raise RuntimeError("route failed")
    assert (netbudget.fail_fast(), netbudget.limit(30.0)) == (False, 30.0)


def test_a_broken_call_may_be_tried_again_after_the_pause_but_never_on_a_request_thread(monkeypatch):
    slept = []
    monkeypatch.setattr(netbudget.time, "sleep", slept.append)
    monkeypatch.setattr(netbudget, "AGAIN_S", 3.0)
    assert netbudget.wait_to_try_again() is True and slept == [3.0]
    with netbudget.request():
        assert netbudget.wait_to_try_again() is False and slept == [3.0]
        with netbudget.patient():
            assert netbudget.wait_to_try_again() is True and slept == [3.0, 3.0]
