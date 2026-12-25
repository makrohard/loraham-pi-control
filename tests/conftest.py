"""Shared test fixtures."""

from __future__ import annotations

import errno
import os
import subprocess
import sys

import pytest
# Q16 (package item 22): every test runs under the band-socket guard, an autouse fixture; its canaries are in
# tests/repo/test_band_socket_guard_canaries.py.
from band_socket_guard import band_socket_guard  # noqa: F401
# Rule C9: every test runs under the AF_UNIX path guard, REGISTERED as a plugin (not imported) so its fixture is
# first up and last down; its canaries are in tests/repo/test_af_unix_path_guard_canaries.py.
import af_unix_path_guard


def pytest_configure(config):
    if not config.pluginmanager.is_registered(af_unix_path_guard):
        config.pluginmanager.register(af_unix_path_guard, "af_unix_path_guard")


# Every git a test starts runs its automatic maintenance in the FOREGROUND: detached (git 2.55's
# default) it outlives `git commit` and can still hold its lock when the next git command runs
# (75e7972f measured it; CI 39085927348). Inherited by every helper that passes os.environ on; a
# helper that builds its env from scratch adds the same three keys (gitrepo.ENV, the _GIT_ENVs);
# one that sets GIT_CONFIG_COUNT itself keeps its own.
if "GIT_CONFIG_COUNT" not in os.environ:
    os.environ.update({"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "maintenance.autoDetach",
                       "GIT_CONFIG_VALUE_0": "false"})


def pytest_collection_modifyitems(config, items):
    # Skip (with a reason) in degenerate environments so the product's CORRECT strictness
    # (sid>0 identity, non-root perm fixtures) is not misread as a code failure. Never fires on a
    # normal desktop or the Raspberry Pi target (sid>0, non-root).
    import shutil
    no_session = os.getsid(0) == 0
    is_root = os.geteuid() == 0
    no_zstd = shutil.which("zstd") is None
    for it in items:
        if no_session and it.get_closest_marker("needs_session"):
            it.add_marker(pytest.mark.skip(
                reason="no real POSIX session (sid==0); run under `setsid` (identity_complete needs sid>0)"))
        if is_root and it.get_closest_marker("needs_nonroot"):
            it.add_marker(pytest.mark.skip(
                reason="running as root; the chmod permission fixture does not bind for root"))
        if no_zstd and it.get_closest_marker("requires_zstd"):
            it.add_marker(pytest.mark.skip(
                reason="host `zstd` binary not installed; the extraction boundary cannot be crossed "
                       "(install it with: sudo apt install -y zstd)"))

def pytest_runtest_setup(item):
    # A test that needs the repository's own `.git` (it clones the checkout, or reads its history)
    # has nothing to prove in a source export (`git archive`, a tarball): there it SKIPS, with the
    # reason. Under CI, which must run from a git checkout, the same absence is a broken checkout
    # and FAILS. Per test, at setup — a failure raised in a collection hook would abort the session.
    if item.get_closest_marker("needs_git_checkout"):
        import ci_env
        import repo_paths
        if not (repo_paths.REPO / ".git").exists():
            if ci_env.under_ci():
                pytest.fail("no .git in this checkout — CI must run from a git checkout "
                            "(needs_git_checkout)", pytrace=False)
            pytest.skip("not a git checkout (needs_git_checkout)")
    # A backup with a password runs the host `gpg`, its agent and `gpgconf` (optional dependencies):
    # the same rule. gpg's home, and so its agent socket, is under the test's root: short_tmp_path (C9).
    if item.get_closest_marker("needs_gpg"):
        import shutil

        import ci_env
        if "short_tmp_path" not in item.fixturenames:
            pytest.fail("a needs_gpg test roots gpg's home at short_tmp_path (C9)", pytrace=False)
        missing = " ".join(c for c in ("gpg", "gpg-agent", "gpgconf") if shutil.which(c) is None)
        if missing:
            if ci_env.under_ci():
                pytest.fail(f"no {missing} on this CI host (needs_gpg)", pytrace=False)
            pytest.skip(f"not installed: {missing} (needs_gpg; sudo apt install -y gpg gpg-agent)")


from lhpc.core.services import ControllerService
from lhpc.core.lifecycle import Lifecycle
from radios_fixture import NO_PID


def _keeping_the_real_signature(target, name, value):
    """A fake of an LHPC function or method — a lambda or def put over it with `monkeypatch.setattr`
    — accepts only the calls the REAL one accepts: each call is bound to the real signature first,
    so a call the production function would refuse (a renamed, removed or added parameter) fails
    the test loudly instead of being swallowed by a permissive fake. Anything else (a class, a
    callable object, a value, a non-LHPC target) is installed unchanged.

    A fake put over an earlier fake (the same attribute patched twice in one test) is checked
    against the production function too: each guard keeps the callable it stands for, and the
    current value is unwrapped to it — the guard's own `__module__` is the earlier fake's, so
    reading it would let the second fake in unchecked."""
    import functools
    import inspect
    import types
    if not inspect.isfunction(value):
        return value
    modular = inspect.ismodule(target) or isinstance(target, type)
    # a module function, or a method on its class (bound with `self`); a method put on one
    # instance has no `self`
    real = inspect.getattr_static(target, name, None) if modular else getattr(target, name, None)
    # A static or class method is a descriptor here, which `isfunction` would skip: check it by
    # the function it wraps, and install the fake as the same kind again — a staticmethod's call
    # passes no `self`, a classmethod's passes the class (`cls`) as the real one's does.
    kind = type(real) if isinstance(real, (staticmethod, classmethod)) else None
    if kind is not None:
        real = real.__func__
    while hasattr(real, "_lhpc_real"):             # an earlier guard: the function it stands for
        owner = getattr(real, "__self__", None)     # a class's guard read through the instance
        real = real._lhpc_real
        if owner is not None and inspect.isfunction(real):
            real = types.MethodType(real, owner)
    if not (inspect.ismethod(real) if kind is None and not modular
            else inspect.isfunction(real)):
        return value
    if not (getattr(real, "__module__", "") or "").startswith("lhpc."):
        return value
    signature = inspect.signature(real)
    where = f"{real.__module__}.{real.__qualname__}"

    @functools.wraps(value)
    def fake(*args, **kwargs):
        try:
            signature.bind(*args, **kwargs)
        except TypeError as exc:
            why = f"the fake of {where}{signature} was called in a way the real function refuses: {exc}"
            _SIGNATURE_VIOLATIONS.append(why)       # failed at teardown even if production swallows it
            raise TypeError(why) from None
        return value(*args, **kwargs)
    fake._lhpc_real = real
    return kind(fake) if kind is not None else fake


