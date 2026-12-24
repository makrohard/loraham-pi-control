"""Test-lab suite fixtures: make ControllerService pick up the lab provider (the same env
the devcontainer sets) for the whole session."""

import os
import re
import signal

import lab_af_unix_path_guard
import pytest


def pytest_configure(config):
    # rule C9: the AF_UNIX path guard, REGISTERED as a plugin (first up, last down); canaries in
    # testlab/tests/unit/test_af_unix_path_guard.py
    if not config.pluginmanager.is_registered(lab_af_unix_path_guard):
        config.pluginmanager.register(lab_af_unix_path_guard, "lab_af_unix_path_guard")
    config.addinivalue_line("markers", "slow: slow test (builds/containers)")
    config.addinivalue_line("markers", "lab_serial: the test resets a lab or runs a fake daemon: one such test at a time "
                                       "on the host (testlab/tests/conftest.py _lab_serial)")
    _end_the_run_on_sigterm(config)


def _end_the_run_on_sigterm(config):
    """A time limit (`timeout`) ends a run with SIGTERM, which by itself kills pytest before any teardown: a lab's fakes
    and its console, detached, lived on. The run ends as on Ctrl-C instead, teardowns included; a second SIGTERM does
    not cut them short. A child a test forked ends by the signal as before. The handler found is put back at the end."""
    run, ended = os.getpid(), []

    def end(signum, frame):
        if os.getpid() != run:
            signal.signal(signum, signal.SIG_DFL)
            os.kill(os.getpid(), signum)
        elif not ended:
            ended.append(signum)
            raise KeyboardInterrupt("SIGTERM")
    was = signal.signal(signal.SIGTERM, end)
    config.add_cleanup(lambda: signal.signal(signal.SIGTERM, was))


@pytest.fixture(autouse=True)
def _lab_serial(request):
    """G1-LF1, DEC-W384x: the product reads ANY `loraham_daemon` process on the host as a lab root's running daemon (the
    run state matches the exec name), so a lab reset or a LabServer beside a fake-daemon test of another worker, run or
    lane aborts "could not stop: daemon". A `lab_serial` test holds the host's lab lock (testing._hold_lab_lock, the one
    a LabServer holds) for its run: such tests and labs take turns across xdist workers, runs and lanes on this host;
    every other test stays parallel. A pytest the holding test runs itself (an ancestor holds it) does not wait."""
    from lhpc_testlab import testing
    if request.node.get_closest_marker("lab_serial") is None or testing.serial_held_by_ancestor():
        yield                                          # not one of them, or a pytest run by the holder itself
        return
    held = testing._hold_lab_lock(f"test {request.node.nodeid}", wait_s=1800.0)   # waits out a lab's lifetime
    os.environ["LHPC_LAB_SERIAL_HELD"] = str(os.getpid())
    try:
        yield
    finally:
        os.environ.pop("LHPC_LAB_SERIAL_HELD", None)
        testing._release_lab_lock(held)


@pytest.fixture(autouse=True)
def _lab_provider(monkeypatch):
    monkeypatch.setenv("LHPC_SYSTEM_PROVIDER", "lhpc_testlab.provider:build")


@pytest.fixture(autouse=True)
def _lab_fakes_stop_with_the_test(request):
    """Whatever lab root a test built under its tmp_path or short_tmp_path (the root itself or one or two levels down),
    the fakes its init/reset/reboot spawned (the fake gpsd, the APRS-IS sink, detached) stop when the test ends; a
    simulated reboot respawns the fake gpsd, so a test without a LabServer to stop left one behind on every run. Both are
    requested here, before the yield, so a short_tmp_path is removed only after its fakes were stopped from it."""
    folders = [request.getfixturevalue(name) for name in ("tmp_path", "short_tmp_path") if name in request.fixturenames]
    yield
    for tmp in folders:
        _stop_fakes_under(tmp)


@pytest.fixture(scope="session", autouse=True)
def _lab_fakes_stop_with_the_run(tmp_path_factory):
    """The same for a lab that outlives its test (the lanes' session `lab`): set up first, so torn down after it, and also
    when that lab never came up or has no stop of its own."""
    yield
    _stop_fakes_under(tmp_path_factory.getbasetemp())


def _stop_fakes_under(folder):
    from lhpc_testlab.testing import stop_lab_fakes
    for marker in (*folder.glob("state/testlab"), *folder.glob("*/state/testlab"), *folder.glob("*/*/state/testlab")):
        stop_lab_fakes(marker.parent.parent)


@pytest.fixture(scope="session")
def lab_banner():
    """The lab banner as an element, not a sentence: the one element the lab overlay injects
    into every page, identified by the class its own stylesheet addresses."""
    return re.compile(r'class="[^"]*\blab-banner\b')


@pytest.fixture
def short_tmp_path():
    """A temporary directory with a SHORT path, removed after the test, for a test that binds or names an
    AF_UNIX socket under it (the fake daemon's sockets, the release attribution sockets): a socket path is
    capped at 107 bytes, and `tmp_path` grows with `--basetemp`, xdist and the test's name, so under a long
    basetemp the same test failed for the path, not the behaviour (rule C9)."""
    import pathlib
    import shutil
    import tempfile
    d = tempfile.mkdtemp(prefix="lhpc-", dir="/tmp")
    try:
        yield pathlib.Path(d)
    finally:
        shutil.rmtree(d, ignore_errors=True)
