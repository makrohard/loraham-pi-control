"""What a signal handler may do here: `AbortFlag`, the cooperative-abort flag shared by every detached-driver feature
(HMAC apply, auto-install), and `leave_lost_terminal`."""

from __future__ import annotations

import os
import stat


def leave_lost_terminal() -> None:
    """After a hang-up: stdout and stderr, when they are the lost terminal, go to /dev/null. Each print there would fail
    and could break off what still has to run."""
    with open(os.devnull, "wb", buffering=0) as null:
        for fd in (1, 2):
            if stat.S_ISCHR(os.fstat(fd).st_mode) and not os.isatty(fd):
                os.dup2(null.fileno(), fd)


class AbortFlag:
    """The signal handler only sets a bool (a handler must not take locks or do I/O); the runner polls it.
    One instance per feature, so features abort independently."""
    __slots__ = ("_v",)

    def __init__(self):
        self._v = False

    def request(self, *_signal_args):   # signal handler: signal.signal(sig, flag.request)
        self._v = True

    def requested(self) -> bool:        # poll / should_cancel predicate
        return self._v

    def reset(self):
        self._v = False
