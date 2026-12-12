"""The socket guard: no AF_UNIX path of the test process under the pytest basetemp (rule C9), and no real network
connection (rule D6).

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
own run proves its copy. Canaries: the tree's test_af_unix_path_guard* / test_socket_paths module.

D6 (this tree's copy only): `.connect` and `.connect_ex` of a TCP socket (AF_INET/AF_INET6, SOCK_STREAM) refuse any
host but `localhost` or a loopback literal, judged by its text and never resolved, and record it like a C9
refusal. A UDP connect sends nothing and passes; `bind` is not judged. Not covered: UDP `sendto`, DNS lookups and
a subprocess's own sockets. Canaries: tests/repo/test_network_guard_canaries.py.
"""
from __future__ import annotations

import ipaddress
import os
import pathlib
import socket

import pytest

_HITS: list[str] = []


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


def _refuse_network(sock, address):
    """D6: an in-process TCP connect to anything but loopback is refused; a host name is judged by its text. A UDP
    connect sends nothing (it only picks a route, as the webserver's own-address lookup does) and passes."""
    if (sock.family not in (socket.AF_INET, socket.AF_INET6) or sock.type != socket.SOCK_STREAM
            or not isinstance(address, tuple)):
        return
    host = address[0]
    if isinstance(host, bytes):                     # the socket module takes b"127.0.0.1" / b"localhost" too
        host = host.decode("ascii", "replace")
    try:
        local = host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        local = False
    if not local:
        why = f"D6: test attempted a real network connection to {host}:{address[1]} - fake it"
        _HITS.append(why)
        raise AssertionError(why)


@pytest.fixture(autouse=True)
def af_unix_path_guard(tmp_path_factory):
    check = _refuse_under(tmp_path_factory.getbasetemp())
    _HITS.clear()
    with pytest.MonkeyPatch.context() as mp:        # its own: a test's monkeypatch.undo() keeps the guard
        for name in ("bind", "connect", "connect_ex"):
            real = getattr(socket.socket, name)

            def guarded(self, address, _real=real, _name=name):
                check(self, address)
                if _name != "bind":
                    _refuse_network(self, address)
                return _real(self, address)
            mp.setattr(socket.socket, name, guarded)
        yield
    assert not _HITS, _HITS[0]


@pytest.fixture
def af_unix_hits():
    """The refusals recorded so far, for the test that provokes one on purpose (it clears them once it has
    checked the refusal)."""
    return _HITS
