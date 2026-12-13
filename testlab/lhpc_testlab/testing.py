"""Test helpers for the lab, importable as `lhpc_testlab.testing` — no path hacks.

Builds a lab runtime root through the REAL `lhpc` executable, starts the REAL waitress server
on a free loopback port, and tears both down. Shared by the acceptance and browser lanes.
`make_lab_root` is the in-process equivalent for tests that need only a latched root."""
from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from lhpc.core import procident
from lhpc.core.paths import Paths

from . import reaper


def lab_bin() -> Path:
    exe = Path(sys.executable).parent / "lhpc-testlab"
    if not exe.exists():
        raise RuntimeError(f"no lhpc-testlab console script at {exe} — install the lab "
                           "(pip install -e ./testlab)")
    return exe


def lhpc_bin() -> Path:
    exe = Path(sys.executable).parent / "lhpc"
    if not exe.exists():
        raise RuntimeError(f"no installed lhpc console script at {exe} — the "
                           "acceptance lane needs an editable install "
                           "(pip install -e .[dev])")
    return exe


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def lab_env(root: Path) -> dict:
    env = dict(os.environ)
    env["LHPC_RUNTIME_ROOT"] = str(root)
    env["LHPC_TESTLAB"] = "1"
    env["LHPC_SYSTEM_PROVIDER"] = "lhpc_testlab.provider:build"
    env["LHPC_BOOT_ID_FILE"] = str(root / "state" / "testlab" / "host" / "boot_id")
    env["LHPC_FW_PATH_PREFIX"] = str(root / "state" / "testlab" / "host")
    env.pop("INVOCATION_ID", None)
    return env


def _text(data: bytes | None) -> str:
    return (data or b"").decode("utf-8", "replace")


def _read_back(f) -> bytes:
    """All `f` holds, read by position: a child the command left running shares its offset (and may write on)."""
    return os.pread(f.fileno(), os.fstat(f.fileno()).st_size, 0)


def _lab_at_timeout(keeper: int) -> str:
    """Where the lab command waits when its time runs out, one line from /proc: its State, its wait channel and its
    kernel stack (that one needs root; a file /proc does not give names its error). A lab hung after its Python code
    ended (in its exit) has no frame for the stack dump: this still names where it waits. The lab is the keeper's
    oldest descendant: all else below the keeper the lab started after its own start."""
    kids = reaper.descendants(keeper)
    if not kids:
        return "lab at the timeout: no lab process left under the keeper"
    pid = min(kids, key=lambda k: k[1])[0]

    def read(name: str) -> str:
        try:
            return Path(f"/proc/{pid}/{name}").read_text(errors="replace").strip()
        except OSError as exc:
            return f"unreadable ({type(exc).__name__})"

    status = read("status")
    state = next((ln.split(":", 1)[1].strip() for ln in status.splitlines() if ln.startswith("State:")), status)
    stack = " | ".join(read("stack").splitlines()) or "empty"
    return f"lab at the timeout: pid {pid} State: {state}; wchan: {read('wchan') or 'empty'}; stack: {stack}"


def lab_logs(env: dict, since: float, tails: int = 3) -> str:
    """The lab root's job logs (`<LHPC_RUNTIME_ROOT>/logs/*.log`) as a last-write timeline: one line per log, oldest
    write first, `<seconds after since, signed> s  <name>  <size> B` (a log last written before `since`, such as the
    `init` call's own, shows a negative offset), then the last 20 lines of the `tails` newest. A log's last write is
    not the end of its step: the timeline names the candidate slow jobs. It never raises (it runs while a timeout
    error is built): no lab root or no logs dir give "lab logs: none" (an empty logs dir gives the header line alone),
    a read that fails "lab logs: unreadable (...)"."""
    root = env.get("LHPC_RUNTIME_ROOT")
    try:
        logs_dir = Paths(runtime_root=Path(root)).under("logs") if root else None
        if logs_dir is None or not logs_dir.is_dir():
            return "lab logs: none"
        logs = sorted((p.stat().st_mtime, p.name, p) for p in logs_dir.glob("*.log"))
        lines = [f"lab logs ({logs_dir}), last-write timeline, seconds after the command start:"]
        lines += [f"  {mtime - since:+.0f} s  {name}  {p.stat().st_size} B" for mtime, name, p in logs]
        for _, name, p in logs[-tails:] if tails else ():
            tail = _text(p.read_bytes()).splitlines()[-20:]
            lines += [f"--- {name} (last {len(tail)} lines)", *(ln[:300] for ln in tail)]
    except (OSError, ValueError) as exc:            # ValueError: PathContainmentError (a symlinked logs dir)
        return f"lab logs: unreadable ({type(exc).__name__}: {exc})"
    return "\n".join(lines)


