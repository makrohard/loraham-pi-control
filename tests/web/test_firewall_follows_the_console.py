"""What in the console and the command line makes LHPC bring the firewall up to date (`firewall_auto_pass`).

A save asks at once and every other web POST wakes the watch loop; looking at a page, or at the plan of a start, never
does. What a pass then does is in tests/host/test_firewall_auto.py.
"""
from __future__ import annotations

import types

import pytest

from lhpc.adapters.cli.main import main
from lhpc.adapters.web import app as web_app
from lhpc.core.services import ControllerService


@pytest.fixture
def passes(monkeypatch):
    """The `background` flag of every pass, in order."""
    seen = []
    monkeypatch.setattr(ControllerService, "firewall_auto_pass",
                        lambda self, background=False: seen.append(background))
    return seen


class _Waker:
    """The loop's event over a fake clock: `posts` are the moments of a web POST; a wait ends at the next of them or
    after its time."""

    def __init__(self, clock, posts=()):
        self.clock, self.posts, self._set = clock, list(posts), False

    def set(self):
        self._set = True

    def clear(self):
        self._set = False

    def is_set(self):
        return self._set

    def wait(self, timeout):
        if self.posts and self.posts[0] <= self.clock.now + timeout:
            self.clock.now = max(self.clock.now, self.posts.pop(0))
            self._set = True
        else:
            self.clock.advance(timeout)
        return self._set


@pytest.fixture
def waker(monkeypatch, fake_clock):
    def _make(*posts):
        w = _Waker(fake_clock, [fake_clock.now + p for p in posts])
        monkeypatch.setattr(web_app, "_POSTED", w)
        monkeypatch.setattr(web_app, "time", types.SimpleNamespace(monotonic=fake_clock.monotonic))
        return w
    return _make


class _Svc:
    def __init__(self, owed=False, broken=False, watched=False):
        self.passes, self.owed, self.broken, self._net_watched = [], owed, broken, lambda: watched

    def firewall_auto_pass(self, background=False):
        self.passes.append(background)
        if self.broken:
            raise RuntimeError("no")

    def webserver_apply_pending(self):
        return self.owed


def test_a_post_wakes_the_watch_loop_and_a_look_at_a_page_does_not(web, csrf, monkeypatch, passes):
    event = _Waker(None)
    monkeypatch.setattr(web_app, "_POSTED", event)
    client = web()
    token = csrf(client)
    for page in ("/", "/stacks", "/firewall/logs"):
        assert client.get(page).status_code == 200
    assert not event.is_set() and passes == []
    assert client.post("/firewall/refresh", data={"_csrf": token}).status_code in (302, 303)
    assert event.is_set() and passes == []                      # the loop asks, not the request


def test_a_woken_loop_runs_one_background_pass_per_post_and_waits_on(waker, fake_clock):
    began, svc = fake_clock.now, _Svc()
    event = waker(5.0, 42.0)
    web_app.network_watch_wait(60.0, lambda: svc)
    assert svc.passes == [True, True] and not event.is_set()
    assert fake_clock.now - began == pytest.approx(60.0, abs=0.2)


def test_without_a_post_the_loop_only_waits(waker, fake_clock):
    began, svc = fake_clock.now, _Svc()
    waker()
    web_app.network_watch_wait(300.0, lambda: svc)
    assert svc.passes == [] and fake_clock.now - began == pytest.approx(300.0, abs=0.2)


@pytest.mark.parametrize("interval, waited", [(300.0, 30.0), (60.0, 60.0)])
def test_a_fresh_deferred_apply_ends_a_long_wait(waker, fake_clock, interval, waited):
    began = fake_clock.now
    waker()
    web_app.network_watch_wait(interval, lambda: _Svc(owed=True))
    assert fake_clock.now - began == pytest.approx(waited, abs=0.2)


def test_the_first_access_point_ends_a_long_wait(waker, fake_clock):
    """Off and On right after it was made: the next pass is the one that starts it again."""
    began = fake_clock.now
    waker(5.0)
    web_app.network_watch_wait(300.0, lambda: _Svc(watched=True))
    assert fake_clock.now - began == pytest.approx(5.0, abs=0.2)


def test_a_pass_that_breaks_does_not_end_the_wait(waker, fake_clock):
    began, svc = fake_clock.now, _Svc(broken=True)
    event = waker(5.0)
    web_app.network_watch_wait(60.0, lambda: svc)
    assert svc.passes == [True] and not event.is_set() and fake_clock.now - began == pytest.approx(60.0, abs=0.2)


def test_the_firewall_pages_save_asks_at_once(web, csrf, passes):
    client = web()
    token = csrf(client)
    client.post("/firewall/configure", data={"_csrf": token, "mode": "secure-default"})
    assert passes == [False]
    client.post("/firewall/configure", data={"_csrf": token, "mode": "secure-default", "ap_enabled": "on"})
    assert passes == [False]                                      # refused, not saved: nothing to ask for


def test_the_commands_save_asks_and_its_status_does_not(passes):
    assert main(["firewall"]) == 0 and passes == []
    assert main(["firewall", "open-port", "add", "game", "5000"]) == 0
    assert passes == [False]