_UNSET = object()


def _owner_of(dotted):
    """`"pkg.mod.Cls.attr"` -> (the object holding `attr`, "attr"), as monkeypatch resolves it."""
    import importlib
    path, attr = dotted.rsplit(".", 1)
    parts = path.split(".")
    for i in range(len(parts), 0, -1):
        try:
            owner = importlib.import_module(".".join(parts[:i]))
        except ImportError:
            continue
        for part in parts[i:]:
            owner = getattr(owner, part)
        return owner, attr
    raise ImportError(dotted)


def _setattr(self, target, name, value=_UNSET, raising=True):
    if value is _UNSET:                             # the string form: setattr("pkg.mod.fn", value)
        owner, attr = _owner_of(target)
        return _real_setattr(self, owner, attr, _keeping_the_real_signature(owner, attr, name),
                             raising=raising)
    if isinstance(name, str):
        value = _keeping_the_real_signature(target, name, value)
    return _real_setattr(self, target, name, value, raising=raising)


# Every `monkeypatch.setattr` in this suite goes through the check (tests/repo/test_fake_signatures.py).
_real_setattr = pytest.MonkeyPatch.setattr
pytest.MonkeyPatch.setattr = _setattr
_SIGNATURE_VIOLATIONS: list[str] = []


@pytest.fixture(autouse=True)
def _fakes_called_as_the_real_function():
    """A refused call fails the test even when the production code under test catches the
    `TypeError` (a broad `except Exception` turning it into an ordinary failed result)."""
    _SIGNATURE_VIOLATIONS.clear()
    yield
    assert not _SIGNATURE_VIOLATIONS, _SIGNATURE_VIOLATIONS[0]


@pytest.fixture
def signature_violations():
    """The refused calls recorded so far, for the test that provokes one on purpose (it clears
    them once it has checked the refusal)."""
    return _SIGNATURE_VIOLATIONS


@pytest.fixture
def short_tmp_path():
    """A temporary directory with a SHORT path, removed after the test, for a test that binds an
    AF_UNIX socket under it (or validates a socket path, as the meshcom QEMU config does): a
    socket path is capped at 107 bytes, and `tmp_path` grows with `--basetemp` and the test's
    name, so under a long basetemp the same test failed for the path, not the behaviour."""
    import pathlib
    import shutil
    import tempfile
    d = tempfile.mkdtemp(prefix="lhpc-", dir="/tmp")
    try:
        yield pathlib.Path(d)
    finally:
        shutil.rmtree(d, ignore_errors=True)


@pytest.fixture(autouse=True)
def _empty_source_cache():
    """ISOLATION: the process keeps cached source probes across service instances
    (`lhpc/core/source_cache.py`); each test starts with none, as a CLI command does."""
    from lhpc.core import source_cache
    source_cache.SHARED.clear()
    yield
    source_cache.SHARED.clear()


@pytest.fixture(autouse=True)
def _isolated_runtime_root(monkeypatch, tmp_path_factory):
    """HERMETIC: never let a test resolve the operator's REAL deployment root. Tests that call the
    CLI `main()` without constructing Paths themselves fall back to the LHPC_RUNTIME_ROOT /
    ~/loraham-pi-control default — on a developer box that is a LIVE deployment, and its state (a
    running auto-install's admission markers, update requests, …) leaked straight into assertions
    (live find: the whole suite went red while an auto-install ran on the same machine). Point the
    env default at a fresh per-test directory; tests that pass explicit Paths are unaffected."""
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path_factory.mktemp("ambient-root")))
    # HERMETIC too: GitHub's hosted runners execute under systemd, which sets INVOCATION_ID
    # ambiently — flipping every CLI-context test into the managed-unit/web branches (live find:
    # four webserver-apply failures on every CI leg while the same suite was green on the Pi).
    # Tests that exercise the managed context set INVOCATION_ID explicitly and are unaffected.
    monkeypatch.delenv("INVOCATION_ID", raising=False)


@pytest.fixture(autouse=True)
def _no_pause_before_a_network_call_is_tried_again(monkeypatch):
    """No test waits out the pause of `netbudget.wait_to_try_again` in real time."""
    from lhpc.core import netbudget
    monkeypatch.setattr(netbudget, "AGAIN_S", 0.0)