def run_lab(env: dict, *args: str, timeout: float = 300.0, check: bool = False):
    """Run `lhpc-testlab <args>`. A run past `timeout` is diagnosed, never only killed: the child
    runs with PYTHONFAULTHANDLER=1 and gets SIGABRT, and what it prints then (every thread's Python
    stack) is waited for up to 5 s and kept in the error with the rest of its output, after the line of
    `_lab_at_timeout` (where the lab waited in the kernel, read before the abort); then it and
    all it had started are killed (a child holding the output or not, one started with setsid, a
    grandchild whose parent has ended), and only after that the lab's job logs are read and end the
    error (`lab_logs`: their last-write timeline and the newest tails). The command runs under a keeper
    (`reaper`, a child subreaper)
    that keeps all of these its descendants while the command runs and kills them itself (after the
    abort: at the command's end, or on the SIGTERM sent 5 s after it), pass after pass until none is
    live, each pinned by a pidfd, so no recycled pid is signalled. The keeper stays in the caller's process group: an
    outer kill of that group (a lane's timeout, Ctrl-C) reaches it, and it kills all it keeps. That
    includes the lab daemons this command started: a timed-out command leaves none of them (the lab
    reset tolerates that: it signals a recorded pid only while it is still that daemon). A command
    that ends in time leaves what it started on purpose (a lab daemon) running; it ends when its
    keeper does (its output goes to files, so a child it left holding them holds up nothing; one that
    goes on writing grows them until the lab teardown ends it). The output has no size bound: it is
    read whole, into memory. It runs without core dumps (set by the keeper, single-threaded, before
    its exec of the command)."""
    argv = [sys.executable, "-I", "-S", str(Path(reaper.__file__)), str(lab_bin()), *args]
    # Files, not pipes: a pipe's EOF waits for every holder, a child the command left running included.
    start = time.time()                                 # the logs' timeline is on the files' clock (mtime)
    with tempfile.TemporaryFile() as out_f, tempfile.TemporaryFile() as err_f:
        proc = subprocess.Popen(argv, env={**env, "PYTHONFAULTHANDLER": "1"}, stdout=out_f, stderr=err_f)
        try:
            proc.wait(timeout=timeout)                      # the keeper's end is the command's end
        except subprocess.TimeoutExpired:
            at = _lab_at_timeout(proc.pid)                      # before the abort changes where the lab waits
            proc.send_signal(signal.SIGABRT)                    # the keeper passes it on to the lab: its stack dump
            try:
                proc.wait(timeout=5)                            # the lab's end: the keeper kills all it keeps, then ends
            except subprocess.TimeoutExpired:
                proc.terminate()                                # no end in 5 s: the keeper kills all it keeps, then ends
                try:
                    proc.wait(timeout=60)
                except subprocess.TimeoutExpired:
                    proc.kill()                                 # a keeper that does not end (its stderr names what lives)
                    proc.wait()
            out, err = _read_back(out_f), _read_back(err_f)
            raise RuntimeError(f"lhpc-testlab {' '.join(args)} timed out after {timeout:g} s\n{at}\n"
                               f"stdout: {_text(out)[-2000:]}\nstderr: {_text(err)[-6000:]}\n"
                               f"{lab_logs(env, start)}") from None
        out, err = _read_back(out_f), _read_back(err_f)
    r = subprocess.CompletedProcess(argv, proc.returncode, _text(out), _text(err))
    if check and r.returncode != 0:
        raise RuntimeError(f"lhpc-testlab {' '.join(args)} rc={r.returncode}\n"
                           f"stdout: {r.stdout[-2000:]}\nstderr: {r.stderr[-2000:]}")
    return r


def named(env: dict, target: str, band: str = "") -> str:
    """`<target>@<rid>` on the lab root's own hardware list (W323): every stack verb of a lane names its instance.
    lhpc's own suggestion (instances.named) when it has one candidate; with several, the lab picks the first (the
    band's first enabled radio, else the first running instance, else the first radio the stack can run on), a
    test's choice that lhpc itself never makes (G1-C60-RE)."""
    from lhpc.core import instances, radios
    from lhpc.core.paths import Paths
    from lhpc.core.services import ControllerService
    if "LHPC_RUNTIME_ROOT" not in env:                  # a unit lane's stubbed env: no lab root to read
        return f"{target}@<rid>"
    svc = ControllerService(paths=Paths(runtime_root=Path(env["LHPC_RUNTIME_ROOT"])))
    if not (name := instances.named(svc, target, band=band)).endswith("@<rid>"):
        return name
    sid = target if svc.stack(target) is not None else (svc.stack_of(target) or "")
    if not sid:
        return name
    rids = ([r.id for r in radios.load(svc.paths).radios if r.enabled and r.band == band] if band else
            [k.partition("@")[2] for k in instances.running_keys(svc, sid)] or instances.can_run_on(svc, svc.stack(sid)))
    return f"{target}@{rids[0]}" if rids else name


