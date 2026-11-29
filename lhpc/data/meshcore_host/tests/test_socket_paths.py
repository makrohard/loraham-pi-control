"""Canaries of the AF_UNIX path guard (rule C9, mc_af_unix_path_guard.py): each fails when this tree's guard
is not registered, stops refusing or recording an address under the basetemp (bind, connect, connect_ex; str,
bytes, PathLike), refuses a short, relative or abstract one or one whose `..` leaves the basetemp, or lets a
refusal pass that the code under test swallows - in the test itself or in a later fixture's teardown (a child
pytest run, which sees the teardown).
And the fake daemon keeps its sockets in a short dir of its own, removed when the fake is collected."""
from __future__ import annotations

import gc
import os
import pathlib
import socket
import subprocess
import sys

import pytest
from fake_loraham_daemon import FakeLoRaHAMDaemon

GUARD = "mc_af_unix_path_guard"                        # this tree's copy, as its conftest registers it
TREE = pathlib.Path(__file__).resolve().parent        # the directory that holds it
REFUSAL = "C9: AF_UNIX path under the pytest basetemp: "


def _refused(af_unix_hits, address, call=lambda s, a: s.connect(a)):
    with socket.socket(socket.AF_UNIX) as s, pytest.raises(AssertionError, match="^" + REFUSAL):
        call(s, address)
    assert af_unix_hits == [f"{REFUSAL}{os.fsdecode(address)} (use short_tmp_path)"]
    af_unix_hits.clear()                              # checked: the teardown must not fail this test


@pytest.mark.parametrize("method", ["bind", "connect", "connect_ex"])
def test_an_address_under_tmp_path_is_refused_and_recorded(tmp_path, af_unix_hits, method):
    _refused(af_unix_hits, str(tmp_path / "x.sock"), lambda s, a: getattr(s, method)(a))


@pytest.mark.parametrize("form", [os.fsencode, pathlib.Path], ids=["bytes", "pathlike"])
def test_a_bytes_or_pathlike_address_under_tmp_path_is_refused_and_recorded(tmp_path, af_unix_hits, form):
    _refused(af_unix_hits, form(str(tmp_path / "x.sock")))


def test_a_short_a_relative_an_abstract_and_an_escaping_address_pass(short_tmp_path, tmp_path, monkeypatch,
                                                                     af_unix_hits):
    with socket.socket(socket.AF_UNIX) as s:
        s.bind(str(short_tmp_path / "ok.sock"))
    assert (short_tmp_path / "ok.sock").is_socket()
    monkeypatch.chdir(tmp_path)                       # the file lands under tmp_path, the address stays short
    with socket.socket(socket.AF_UNIX) as s:
        s.bind("relative.sock")
    assert (tmp_path / "relative.sock").is_socket()
    abstract = f"\0lhpc-c9-canary-{os.getpid()}"
    with socket.socket(socket.AF_UNIX) as s:
        s.bind(abstract)
        assert s.getsockname() == os.fsencode(abstract)
    escaping = str(tmp_path / ".." / ".." / "c9-absent.sock")   # starts with the basetemp, normalizes out of it
    with socket.socket(socket.AF_UNIX) as s, pytest.raises(OSError):
        s.connect(escaping)                           # the guard passes it on: absent (or too long), never refused
    assert af_unix_hits == []
    _refused(af_unix_hits, str(tmp_path / "x.sock"))  # the guard is live in this very test


def test_this_tree_registers_its_guard_as_a_plugin(request):
    plugin = request.config.pluginmanager.get_plugin(GUARD)
    assert plugin is not None and pathlib.Path(plugin.__file__).resolve().parent == TREE


_CHILD_CONFTEST = '''
import socket

import pytest

import {guard}


def pytest_configure(config):
    if not config.pluginmanager.is_registered({guard}):
        config.pluginmanager.register({guard}, "{guard}")


@pytest.fixture(autouse=True)
def _a_late(request, tmp_path):
    yield
    if request.node.name == "test_plain":
        with socket.socket(socket.AF_UNIX) as s:
            try:
                s.connect(str(tmp_path / "late.sock"))
            except Exception:
                pass
'''

_CHILD_TESTS = '''
import socket


def test_swallowed(tmp_path):
    with socket.socket(socket.AF_UNIX) as s:
        try:
            s.connect(str(tmp_path / "x.sock"))
        except Exception:
            pass


def test_raised(tmp_path):
    with socket.socket(socket.AF_UNIX) as s:
        s.connect(str(tmp_path / "x.sock"))


def test_plain():
    pass
'''


def test_a_swallowed_refusal_fails_the_test_also_in_a_later_teardown(short_tmp_path):
    """The child conftest registers the guard as this tree's does; `_a_late` sorts before it, as the conftests'
    own `_...` autouse fixtures do, and its teardown connects after the test body."""
    (short_tmp_path / "conftest.py").write_text(_CHILD_CONFTEST.format(guard=GUARD))
    (short_tmp_path / "test_child.py").write_text(_CHILD_TESTS)
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    env.update(PYTHONPATH=str(TREE), COLUMNS="200")
    run = subprocess.run([sys.executable, "-m", "pytest", "-q", "-rfE", "-p", "no:cacheprovider",
                          f"--basetemp={short_tmp_path / 'bt'}", "--rootdir", str(short_tmp_path), "test_child.py"],
                         cwd=short_tmp_path, env=env, capture_output=True, text=True, check=False,
                         timeout=120)                 # a hang bound only (C10)
    assert f"ERROR test_child.py::test_swallowed - AssertionError: {REFUSAL}" in run.stdout, run.stdout
    assert f"FAILED test_child.py::test_raised - AssertionError: {REFUSAL}" in run.stdout, run.stdout
    assert f"ERROR test_child.py::test_plain - AssertionError: {REFUSAL}" in run.stdout, run.stdout


async def test_the_fake_daemon_keeps_its_sockets_out_of_its_root(tmp_path):
    d = FakeLoRaHAMDaemon(tmp_path, tx=True)
    await d.start()
    try:
        assert d.data_socket.is_socket() and d.config_socket.is_socket()
        assert d.data_socket.parent == d.config_socket.parent == d.socket_dir
        assert not d.socket_dir.is_relative_to(tmp_path)
    finally:
        await d.close()
    assert not d.data_socket.exists() and not d.config_socket.exists()


def test_a_fake_daemon_removes_its_socket_dir_when_it_is_collected(tmp_path):
    d = FakeLoRaHAMDaemon(tmp_path)
    socket_dir = d.socket_dir
    assert socket_dir.is_dir()
    del d
    gc.collect()
    assert not socket_dir.exists()