@pytest.fixture(autouse=True)
def _no_ci_branch(monkeypatch):
    """HERMETIC: tools/check_houserules.py judges the branch CI names (GITHUB_HEAD_REF, else GITHUB_REF_NAME), and
    every checker a test starts inherits the environment: the runner's own branch must never decide a test. A test
    that needs one passes it to the checker explicitly."""
    for name in ("GITHUB_HEAD_REF", "GITHUB_REF_NAME"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _no_binary_network(monkeypatch):
    """HERMETIC: the binary channel is the first lhpc feature that can fetch over HTTPS, and the
    CLI/web defaults route the three heavy stacks through it. A test that reaches the real
    release would be slow, flaky and dependent on what is published RIGHT NOW — fail loudly
    instead. Tests that exercise the transaction stub `_http_get` themselves (their monkeypatch
    runs after this fixture and wins)."""
    from lhpc.core import binary_install as _bi

    def _refuse(url, *_a, **_k):
        raise AssertionError(
            f"test attempted a real binary-channel download: {url} — stub "
            "lhpc.core.binary_install._http_get / _open_stream, or pick a source channel")

    # BOTH doors: `_http_get` fetches the index, `_open_stream` streams the asset itself.
    monkeypatch.setattr(_bi, "_http_get", _refuse)
    monkeypatch.setattr(_bi, "_open_stream", _refuse)


@pytest.fixture(autouse=True)
def _no_pip_install(monkeypatch):
    """A test must never install into the developer's venv.

    `self-update` really runs `<python> -m pip install -e <root>` after an advance. A test that
    lets that through installs a throwaway package from a pytest tmp dir into the shared venv and
    breaks the NEXT run, not its own: the editable finder then points `lhpc` at a directory that
    no longer exists, and 4,500 tests stop collecting with a FileNotFoundError that names /tmp and
    never names pip. Same shape as `_no_binary_network` above: turn a silent poisoning into a loud
    failure in the test that causes it.
    """
    from lhpc.core.probes.backends import RealCommandRunner
    real = RealCommandRunner.run

    def guarded(self, argv, timeout=None, *a, **kw):
        av = [str(x) for x in argv]
        if "pip" in " ".join(av[:3]) and "install" in av:
            raise AssertionError(
                f"a test tried to install into the developer's venv: {av!r} — stub the runner")
        return real(self, argv, timeout, *a, **kw)

    monkeypatch.setattr(RealCommandRunner, "run", guarded)


@pytest.fixture(autouse=True)
def _venv_records_this_version(monkeypatch):
    """HERMETIC: the version the test venv's install recorded is the developer's, not the box's
    (a venv installed from an older checkout records an older one), and `venv_unsynced` would
    read every checkout as unsynced. Pin it to this checkout's version; the tests about an
    unsynced venv set their own."""
    from lhpc.core import selfupdate
    monkeypatch.setattr(selfupdate, "installed_version", lambda: selfupdate.__version__)


@pytest.fixture(autouse=True)
def _no_shell_execution():
    """SAFETY: nothing LHPC runs may go through a shell.

    Every launch, build, test and web job is structured argv with `shell=False`, so a validated
    operator value can never merge with an option, change the executable, or become shell syntax.
    This watches the real `subprocess` entry points for the WHOLE suite, so any driven flow that
    started passing a truthy `shell=` fails in the test that reached it — a behavioural check that
    a source scan of three chosen modules could not make, and that no comment or refusal message
    can trip. The other half of the invariant (the argv LHPC actually spawns is the real
    executable, never a shell) is owned by
    `tests/core/test_structured_exec.py::test_started_process_argv_is_not_a_shell`.
    """
    import subprocess
    originals = {n: getattr(subprocess, n) for n in
                 ("Popen", "run", "call", "check_call", "check_output")}

    def guarded(name, fn):
        def wrapper(*args, **kwargs):
            if kwargs.get("shell"):
                raise AssertionError(
                    f"subprocess.{name} was called with shell={kwargs['shell']!r} — LHPC runs "
                    "structured argv with shell=False, never a shell")
            return fn(*args, **kwargs)
        return wrapper

    for name, fn in originals.items():
        setattr(subprocess, name, guarded(name, fn))
    try:
        yield
    finally:
        for name, fn in originals.items():
            setattr(subprocess, name, fn)


@pytest.fixture(autouse=True)
def _fw_host_isolation(monkeypatch, tmp_path_factory):
    """HERMETIC: the managed-firewall READ side consults HOST-GLOBAL paths (/etc/lhpc,
    /etc/systemd/system wants, /run/lhpc-firewall/check.json). On a box where the operator has
    actually applied the firewall those artifacts exist, every test service reads integration
    'present', and the exposure gate goes red across the whole suite (live find: 24 failures the
    hour the firewall was installed on the dev Pi). Default the class-level readers to the
    fresh-machine answer and point the receipt at an empty per-test path; firewall tests that
    exercise these functions stub them per-INSTANCE (or pass explicit paths) and are unaffected."""
    from lhpc.core import firewall as fwm
    from lhpc.core.services import ControllerService
    monkeypatch.setattr(ControllerService, "_fw_integration_state", lambda self: "absent")
    monkeypatch.setattr(ControllerService, "_fw_units_enabled", lambda self: False)
    monkeypatch.setattr(fwm, "RECEIPT_PATH",
                        str(tmp_path_factory.mktemp("fw-iso") / "check.json"))


@pytest.fixture(autouse=True)
def _home_isolation(monkeypatch, tmp_path_factory):
    """HERMETIC: HOME is host-global, and `_user_unit_dir()` resolves `~/.config/systemd/user` from
    it. So the managed-unit verdict depended on whether the developer had lhpc installed: on this
    Pi the real units point at the real root, read FOREIGN against a temp runtime root, and the
    post-update refresh returned "not this deployment's — left untouched" (ok); on a CI runner with
    no units at all it ran the repair and failed. Three self-update tests passed here and failed
    there for that reason alone — and nothing in the suite said so.

    Point HOME at an empty per-test directory: the fresh-machine answer, identical everywhere.
    Tests that need a populated HOME set it themselves (their monkeypatch runs after this one and
    wins), which is why this redirects HOME rather than patching `_user_unit_dir` — patching the
    method would have overridden those tests' own redirect."""
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home-iso")))


@pytest.fixture(autouse=True)
def _hermetic_systemd_roots(monkeypatch, tmp_path_factory):
    """HERMETIC: the unit drop-in search (`updater_units._has_dropin`, reached by every
    unit-integrity / self-update status path) reads the system and runtime systemd dirs —
    /etc/systemd/user, /run/systemd/user and $XDG_RUNTIME_DIR/systemd/{user.control,transient,
    user,generator*} — next to the per-user ones under HOME (isolated above). A host's own drop-in
    (a distro's or an admin's type-wide `service.d/`) then read every canonical unit as overridden.
    Point them all at an empty per-test directory; a test that plants one there reads the roots
    back from `updater_units._SYSTEM_ROOTS` / $XDG_RUNTIME_DIR, or sets its own (its monkeypatch
    runs after this one and wins).

    The environment reaches a child interpreter, the module tuple does not: the post-update
    `python -m lhpc.core.updater_units verify-set` (a real NEW interpreter, by design) read the
    host's /etc/systemd/user again. That one argv is run as `python -c` with the same roots set
    before `_main` — still a new interpreter running the same verify-set.

    The user's own systemd is out of reach too, else a self-update test restarts a console that runs
    on the developer's machine: the command runner copies its environment at import, so that copy is
    redirected as well, and the session bus address is dropped from both."""
    import subprocess as _sp

    from lhpc.core import updater_units as _uu
    from lhpc.core.probes import backends as _backends
    base = tmp_path_factory.mktemp("systemd-iso")
    roots = (base / "etc/systemd/user", base / "run-system/systemd/user")
    monkeypatch.setattr(_uu, "_SYSTEM_ROOTS", roots)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(base / "run"))
    monkeypatch.setitem(_backends._FIXED_ENV, "XDG_RUNTIME_DIR", str(base / "run"))
    monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)
    monkeypatch.delitem(_backends._FIXED_ENV, "DBUS_SESSION_BUS_ADDRESS", raising=False)
    monkeypatch.setenv("XDG_DATA_DIRS", str(base / "usr/share"))
    monkeypatch.setenv("XDG_CONFIG_DIRS", str(base / "etc/xdg"))
    boot = ("import sys\nfrom pathlib import Path\nfrom lhpc.core import updater_units as U\n"
            f"U._SYSTEM_ROOTS = tuple(Path(p) for p in {[str(r) for r in roots]!r})\n"
            "raise SystemExit(U._main(sys.argv))\n")
    real_run = _sp.run

    def run(argv, *a, **k):
        av = list(argv) if isinstance(argv, (list, tuple)) else None
        if av is not None and [str(x) for x in av[1:3]] == ["-m", "lhpc.core.updater_units"]:
            argv = [av[0], "-c", boot, *av[3:]]
        return real_run(argv, *a, **k)

    monkeypatch.setattr(_sp, "run", run)


