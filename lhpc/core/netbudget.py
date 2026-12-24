"""A console request's network time: one budget per web request thread.

A page must not wait out download retries or long network timeouts: on a request thread a binary read makes one
attempt, and every network command gets at most the time left of `REQUEST_NET_S` (below nginx's 60 s); once that is
spent, nothing more starts. Everything else (the CLI, detached jobs, the background check, an install or update
itself under `patient()`) is not marked and keeps its full retries and timeouts."""
from __future__ import annotations

import threading
import time
from contextlib import contextmanager

from .probes.backends import CommandResult

REQUEST_NET_S = 45.0    # one request's network time, all its reads and commands together
MIN_S = 1.0             # less than this left counts as spent: a command never starts with a 0 or tiny timeout
AGAIN_S = 3.0           # the pause before a broken network call is tried once more
clock = time.monotonic  # the one clock of the budget; tests hand it a fake clock
_local = threading.local()


@contextmanager
def request():
    """Mark this thread as a console request for the block (a reused server thread starts clean again)."""
    _local.end = clock() + REQUEST_NET_S
    try:
        yield
    finally:
        _local.end = None


@contextmanager
def patient():
    """The block (an install or update itself) is not held to the request's budget: full retries and timeouts."""
    end, _local.end = getattr(_local, "end", None), None
    try:
        yield
    finally:
        _local.end = end


def fail_fast() -> bool:
    """True on a console request thread: one attempt, no retry waits."""
    return getattr(_local, "end", None) is not None


def wait_to_try_again() -> bool:
    """Whether a broken network call may be tried once more, after the pause; on a request thread at once False."""
    if fail_fast():
        return False
    time.sleep(AGAIN_S)
    return True


def limit(timeout: float) -> float | None:
    """`timeout` outside a request; on a request the time left, at most `timeout`; None once the budget is spent."""
    end = getattr(_local, "end", None)
    if end is None:
        return timeout
    left = end - clock()
    return min(timeout, left) if left >= MIN_S else None


def run(runner, argv: list, timeout: float, **kw):
    """`runner(argv, timeout=...)` within the budget; a spent budget starts nothing and answers as a timed-out
    command (exit 124), so the caller gives its own timed-out answer."""
    t = limit(timeout)
    if t is None:
        return CommandResult(124, "", "", timed_out=True)
    return runner(argv, timeout=t, **kw)


def bounded(runner):
    """`runner` as a callable of the same shape that runs within the budget (for helpers that take a runner)."""
    return lambda argv, timeout, **kw: run(runner, argv, timeout, **kw)