def running(env: dict, sid: str) -> list:
    """Every running instance of `sid` on the lab root (instances.running_keys), else its `named` one: a teardown
    stops each (a bare stop no longer stops every radio's daemon, W323)."""
    from lhpc.core import instances
    from lhpc.core.services import ControllerService
    if "LHPC_RUNTIME_ROOT" not in env:                  # a unit lane's stubbed env
        return [named(env, sid)]
    svc = ControllerService(paths=Paths(runtime_root=Path(env["LHPC_RUNTIME_ROOT"])))
    return instances.running_keys(svc, sid) or [named(env, sid)]


def port_of(env: dict, stack: str, base: int) -> int:
    """The TCP port `stack`'s `named` instance serves where the manifest says `base`: its endpoint as lhpc renders it
    for that instance (DEC-W348's per-radio ports), so a lane waits where the instance listens; `base` when no
    endpoint of the stack is on it, or for a unit lane's stubbed env."""
    from lhpc.core import instances
    from lhpc.core.services import ControllerService
    if "LHPC_RUNTIME_ROOT" not in env:
        return base
    svc = ControllerService(paths=Paths(runtime_root=Path(env["LHPC_RUNTIME_ROOT"])))
    _sid, inst, _band, _why = instances.resolve(svc, named(env, stack))
    for comp in (svc.stack(stack).components if inst is not None else ()):
        for tpl, ep in zip(comp.endpoints, instances.endpoints_for(comp.endpoints, inst), strict=True):
            if tpl.kind == "tcp" and tpl.address.endswith(f":{base}"):
                return int(ep.address.rsplit(":", 1)[1])
    return base


def run_lhpc(env: dict, *args: str, timeout: float = 300.0,
             check: bool = False) -> subprocess.CompletedProcess:
    """Run `lhpc <args>`. A run past `timeout` still raises subprocess.TimeoutExpired (callers catch it), with a
    note: what lhpc printed so far and the lab's job logs (`lab_logs`), read after lhpc was killed."""
    start = time.time()                                 # the logs' timeline is on the files' clock (mtime)
    try:
        r = subprocess.run([str(lhpc_bin()), *args], env=env, capture_output=True,
                           text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as exc:            # subprocess.run killed lhpc; its partial output is bytes
        exc.add_note(f"stdout: {_text(exc.stdout)[-2000:]}\nstderr: {_text(exc.stderr)[-2000:]}\n"
                     f"{lab_logs(env, start)}")
        raise
    if check and r.returncode != 0:
        raise RuntimeError(f"lhpc {' '.join(args)} rc={r.returncode}\n"
                           f"stdout: {r.stdout[-2000:]}\nstderr: {r.stderr[-2000:]}")
    return r


# W389: a loraham_daemon on this host is every lab root's daemon to the product (the radio sockets are the host's, and
# the run state matches the exec name host-wide), so ONE holder per host may run one: a LabServer from its init/reset or
# start until its stop, a test that resets a lab or runs a fake daemon (`lab_serial`, testlab/tests/conftest.py) for its
# own run. Holders of one process share the lock (the run-wide lab fixture, a case's own root); a holder of another
# process (another worker, another run) is waited for up to `wait_s`, then the lab refuses, naming it.
LAB_LOCK_PATH = os.environ.get("LHPC_TESTLAB_LOCK", "/tmp/lhpc-testlab-radio.lock")   # the env: a test's own lock
LAB_LOCK_WAIT_S = 120.0          # a LabServer rides out a test's short hold; another lab's lifetime it refuses
_LAB_LOCKS: dict = {}              # path -> [fd, holders] of this process (a test may point LAB_LOCK_PATH elsewhere)


def _hold_lab_lock(root, wait_s: float | None = None) -> str:
    """Hold the host's lab lock (LAB_LOCK_PATH as it is now) for `root`; returns that path, for _release_lab_lock."""
    import fcntl
    path = LAB_LOCK_PATH
    if path not in _LAB_LOCKS:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)    # never a planted symlink
        deadline = time.monotonic() + (LAB_LOCK_WAIT_S if wait_s is None else wait_s)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() < deadline:
                    time.sleep(0.2)
                    continue
                holder = os.read(fd, 512).decode("utf-8", "replace").strip()
                os.close(fd)
                raise RuntimeError(f"another lab holds this host's radio sockets ({holder or 'holder unknown'}, lock "
                                   f"{path}): one lab per host, stop it first") from None
        os.ftruncate(fd, 0)
        os.write(fd, f"pid {os.getpid()} root {root}\n".encode())
        _LAB_LOCKS[path] = [fd, 0]
    _LAB_LOCKS[path][1] += 1
    return path


