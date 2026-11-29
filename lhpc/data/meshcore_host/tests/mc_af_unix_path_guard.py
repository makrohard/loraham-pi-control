"""The AF_UNIX path guard (rule C9): no socket path of the test process under the pytest basetemp.

A socket path is capped at 107 bytes, and `tmp_path` grows with `--basetemp`, xdist and the test's name, so a
test whose socket sits under it fails for the path, not the behaviour, under a long basetemp - or passes for
the path, when the code under test treats "too long" like "absent". `short_tmp_path` gives a short directory
instead. While a test runs, `socket.socket.bind`, `.connect` and `.connect_ex` refuse an AF_UNIX address whose
literal string is absolute and under the basetemp (AssertionError) and record it; a recorded refusal fails the
test at teardown, also when the code under test caught it. The literal string counts, as the kernel's cap
does: a relative name after a chdir, a `/proc/self/fd/N/` path or an abstract name is short whatever the
basetemp, and passes.

The suite's `conftest.py` REGISTERS this module as a plugin (pytest_configure), so its autouse fixture is set
up before, and torn down after, every other function-scoped fixture, the conftest's own included. Outside it:
a socket of another process (a spawned fake binds in its own), a fixture of a wider scope (set up before the
guard), and an address given to sendto/sendmsg (no test or product code here sends a datagram to a path).
Each test tree carries its own copy (tests/, testlab/tests/, lhpc/data/meshcore_host/tests/); its fixtures
have the same names in every copy, so a process that collects two trees runs one of them: only each tree's
own run proves its copy. Here `short_socket_dir()` is the one maker of a short socket directory
(`short_tmp_path` and the fake daemon use it). Canaries: the tree's test_af_unix_path_guard* / test_socket_paths module.
"""
from __future__ import annotations

import os
import pathlib
import socket

import pytest

_HITS: list[str] = []


def short_socket_dir() -> pathlib.Path:
    """A new directory with a SHORT path (/tmp/lhpc-...) for AF_UNIX sockets, whatever the basetemp; the caller
    removes it (`short_tmp_path` after the test, the fake daemon when it is collected or at exit)."""
    import tempfile
    return pathlib.Path(tempfile.mkdtemp(prefix="lhpc-", dir="/tmp"))


def _refuse_under(base):
    def check(sock, address):
        if sock.family != socket.AF_UNIX or not isinstance(address, (str, bytes, os.PathLike)):
            return
        path = os.fsdecode(address)
        if os.path.isabs(path) and pathlib.Path(os.path.normpath(path)).is_relative_to(base):
            why = f"C9: AF_UNIX path under the pytest basetemp: {path} (use short_tmp_path)"
            _HITS.append(why)                       # failed at teardown even if the code under test swallows it
            raise AssertionError(why)
    return check


@pytest.fixture(autouse=True)
def af_unix_path_guard(tmp_path_factory):
    check = _refuse_under(tmp_path_factory.getbasetemp())
    _HITS.clear()
    with pytest.MonkeyPatch.context() as mp:        # its own: a test's monkeypatch.undo() keeps the guard
        for name in ("bind", "connect", "connect_ex"):
            real = getattr(socket.socket, name)

            def guarded(self, address, _real=real):
                check(self, address)
                return _real(self, address)
            mp.setattr(socket.socket, name, guarded)
        yield
    assert not _HITS, _HITS[0]


@pytest.fixture
def af_unix_hits():
    """The refusals recorded so far, for the test that provokes one on purpose (it clears them once it has
    checked the refusal)."""
    return _HITS