from lhpc.core import service_system as _service_system  # noqa: E402
_REAL_KERNEL_TIME_STATE = _service_system.read_kernel_time_state


@pytest.fixture(autouse=True)
def _synced_kernel_clock(monkeypatch):
    """HERMETIC: the kernel's clock-sync state (`ntp_adjtime`) is host state. Every certificate path
    is clock-gated, so on an unsynchronised host (a container, a Pi before NTP) about fifty PKI
    tests failed at the gate for the host's reason, not the code's. Every test sees a synchronised
    clock; a test about the clock sets its own state (its monkeypatch runs after this one and
    wins), and a test of the reader itself requests `real_kernel_time_state`."""
    monkeypatch.setattr(_service_system, "read_kernel_time_state",
                        lambda: {"synced": True, "maxerror_us": 1000})


@pytest.fixture
def real_kernel_time_state(monkeypatch):
    """The real `read_kernel_time_state`, for the tests of the reader itself."""
    monkeypatch.setattr(_service_system, "read_kernel_time_state", _REAL_KERNEL_TIME_STATE)


@pytest.fixture(autouse=True)
def _default_display(request, monkeypatch):
    """A graphical session is part of the working-box BASELINE, like the radios above.

    `display_available()` globs for a live compositor socket (`/run/user/<uid>/wayland-*`,
    `/tmp/.X11-unix/X*`) — real host evidence, outside the injected System. So a GUI-capable
    component (`loraham-voice`, `sideband`) STARTED on the developer's desktop Pi and came back
    SKIPPED("needs a graphical session") on a headless CI runner: three tests asserted a start
    outcome here and got a skip there. Default it to present; tests about the detection itself
    take @pytest.mark.no_default_display."""
    if request.node.get_closest_marker("no_default_display"):
        return
    from lhpc.core.services import ControllerService
    monkeypatch.setattr(ControllerService, "display_available", staticmethod(lambda: True))


@pytest.fixture(autouse=True)
def _default_user_bus(request, monkeypatch):
    """A deployed box has dbus-user-session (the console's units need its user D-Bus); a test host or FakeSystem
    may not. So the test BASELINE has it; tests about the missing package opt out with
    @pytest.mark.no_default_user_bus (then the real socket-unit probe runs on the injected fs)."""
    if request.node.get_closest_marker("no_default_user_bus"):
        return
    from lhpc.core import deps
    monkeypatch.setattr(deps, "user_bus_installed", lambda fs: True)


