"""Signal-safe cooperative-abort flag shared by every detached-driver feature (HMAC apply, auto-install)."""

from __future__ import annotations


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