def serial_held_by_ancestor() -> bool:
    """The lab_serial turn lock (testlab/tests/conftest.py) is held by an ancestor of this process: a pytest that the
    holding test runs itself. LHPC_LAB_SERIAL_HELD names the holder's pid; any other value is not honoured."""
    try:
        pid = int(os.environ.get("LHPC_LAB_SERIAL_HELD", ""))
    except ValueError:
        return False
    p = os.getppid()
    while p > 1:
        if p == pid:
            return True
        try:
            with open(f"/proc/{p}/stat") as fh:
                p = int(procident.stat_fields(fh.read())[1])
        except (OSError, IndexError, ValueError):
            return False
    return False


def _release_lab_lock(path: str) -> None:
    held = _LAB_LOCKS[path]
    held[1] -= 1
    if held[1] == 0:
        os.close(held[0])
        del _LAB_LOCKS[path]


class LabServer:
    """A real `lhpc web` process on a free loopback port over a lab root."""

    def __init__(self, root: Path):
        self.root = root
        self.env = lab_env(root)
        self.port = 0
        self.proc: subprocess.Popen | None = None
        self._locked = ""                              # the lock path this lab holds, "" when none

    def _lock(self) -> None:
        if not self._locked:
            self._locked = _hold_lab_lock(self.root)

    def _unlock(self) -> None:
        if self._locked:
            path, self._locked = self._locked, ""
            _release_lab_lock(path)

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def init_and_reset(self) -> None:
        self._lock()
        try:
            run_lab(self.env, "init", check=True)
            run_lab(self.env, "reset", check=True)
        except BaseException:
            self._unlock()                             # a lab that did not come up holds nothing
            raise

    def start(self, timeout: float = 30.0) -> None:
        self._lock()
        self.port = free_port()
        log = open(self.root / "weblog.txt", "ab")  # noqa: SIM115 (held by Popen)
        self.proc = subprocess.Popen(
            [str(lab_bin()), "web", "--port", str(self.port)],
            env=self.env, stdout=log, stderr=subprocess.STDOUT)
        log.close()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f"{self.base}/healthz", timeout=2) as r:
                    if r.status == 200:
                        return
            except OSError:
                pass
            if self.proc.poll() is not None:
                break
            time.sleep(0.2)
        raise RuntimeError("lhpc web did not come up: "
                           + (self.root / "weblog.txt").read_text()[-2000:])

    def stop(self, *, fakes: bool = True) -> None:
        """Stop `lhpc web` (when started) and the fakes the lab root's init/reset spawned (W389: they outlived it).
        fakes=False: a second console on a lab another server still runs leaves that lab's fakes up."""
        if self.proc is not None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
            self.proc = None
        if fakes:
            stop_lab_fakes(self.root)
        self._unlock()


def stop_lab_fakes(root) -> list:
    """The fakes of the lab root `root` stopped (ops.stop_fakes): for a lab brought up with `run_lab` alone."""
    from . import ops
    return ops.stop_fakes(Paths(runtime_root=Path(root)))


def make_lab_root(tmp_path, monkeypatch, *, overlay: bool = False) -> Paths:
    """A latched lab root: env key set, marker present, state skeleton created. overlay=True also renders the
    manifest overlay (fixed fake commits), as a passed reset leaves it: an active lab loads no manifest without it."""
    monkeypatch.setenv("LHPC_TESTLAB", "1")
    monkeypatch.setenv("LHPC_SYSTEM_PROVIDER", "lhpc_testlab.provider:build")
    paths = Paths(runtime_root=tmp_path)
    (tmp_path / "config" / "stacks").mkdir(parents=True, exist_ok=True)
    (tmp_path / "state" / "testlab").mkdir(parents=True, exist_ok=True)
    (tmp_path / "logs").mkdir(exist_ok=True)
    (tmp_path / "state" / "testlab" / "enabled").write_text("lab\n")
    if overlay:
        from .manifest_overlay import RETARGETS, generate
        generate(paths, dict.fromkeys(RETARGETS.values(), "0" * 40))
    return paths


def unexpected_console_errors(errors, allowed) -> list[str]:
    """The browser console errors `errors` (`(text, URL)` pairs) a test did not expect, as "text @ URL": an error is
    expected only when one `(text substring, URL path regex)` of `allowed` matches BOTH its text and its URL's path."""
    import re
    from urllib.parse import urlsplit
    return [f"{text} @ {url}" if url else text for text, url in errors
            if not any(want in text and url and re.fullmatch(path, urlsplit(url).path) for want, path in allowed)]