@pytest.fixture(autouse=True)
def _default_hardware(request, monkeypatch):
    """A fresh install has NO radio hardware configured (the daemon refuses to start), but nearly every
    test exercises a working box. So the test BASELINE defaults to the LoRaHAM dual-radio setup — i.e.
    a `[radio]`-less runtime resolves to 'loraham' — mirroring a deployed unit. Tests about the
    unconfigured state opt out with @pytest.mark.no_default_hardware (then the true 'unset' default
    applies). A test that writes its own `[radio].hardware` overrides this either way."""
    if request.node.get_closest_marker("no_default_hardware"):
        return
    from lhpc.core import config as _config
    from lhpc.core import radios as _radios
    monkeypatch.setattr(_config, "HW_DEFAULT", "loraham", raising=False)
    # S2 (CLEANUP-DESIGN-v13): the hardware list decides the bands, never the setup. The baseline box is the list
    # `lhpc hardware loraham` writes (r1 on 433, r2 on 868); a runtime that writes its own list keeps it.
    real = _radios.load

    def load(paths, models=None):
        state = real(paths, models)
        if state.kind != _radios.ABSENT:
            return state
        return _radios.State(_radios.VALID, radios=(_radios.Radio("r1", "LoRaHAM 433", "loraham", "433"),
                                                     _radios.Radio("r2", "LoRaHAM 868", "loraham", "868")))
    monkeypatch.setattr(_radios, "load", load)


@pytest.fixture
def set_call():
    """Configure a licensed callsign — as a FIXTURE, so no test module imports another."""
    return _set_call


def _set_call(svc, callsign="XX0XXA"):
    """Configure a valid operator callsign so a LICENSED stack (chat/graywolf/voice/meshcom) passes
    CALL-enforcement — the realistic precondition for starting one. Returns the service."""
    from lhpc.core.config import save_operator_config
    save_operator_config(svc._paths, callsign)
    svc._invalidate_config()
    return svc

# Real-but-harmless spawn shim: ownership recording now requires a COMPLETE /proc
# identity, so tests that "start" something must spawn a real process (a detached
# `sleep`) rather than a fake pid. Every spawned sleeper is reaped after its test (`_reap_real_spawns`).
_SPAWNED: list = []


@pytest.fixture
def real_spawn():
    """The real-spawn shim as a FIXTURE, so a test in any directory gets it without importing
    another test module (see tests/README.md: a test module never imports a test module)."""
    return _real_spawn


def _real_spawn(argv, log, cwd=None, env=None):
    """A `spawn` callable for Lifecycle that launches a real detached `sleep` (its own
    session, so it is an LHPC-ownable session leader) and returns its pid. The log path
    is created so callers that read it work."""
    try:
        open(str(log), "a").close()
    except OSError:
        pass
    p = subprocess.Popen(["sleep", "300"], start_new_session=True,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    _SPAWNED.append(p)
    return p.pid


@pytest.fixture(autouse=True)
def _reap_real_spawns():
    """Isolates the host from the real processes `real_spawn` starts: after every test, each
    detached `sleep` it spawned is killed and reaped, so none outlives the test that made it."""
    yield
    while _SPAWNED:
        p = _SPAWNED.pop()
        try:
            p.kill(); p.wait(timeout=2)
        except Exception:
            pass


@pytest.fixture
def web_admission_waits_for_the_child(monkeypatch):
    """For a test whose web Start spawns the REAL `lhpc _stack-start` child: the parent's admission handshake
    reads the child's admission once the child has decided it. Production polls the job marker for a fixed 3 s,
    and a real child on a busy machine takes longer than that to start and decide, so the parent would render
    `pending` by time alone. This waits until the marker leaves `starting` (the child's decision), then runs the
    production handshake, 3 s bound and all, on it. A child that never decides still renders `pending`, after
    the hang guard."""
    import time

    from lhpc.core import jobresult
    real = ControllerService._web_admit_handshake

    def handshake(self, log, attempt_id):
        end = time.monotonic() + 120               # wallclock: hang guard only; the child's decision ends the wait
        while (jobresult.read_one(self._paths, log) or {}).get("state") == "starting":
            if time.monotonic() >= end:            # wallclock: the hang guard above
                break
            time.sleep(0.05)                       # wallclock: poll tick of the child's job marker
        return real(self, log, attempt_id)
    monkeypatch.setattr(ControllerService, "_web_admit_handshake", handshake)


@pytest.fixture(autouse=True)
def _no_daemon_verify_wait(monkeypatch):
    """The daemon-start CONF-socket verification waits seconds in production; the
    FakeSystem never simulates the daemon coming up, so disable the wait in tests
    (the start path is still exercised; it just reports success immediately).

    Also disable the post-launch identity-observation wait by default: most tests
    inject a fake spawn whose pid is not a real /proc process. Tests that exercise
    the real ownership/identity path set OBSERVE_TIMEOUT_S explicitly."""
    monkeypatch.setattr(ControllerService, "DAEMON_VERIFY_TIMEOUT_S", 0.0)
    monkeypatch.setattr(ControllerService, "ENDPOINT_VERIFY_TIMEOUT_S", 0.0)
    monkeypatch.setattr(Lifecycle, "OBSERVE_TIMEOUT_S", 0.0)


# --- session-wide propagation of unhandled THREAD exceptions -------------------------------------
# An exception in a thread's run() is otherwise only a PytestUnhandledThreadExceptionWarning that never
# fails CI. Record every such exception and FAIL the session at the end (with thread + traceback), so a
# leaked/racy test thread is a hard failure, not a warning. It does NOT suppress or filter the warning.
import threading as _threading  # noqa: E402
import traceback as _traceback  # noqa: E402

_THREAD_EXCEPTIONS: list = []
_prev_thread_hook = _threading.excepthook


def _record_thread_exception(args):  # noqa: ANN001
    _THREAD_EXCEPTIONS.append(
        "".join(_traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback))
        + f"(thread: {getattr(args.thread, 'name', '?')})")
    if _prev_thread_hook is not None:
        _prev_thread_hook(args)


_threading.excepthook = _record_thread_exception


def pytest_sessionfinish(session, exitstatus):  # noqa: ANN001
    if _THREAD_EXCEPTIONS:
        tr = session.config.pluginmanager.get_plugin("terminalreporter")
        if tr is not None:
            tr.write_line(f"\nFAIL: {len(_THREAD_EXCEPTIONS)} unhandled thread exception(s):\n"
                          + "\n---\n".join(_THREAD_EXCEPTIONS))
        session.exitstatus = 1


@pytest.fixture(autouse=True)
def _no_host_processes(monkeypatch):
    """HERMETIC: a service built without an injected System (every CLI `main()` call, a default
    `ControllerService()`, an explicit `RealSystem()`) reads the HOST's process and socket tables
    through `RealProcFs`. What the developer's machine happens to run then decides the test:
    with the MeshCom emulator running, `lhpc gps --source fixed` was refused "in use by:
    meshcom-qemu" (R12). Pin those reads to a box where nothing runs — the empty
    `FakeSystem`'s answers — and the unit probe (`systemctl show`) to one without the unit. A test that needs a
    process, a listener or a unit injects its own System.
    Proven by `tests/repo/test_suite_hygiene.py::test_a_process_running_on_the_host_is_invisible_to_the_suite` and
    `::test_a_unit_running_on_the_host_is_invisible_to_the_suite`."""
    from lhpc.core.probes import backends, systemd
    monkeypatch.setattr(backends.RealProcFs, "cmdlines", lambda self: {})
    monkeypatch.setattr(backends.RealProcFs, "tcp_listeners", lambda self: [])
    monkeypatch.setattr(backends.RealProcFs, "owner_pid", lambda self, inode, budget_s: (None, False))
    monkeypatch.setattr(backends.RealProcFs, "socket_owners", lambda self, budget_s: {})
    real_run = backends.RealCommandRunner.run

    def run(self, argv, timeout, cwd=None, env=None, stdin_text=None):
        if argv[0] == "systemctl" and argv[-1] == systemd._PROPS:                         # the unit probe's argv
            return backends.CommandResult(0, "LoadState=not-found\nActiveState=inactive\nSubState=dead\n", "")
        return real_run(self, argv, timeout, cwd=cwd, env=env, stdin_text=stdin_text)
    monkeypatch.setattr(backends.RealCommandRunner, "run", run)


def _ppid(pid):
    try:
        with open(f"/proc/{pid}/stat") as fh:
            return int(fh.read().rsplit(")", 1)[1].split()[1])
    except (OSError, ValueError, IndexError):
        return None


@pytest.fixture
def dead_pid():
    """A pid no process has (C13): a child that has ended and been reaped."""
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    assert child.wait() == 0
    return child.pid


@pytest.fixture(autouse=True)
def _no_fake_spawn_of_a_host_pid(monkeypatch):
    """HERMETIC (tests/README C12): `Lifecycle` records a spawn's identity from the HOST's /proc whatever
    System is injected. A fake spawn that returns a possible pid (4321) records a host process as LHPC's own
    when the host runs it. A pid below `radios_fixture.NO_PID` that is not a child of this process fails the
    test where it is captured; `pytest.fail` is a BaseException, so no `except Exception` hides it.
    A pid one of Lifecycle's two real spawns returned is this process's own child even when it has already
    ended and been reaped (its Popen is dropped on return, so /proc no longer names its parent): those pids are
    recorded at the spawn and pass; a test's fake spawn replaces the wrapper, so its pid is still checked.
    Proven by tests/repo/test_suite_hygiene.py::test_a_fake_spawn_pid_never_names_a_host_process."""
    real, real_spawn, real_post = Lifecycle._capture_identity, Lifecycle._real_spawn, Lifecycle._spawn_post_runner
    spawned = set()

    def spawn(self, *args, **kwargs):
        pid = real_spawn(self, *args, **kwargs)
        spawned.add(pid)
        return pid

    def post_runner(self, *args, **kwargs):
        pid, arm = real_post(self, *args, **kwargs)
        spawned.add(pid)
        return pid, arm

    def capture(self, pid):
        if isinstance(pid, int) and pid < NO_PID and pid not in spawned and _ppid(pid) != os.getpid():
            pytest.fail(f"a fake spawn returned pid {pid}, a possible host process: return radios_fixture.NO_PID")
        return real(self, pid)
    monkeypatch.setattr(Lifecycle, "_capture_identity", capture)
    monkeypatch.setattr(Lifecycle, "_real_spawn", spawn)
    monkeypatch.setattr(Lifecycle, "_spawn_post_runner", post_runner)


@pytest.fixture(autouse=True)
def _no_host_gpsd(monkeypatch):
    """HERMETIC: the `auto` GPS source probes the HOST's /proc/net/tcp for a localhost gpsd.
    On a dev box that happens to run one, every default-config test would resolve auto->gpsd
    and admit feeds/claims the test never asked for. Pin the probe to the fresh-machine
    answer; tests exercising auto resolution monkeypatch `lhpc.core.gps.local_gpsd_listening`
    themselves (the memo lives inside the real function, so patching here bypasses it too)."""
    from lhpc.core import gps as gps_mod
    monkeypatch.setattr(gps_mod, "local_gpsd_listening", lambda: False)


@pytest.fixture(autouse=True)
def _no_daemon_socket_is_no_connect(monkeypatch):
    """The real unix client on a path where no file is answers like the kernel, before the socket guard (rule C9)
    sees a connect: a service built without an injected System asks for the daemon's sockets in its own runtime
    root, a long path under the pytest basetemp."""
    from lhpc.core.probes import backends

    def wrapped(real):
        def call(self, path, *args):
            if not os.path.exists(path):
                raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), path)
            return real(self, path, *args)
        return call
    for name in ("request", "send"):
        monkeypatch.setattr(backends.RealUnixClient, name, wrapped(getattr(backends.RealUnixClient, name)))


@pytest.fixture(autouse=True)
def _no_host_sshd(monkeypatch):
    """HERMETIC: until a box's open ports are written, a service built without an injected System
    (every CLI `main()` call) seeds its first rows from the HOST's /etc/ssh: a developer's sshd with
    `Port 2222` then changes the rows a test sees. Pin that host read (etc_root "/") to an sshd that
    names no port; a test that needs sshd ports injects a `FakeSystem(etc_root=...)`."""
    from lhpc.core import open_ports
    real = open_ports.sshd_config_ports
    monkeypatch.setattr(open_ports, "sshd_config_ports",
                        lambda etc_root: set() if str(etc_root) == "/" else real(etc_root))


@pytest.fixture
def lane_split_manifest(tmp_path):
    """The shipped manifest with meshtastic's jsoncpp require held on `stable` + `dev` only, written beside the test:
    a requirement whose lanes differ, so a test tells which lane a gate judged (the shipped requires hold on every
    source lane). Returns its path, for `ControllerService(manifest_path=...)`."""
    from lhpc.core.manifest import default_manifest_path
    tail = '\n    install = "sudo apt install -y libjsoncpp-dev"'
    text = default_manifest_path().read_text()
    assert text.count('sources = ["pinned", "stable", "dev"]' + tail) == 1
    path = tmp_path / "manifest-lane-split.toml"
    path.write_text(text.replace('sources = ["pinned", "stable", "dev"]' + tail, 'sources = ["stable", "dev"]' + tail))
    return path


@pytest.fixture
def manifest_with_moved_input():
    """The shipped manifest's text with one `build_inputs` entry moved — the way a bump does it:
    the recorded `value` and the token the consuming step renders move together
    (`drift=False`; every copy of the token moves), or only the recipe's tokens move and the recorded value stays behind
    (`drift=True`, which the loader must refuse). The current values are read from the manifest,
    never written into a test, so a routine pin bump changes nothing here. Returns
    `(text, old_value)`; with `decoy=True` a step carrying the OLD token is added right after
    the drifted step, in another command, to prove it cannot stand in for the real one."""
    import re as _re
    import tomllib as _tomllib

    from lhpc.core.manifest import default_manifest_path

    def _apply(cid, name, new_value, *, drift=False, decoy=False):
        text = default_manifest_path().read_text()
        entry = None
        for stack in _tomllib.loads(text)["stack"]:
            for comp in stack.get("component", []):
                if comp.get("id") != cid:
                    continue
                for item in comp.get("build_inputs", []) or []:
                    if item.get("name") == name:
                        entry = item
        assert entry is not None, f"component {cid!r} has no build input named {name!r}"
        old = str(entry["value"])
        if new_value is None:                    # a value that merely STARTS with the recorded one
            new_value = old + "0"
        rendered, moved = entry["token"].replace("{value}", old), entry["token"].replace("{value}", new_value)
        out, hits, header = [], 0, None
        for line in text.splitlines(keepends=True):
            if line.strip() == "[[stack.component.build_steps]]":
                header = len(out)
            if "argv" in line and entry["command"] in line and f'"{rendered}"' in line:
                line = line.replace(f'"{rendered}"', f'"{moved}"')
                hits += 1
                if decoy and line.lstrip().startswith("argv"):   # a [[build_steps]] table: a table of its own
                    out.insert(header, f'[[stack.component.build_steps]]\nargv = ["printf", "{rendered}"]\n')
                elif decoy:
                    indent = line[:len(line) - len(line.lstrip())]
                    out.append(line)
                    line = f'{indent}{{ argv = ["printf", "{rendered}"] }},\n'
            elif not drift and f'name = "{name}"' in line:
                line, n = _re.subn(r'value = "%s"' % _re.escape(old), f'value = "{new_value}"', line, count=1)
                assert n == 1, line
            out.append(line)
        assert hits >= 1, f"no step running {entry['command']!r} renders {rendered!r}"
        return "".join(out), old
    return _apply


@pytest.fixture
def recording_system():
    """A FakeSystem whose runner records every subprocess argv it is asked to run, then runs it
    on the fake as usual. Returns `(system, calls)`; `calls` is the list of argv lists in order.
    For the "this surface never shells out to X" invariants (the console GET surface, the
    updater trigger paths) — drive the seam, do not read the code."""
    from lhpc.core.probes.backends import FakeSystem
    sys_ = FakeSystem().system
    inner = sys_.runner
    calls: list[list[str]] = []

    class _Recording:
        def run(self, argv, timeout=None, *a, **k):
            calls.append(list(argv))
            return inner.run(argv, timeout, *a, **k)

    sys_.runner = _Recording()
    return sys_, calls


# --- console clients and binary receipts, shared by web/, host/ and install/ ---------------------
# One way to build a test client over a FakeSystem and one way to read a page's CSRF token:
#
#     def test_x(web, csrf):
#         client = web()                                  # FakeSystem, runtime root = tmp_path
#         token = csrf(client, "/stacks?open=daemon")     # the token the page rendered
#         client.post("/action", data={"_csrf": token, ...})
#
# `web(cmdlines=..., commands=..., manifest=..., paths=..., system=..., guard=..., service_factory=...)`
# covers every variant the former local copies had grown.

import re  # noqa: E402

from lhpc.adapters.web.app import create_app  # noqa: E402
from lhpc.core.paths import Paths  # noqa: E402
from lhpc.core.probes.backends import FakeSystem  # noqa: E402


@pytest.fixture
def web(tmp_path, monkeypatch):
    """A factory: `web()` → a Flask test client over `ControllerService(FakeSystem(...))` rooted
    at `tmp_path`. Keyword arguments: `cmdlines` (FakeSystem's `cmdlines_data`), `commands`
    (FakeSystem's exact-argv results), `manifest` (a manifest path), `paths` (a `Paths`),
    `system` (a ready System), `installed` (stack ids seeded installed, seams.seed_installed),
    `guard` (a callable wrapping the built service — e.g. a read-only
    guard that fails the test on a mutating call), `service_factory` (bring your own — the other
    arguments are then ignored). The app is reachable as `client.application` for the rare test
    that flips a Flask config flag. The one-click update's deferred marker write (`app._defer`)
    never runs here; a test that needs it replaces `_defer` itself."""
    from lhpc.adapters.web import app as _app_mod
    monkeypatch.setattr(_app_mod, "_defer", lambda delay, fn: None, raising=False)
    def _make(*, cmdlines=None, commands=None, manifest=None, paths=None, system=None,
              guard=None, service_factory=None, installed=()):
        if service_factory is None:
            from seams import seed_installed     # here, not at import: a source export copies this file alone
            p = paths or Paths(runtime_root=tmp_path)
            sys_ = system or FakeSystem(cmdlines_data=cmdlines or {}, commands=commands or {},
                                        paths=seed_installed(p.runtime_root, *installed)).system

            def service_factory():
                kw = {"system": sys_, "paths": p}
                if manifest is not None:
                    kw["manifest_path"] = manifest
                svc = ControllerService(**kw)
                return guard(svc) if guard is not None else svc
        return create_app(service_factory=service_factory).test_client()
    return _make


@pytest.fixture
def csrf():
    """`csrf(client, path="/stacks")` → the `_csrf` value the page at `path` rendered ("" when the
    page carries no form)."""
    def _read(client, path="/stacks"):
        m = re.search(r'name="_csrf" value="([^"]+)"', client.get(path).get_data(as_text=True))
        return m.group(1) if m else ""
    return _read


@pytest.fixture
def daemon_record(tmp_path):
    """`daemon_record(rid, band, paths=None)`: a verified launch record of daemon@<rid> on `band` (a live process lhpc
    owns, killed at teardown). Home lists a daemon under "Running on <rid>", with its row's RF-log line,
    only for such a record."""
    import subprocess
    import sys
    procs = []

    def _record(rid, band, paths=None):
        procs.append(subprocess.Popen([sys.executable, "-c", "import signal; signal.pause()"], start_new_session=True))
        svc = ControllerService(system=FakeSystem().system, paths=paths or Paths(runtime_root=tmp_path))
        stk = svc.stack("daemon")
        assert svc._lifecycle().record_launch(stk, stk.main_component, procs[-1].pid, band=band, extra={"rid": rid})
    yield _record
    for p in procs:
        p.kill()
        p.wait(timeout=5)


@pytest.fixture
def binary_receipt():
    """`binary_receipt(svc, stack="daemon", *, commits=None, extra_files=(), provenance=None,
    sha="ab"*32, probe="ok") -> BinaryReceipt`: a completed binary install of `stack` on `svc`'s
    box — the artifact's proof-path files (plus `extra_files`) laid down as `b"ELF"`, and a
    receipt written whose components are the manifest pins (or `commits`), published (U9 `is_newer`)
    before the stub entries' `published_at`. The snapshot is
    invalidated so the service sees it. Re-write a `dataclasses.replace`d copy for a variant."""
    import hashlib

    from lhpc.core import binary_receipt as brx

    def _lay_down(svc, stack="daemon", *, commits=None, extra_files=(), provenance=None,
                  sha="ab" * 32, probe="ok"):
        root = svc._paths.runtime_root
        spec = svc.binary_spec(stack)
        files = list(spec.proof_paths) + list(extra_files)
        for rel in files:
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_bytes(b"ELF")
        digest = hashlib.sha256(b"ELF").hexdigest()
        rec = brx.BinaryReceipt(
            stack=stack, artifact_sha256=sha, artifact_size=9,
            filename=f"{stack}-{sha}.tar.zst", url="https://example.invalid/a.tar.zst",
            components=dict(commits) if commits is not None else dict(svc._binary_pins(stack)),
            provenance=dict(provenance if provenance is not None else {"published_at": "2026-11-01T00:00:00Z"}),
            files=tuple(files),
            file_hashes={rel: digest for rel in files}, proof_paths=tuple(spec.proof_paths),
            registry_baseline={}, probe=probe)
        assert brx.write_receipt(svc._paths, rec)
        svc.invalidate_snapshot()
        return rec
    return _lay_down


class FakeClock:
    """A clock a test drives: `monotonic()` and `time()` move only by `advance(s)` or `sleep(s)`, which never
    blocks. Nothing is patched: hand `fake_clock.monotonic` to a seam (e.g. `progress.Watch(..., clock=...)`) or
    monkeypatch a module's clock name yourself."""

    def __init__(self):
        self.now = 1000.0
        self.epoch = 1_700_000_000.0

    def monotonic(self) -> float:
        return self.now

    def time(self) -> float:
        return self.epoch

    def advance(self, s: float) -> None:
        self.now += s
        self.epoch += s

    sleep = advance


@pytest.fixture
def fake_clock():
    return FakeClock()
