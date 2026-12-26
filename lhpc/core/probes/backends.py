"""Injectable system-access backends.

Production code depends on the small `System` facade (a command runner, a /proc
reader, a filesystem checker and a Unix-socket client). The real implementation
talks to the OS read-only; the fake implementation is driven entirely by data so
tests need no hardware, no services and no subprocesses.

Design rules honoured here:
  * subprocesses run with `shell=False`, a fixed minimal environment and a hard
    timeout — never a shell string;
  * /proc traversal is isolated here, not mixed with rendering;
  * every failure is captured (timeout, missing binary, permission) and returned
    as data, never raised to callers.
"""

from __future__ import annotations

import contextlib
import os
import socket
import stat
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False
    not_found: bool = False     # the executable itself was not found
    # On a timeout OR a cooperative cancellation, the typed proctree.Termination outcome value
    # ("terminated" / "already-ceased" / "unverified" / "incomplete"); "" when neither happened.
    termination: str = ""
    # The controlled (redacting/cancellable) runner path only:
    cancelled: bool = False          # the run was stopped by should_cancel() (not a timeout)
    output_unverified: bool = False  # the output pipe could not be proven fully drained (a descendant
                                     #  may have escaped the session and kept it open) -> unsafe scope
    log_write_failed: bool = False   # the drain read the output but could NOT persist it to the log file;
                                     #  cessation/draining may be PROVEN (not unsafe), but the job must not
                                     #  report success — its detailed log is incomplete
    session_ident: dict | None = None  # the build's SessionToken fields (for a persisted unsafe marker)
    # Why a timed-out run was stopped: "stalled" (no activity for stall_s) or "budget" (the ceiling);
    # "" when it was not timed out. `timed_out` stays True for both.
    stop_reason: str = ""
    # The step's `progress.Watch.longest_quiet()` at its end (run_streaming only); None elsewhere.
    longest_quiet_s: float | None = None

    @property
    def may_still_be_running(self) -> bool:
        """True when the timed-out/cancelled run's ORIGINAL verified session could not be proven empty
        (`unverified`/`incomplete`) — a process may remain alive; surface it rather than assume
        it's gone. NOTE: even a `False` here (the session was emptied) does NOT certify that a
        descendant which escaped via `setsid()` died — that is outside the proven session and
        is not claimed either way."""
        return self.termination in ("unverified", "incomplete")


@dataclass(frozen=True)
class Listener:
    """A local TCP socket in the LISTEN state."""

    family: str                 # "ipv4" | "ipv6"
    ip: str
    port: int
    inode: int
    uid: int | None = None      # the user the socket belongs to; None: not read


# --- backend protocols ----------------------------------------------------


class CommandRunner(Protocol):
    def run(self, argv: list[str], timeout: float, cwd: str | None = None, env: dict | None = None,
            stdin_text: str | None = None) -> CommandResult: ...


class ProcFs(Protocol):
    def cmdlines(self) -> dict[int, list[str]]: ...
    def tcp_listeners(self) -> list[Listener]: ...
    def owner_pid(self, inode: int, budget_s: float) -> tuple[int | None, bool]: ...
    def socket_owners(self, budget_s: float) -> dict[int, set[int]]: ...
    def open_sockets(self, pid: int) -> set[int] | None: ...


class FileSystem(Protocol):
    def exists(self, path: str) -> bool: ...
    def is_socket(self, path: str) -> bool: ...
    def is_char_device(self, path: str) -> bool: ...
    def effective_groups(self) -> frozenset[str]: ...   # process's EFFECTIVE group names (start gate)
    def configured_groups(self) -> frozenset[str]: ...  # operator's CONFIGURED group names (hint)
    def group_exists(self, name: str) -> bool: ...      # the group is in the group database (start gate)
    def read_text(self, path: str, max_bytes: int) -> str: ...   # bounded; "" on any OSError
    def statvfs(self, path: str) -> dict | None: ...    # {"total_b","free_b","dev"}; None on OSError
    def listdir(self, path: str, max_entries: int) -> list[str]: ...  # bounded; [] on any OSError
    def mtime(self, path: str) -> float | None: ...     # epoch seconds; None on any OSError
    def readlink(self, path: str) -> str: ...           # link target, "" when not a symlink


class UnixClient(Protocol):
    def request(
        self, path: str, payload: bytes, timeout: float, max_bytes: int
    ) -> bytes: ...

    def send(self, path: str, payload: bytes, timeout: float) -> None: ...


# --- parsing helpers (pure; unit-tested directly) -------------------------

_TCP_LISTEN = "0A"  # st field value for LISTEN


def parse_proc_net_tcp(text: str, family: str) -> list[Listener]:
    """Parse a /proc/net/tcp or tcp6 table, returning LISTEN sockets only."""
    listeners: list[Listener] = []
    for line in text.splitlines()[1:]:  # skip header
        parts = line.split()
        if len(parts) < 10:
            continue
        local, st, uid, inode = parts[1], parts[3], parts[7], parts[9]
        if st != _TCP_LISTEN:
            continue
        ip_hex, _, port_hex = local.partition(":")
        try:
            port = int(port_hex, 16)
            inode_i, uid_i = int(inode), int(uid)
        except ValueError:
            continue
        listeners.append(
            Listener(family=family, ip=_decode_hex_ip(ip_hex), port=port, inode=inode_i, uid=uid_i)
        )
    return listeners


def _decode_hex_ip(ip_hex: str) -> str:
    """Best-effort decode of the kernel's little-endian hex IP (display only)."""
    try:
        if len(ip_hex) == 8:  # IPv4
            b = bytes.fromhex(ip_hex)
            return ".".join(str(x) for x in reversed(b))
        if len(ip_hex) == 32:  # IPv6
            # The ALL-ZERO address is the wildcard `::`, and it must reach the coverage layer
            # LOOKING like one: `listener_scopes()` recognises only "::"/"0.0.0.0"/"" as a
            # wildcard, so 32 raw zeroes read as a concrete address and an ipv6-only firewall
            # rule would "cover" a socket that still accepts IPv4 (bindv6only=0). Narrow on
            # purpose — every OTHER IPv6 form stays the raw hex, i.e. conservative/unreadable.
            if set(ip_hex) == {"0"}:
                return "::"
            return ip_hex.lower()
    except ValueError:
        pass
    return ip_hex


# --- real implementation --------------------------------------------------

# A bounded, stable environment for subprocesses. HOME and the XDG vars are passed through so
# git honours the user's config + global gitignore (otherwise a globally-ignored tool directory
# shows as untracked -> false "dirty") and so `systemctl --user` can find its bus. The
# tool-cache vars (PLATFORMIO_CORE_DIR / IDF_TOOLS_PATH / XDG_CACHE_HOME / PIP_CACHE_DIR) are
# forwarded so that, under the hardened web-service sandbox (ProtectHome=read-only), build/test
# tools write their caches into the runtime-owned location the unit points them at — never into
# ~/.platformio, ~/.espressif or ~/.cache. See deploy/lhpc-web.service.
def _runner_path() -> str:
    """PATH for every runner subprocess: lhpc's own PATH plus ~/.local/bin (appended, so system tools still win).
    The systemd --user web service's PATH omits ~/.local/bin, where pipx-installed CLIs live (e.g. PlatformIO's
    `pio` for the meshcom firmware build); the detached build launcher inherits this env too, whether or not the
    unit sets PATH. ProtectHome=read-only still permits execute from ~/.local/bin."""
    base = os.environ.get("PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin")
    home = os.environ.get("HOME") or os.path.expanduser("~")
    local_bin = os.path.join(home, ".local", "bin") if home and home != "~" else ""
    parts = base.split(os.pathsep)
    # Guarantee the standard system dirs are present. A non-login ssh env, or a systemd unit without an
    # explicit PATH, can omit /usr/sbin — where ldconfig/iw and friends live — which then breaks a
    # stack's run/build script that calls one of them (meshcom's run.sh probes
    # `ldconfig -p` for libslirp).
    # Appended (not prepended), so an inherited tool still wins by order.
    for d in ("/usr/local/sbin", "/usr/local/bin", "/usr/sbin", "/usr/bin", "/sbin", "/bin"):
        if d not in parts:
            parts.append(d)
    if local_bin and local_bin not in parts:
        parts.append(local_bin)
    return os.pathsep.join(parts)


_FIXED_ENV = {
    "PATH": _runner_path(),
    "LANG": "C",
    "LC_ALL": "C",
}
# Forward ONLY vars a managed build step actually reads, never a wildcard LHPC_*: build-qemu.sh does not read
# LHPC_QEMU_TARBALL (fetch-qemu.sh's own input), so forwarding it would imply `lhpc build meshcom` honours it.
# LHPC_QEMU_MIN_FREE_INODES is build-qemu.sh's inode-preflight knob: btrfs/xfs/overlay can report `df -i` favail as 0,
# where the default 200000 check aborts; unset (a real Pi), the guard is unchanged. LHPC_MESHTASTIC_WEB_TARBALL is
# meshtastic-web-assets.sh's offline input (a local copy of the archive, verified against the same sha256 pin; the test lab
# sets it). GRAYWOLF_BASE_URL is graywolf-fetch.sh's download base, for a local copy of a pinned release (its
# recorded sha256 is checked all the same; the test lab sets it). An update to a newer upstream release clears it.
# PLATFORMIO_BUILD_CACHE_DIR is PlatformIO's build cache: set, every PlatformIO build shares it; unset, no cache. The
# test lab keys one by the develop sha.
for _k in ("HOME", "XDG_RUNTIME_DIR", "XDG_CONFIG_HOME", "DBUS_SESSION_BUS_ADDRESS",
           "PLATFORMIO_CORE_DIR", "IDF_TOOLS_PATH", "XDG_CACHE_HOME", "PIP_CACHE_DIR", "TMPDIR",
           "LHPC_QEMU_MIN_FREE_INODES", "LHPC_MESHTASTIC_WEB_TARBALL", "GRAYWOLF_BASE_URL",
           "PLATFORMIO_BUILD_CACHE_DIR"):
    if os.environ.get(_k):
        _FIXED_ENV[_k] = os.environ[_k]

# Per-stream in-memory capture cap: keep only the last N bytes (the useful TAIL) of a
# command's stdout/stderr, so a runaway build/test can never exhaust controller memory.
#
# It must also be big enough for a command whose output is DATA, not a log: keeping the tail
# silently beheads such output. 1 MiB is still a hard bound.
_MAX_CAPTURE_BYTES = 1024 * 1024


_DRAIN_POLL_MS = 100


def _drain_fd(stream, emit, stop) -> bool:
    """Read a subprocess pipe to EOF on its raw fd, handing each chunk to `emit`. Polled, so the
    `stop` event ends it within _DRAIN_POLL_MS: an escaped descendant holding the write end open
    can never wedge the caller. The fd is read with `os.read`, never through the BufferedReader —
    closing that from another thread waits on its lock while a reader blocks inside it. Returns
    True at EOF, False when stopped or on a torn pipe."""
    import select
    try:
        fd = stream.fileno()
        poller = select.poll()
        poller.register(fd, select.POLLIN | select.POLLHUP | select.POLLERR)
        while not stop.is_set():
            if not poller.poll(_DRAIN_POLL_MS):
                continue
            chunk = os.read(fd, 8192)
            if not chunk:
                return True
            emit(chunk)
    except (OSError, ValueError):
        pass
    return False


def _wait_exit(proc, timeout: float) -> None:
    """`proc.wait(timeout=timeout)` without its sleep loop: CPython polls a timed wait in sleeps of
    1 to 50 ms, so a short probe would be noticed late. Block on a pidfd until the child exits or the
    timeout passes (TimeoutExpired, as proc.wait), then reap. An interrupted poll is resumed by Python
    with the time left (PEP 475); without pidfd, or when the poll itself fails, the timed wait runs
    for what is left of the same deadline."""
    import select
    import time
    deadline = time.monotonic() + timeout
    try:
        fd = os.pidfd_open(proc.pid)
    except (AttributeError, OSError):
        proc.wait(timeout=timeout)
        return
    try:
        poller = select.poll()
        poller.register(fd, select.POLLIN)
        ready = poller.poll(max(deadline - time.monotonic(), 0) * 1000)
    except OSError:
        ready = None
    finally:
        os.close(fd)
    if ready is None:
        proc.wait(timeout=max(deadline - time.monotonic(), 0))
    elif not ready:
        raise subprocess.TimeoutExpired(proc.args, timeout)
    else:
        proc.wait()


def _bounded_drain(stream, sink: bytearray, stop) -> None:
    """Read a subprocess pipe to EOF (or until `stop`), retaining only the last
    _MAX_CAPTURE_BYTES in `sink`."""
    def keep(chunk: bytes) -> None:
        sink.extend(chunk)
        if len(sink) > _MAX_CAPTURE_BYTES:
            del sink[:len(sink) - _MAX_CAPTURE_BYTES]
    _drain_fd(stream, keep, stop)


@contextlib.contextmanager
def _ends_with_the_wait(pid):
    """A streamed step runs in its own session, which the terminal's Ctrl-C does not reach: an exception that
    breaks off the set-up after its start, or the wait for it, ends that session too, before LHPC's locks on its
    folder go. Yields the step's session token."""
    from .. import proctree
    token = None
    try:
        token = proctree.capture_session_token(pid)
        yield token
    except BaseException:
        proctree.terminate_session(token or proctree.capture_session_token(pid), os.getpid())
        raise


@contextlib.contextmanager
def _ends_its_drain(proc, dt, stop):
    """Reaps the child and ends its drain thread `dt`, within seconds and after an exception too: the log is the
    caller's again then."""
    try:
        yield
    finally:
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=2)
        if dt.ident is not None:                                 # an exception may come before its start
            # Normal exit closes the child's write end -> the drain reads EOF, flushes the redactor carry, and
            # returns. Join FIRST (do NOT close the pipe under it — that would abort the drain mid-flush).
            dt.join(timeout=3)
            if dt.is_alive():
                # An escaped descendant still holds the write end open (no EOF): stop the drain (it returns
                # within one poll) so it can't wedge us. The redactor carry is deliberately NOT flushed (it
                # may hold an unmasked partial) — this is the `output_unverified` case, surfaced as an
                # unsafe scope; never a raw leak.
                stop.set()
                dt.join(timeout=2)
                if not dt.is_alive():
                    with contextlib.suppress(OSError):
                        proc.stdout.close()


class RealCommandRunner:
    def run(self, argv: list[str], timeout: float, cwd: str | None = None, env: dict | None = None,
            stdin_text: str | None = None) -> CommandResult:
        """`stdin_text`: a few lines the command reads, a secret among them; it is in no result and no message."""
        import os
        import threading
        try:
            proc = subprocess.Popen(
                argv,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                stdin=subprocess.DEVNULL if stdin_text is None else subprocess.PIPE,
                cwd=cwd, env={**_FIXED_ENV, **(env or {})}, shell=False,
                # Own session/group so a timeout can terminate the whole child TREE, not
                # just the direct child (which would orphan a build's sub-processes).
                start_new_session=True,
            )
        except FileNotFoundError:
            return CommandResult(returncode=127, stdout="", stderr="", not_found=True)
        except OSError as exc:  # permission, etc.
            return CommandResult(returncode=126, stdout="", stderr=str(exc))
        from .. import proctree
        # Capture the FULL session-ownership token IMMEDIATELY after spawn (before the pid can
        # be reused), so a later timeout only signals a session we can still prove is ours.
        _leader_token = proctree.capture_session_token(proc.pid)
        # BOUNDED capture: two drain threads keep only the last _MAX_CAPTURE_BYTES per stream
        # (the useful TAIL), so a runaway build/test can never exhaust memory. Draining
        # continuously also prevents a full-pipe write deadlock.
        out, err = bytearray(), bytearray()
        stop = threading.Event()
        threads = [threading.Thread(target=_bounded_drain, args=(s, buf, stop), daemon=True)
                   for s, buf in ((proc.stdout, out), (proc.stderr, err))]
        for t in threads:
            t.start()
        if proc.stdin is not None:
            try:
                with proc.stdin as sink:        # fits a pipe, so a command that never reads does not block it
                    sink.write((stdin_text or "").encode())
            except OSError:                     # it ended without reading
                pass
        timed_out = False
        termination = ""
        try:
            _wait_exit(proc, timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            # Terminate the WHOLE owned session (a TERM-ignoring child can outlive its
            # parent) via the ONE shared process-tree helper — drain threads keep running.
            # The typed outcome is surfaced on the result so a caller can see that a process
            # may still be alive (UNVERIFIED/INCOMPLETE) rather than assume it was killed.
            termination = proctree.terminate_session(_leader_token, os.getpid()).value
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
        for t in threads:
            t.join(timeout=2)
        # An escaped descendant may still hold a pipe open (no EOF): stop the drains, which return
        # within one poll, so closing below never waits on it.
        stop.set()
        for t in threads:
            t.join(timeout=1)
        for stream in (proc.stdout, proc.stderr):
            try:
                stream.close()
            except OSError:
                pass
        rc = 124 if timed_out else (proc.returncode if proc.returncode is not None else -1)
        return CommandResult(returncode=rc, stdout=out.decode("utf-8", "replace"),
                             stderr=err.decode("utf-8", "replace"), timed_out=timed_out,
                             termination=termination)

    @staticmethod
    def _nice_build_child() -> None:
        """preexec (runs IN the child, pre-exec): CPU-deprioritize heavy build/host-test children —
        `run_streaming` is exactly that path (detached build steps use their own launcher). Sustained
        full-tilt compiles can kill a Pi Zero 2W's brcmfmac Wi-Fi; nice 10 is free when the box is
        otherwise idle. Generic `run()` (git/systemd/probes/service starts) is deliberately NOT
        niced, and run/start/post-start services never pass through here. Never blocks the exec."""
        try:
            os.nice(10)
        except OSError:
            pass

    @staticmethod
    def _ionice_idle(pid: int) -> None:
        """Best-effort I/O deprioritization AFTER spawn — never as a command prefix, so a missing or
        unsupported ionice can never prevent the real command from running."""
        try:
            subprocess.run(["ionice", "-c", "3", "-p", str(pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
                           check=False)
        except Exception:
            pass

    def run_streaming(self, argv: list[str], timeout: float, log_fh,
                      cwd: str | None = None, env: dict | None = None,
                      redactor=None, should_cancel=None,
                      low_priority: bool = False, stall_s: float | None = None,
                      sample_s: float | None = None) -> CommandResult:
        """Like run(), but the child's output streams LIVE into `log_fh`. Two paths:

        * FAST (default, `redactor` and `should_cancel` both None): kernel-level fd redirect
          (stdout+stderr straight into `log_fh`, no in-process copy).

        `low_priority=True` CPU/IO-deprioritizes the child (nice + best-effort ionice idle) —
        for BUILD and HOST-TEST work only, so a long compile can't starve the box (or its
        Wi-Fi firmware). Service starts, post-start launchers and streamed clones run at
        normal priority: they are the operator-facing latency path.
        * CONTROLLED (a `redactor` and/or `should_cancel` given): a PIPE + one drain thread that
          continuously reads bounded chunks, passes them through the STATEFUL cross-chunk `redactor`
          (a duck-typed object with `.feed(bytes)->bytes` and `.flush()->bytes`; None = passthrough)
          BEFORE writing to `log_fh`, so a secret NEVER reaches the log. The main loop polls
          `should_cancel()` and the overall timeout; on either it terminates the OWNED session first,
          closes the read end, and BOUND-joins the drain so an escaped descendant holding stdout can
          never wedge us. The typed result distinguishes normal-failure / timeout / cancellation and
          whether the session/pipe were PROVEN clean (see CommandResult).

        `timeout` is the ceiling. `stall_s` (builds only; None = no stall rule, as for host tests)
        also ends the run once its session shows no activity for that long (`progress.Watch`,
        sampled every `sample_s`); `stop_reason` says which limit fired."""
        import os

        from .. import proctree, progress
        sample_s = progress.SAMPLE_S if sample_s is None else sample_s
        if redactor is None and should_cancel is None:
            try:
                proc = subprocess.Popen(
                    argv,
                    stdout=log_fh, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                    cwd=cwd, env={**_FIXED_ENV, **(env or {})}, shell=False,
                    start_new_session=True,
                    preexec_fn=self._nice_build_child if low_priority else None,
                )
            except FileNotFoundError:
                return CommandResult(returncode=127, stdout="", stderr="", not_found=True)
            except OSError as exc:
                return CommandResult(returncode=126, stdout="", stderr=str(exc))
            reason = termination = ""
            with _ends_with_the_wait(proc.pid) as _leader_token:
                if low_priority:
                    self._ionice_idle(proc.pid)
                watch = self._watch(progress, stall_s, timeout, sample_s, _leader_token,
                                    lambda: os.fstat(log_fh.fileno()).st_size)
                while True:
                    try:
                        proc.wait(timeout=min(1.0, sample_s, watch.remaining()))   # never past the ceiling
                        break
                    except subprocess.TimeoutExpired:
                        reason = watch.check() or ""
                        if reason:
                            termination = proctree.terminate_session(_leader_token, os.getpid()).value
                            try:
                                proc.wait(timeout=2)
                            except subprocess.TimeoutExpired:
                                pass
                            break
            timed_out = bool(reason)
            rc = 124 if timed_out else (proc.returncode if proc.returncode is not None else -1)
            return CommandResult(returncode=rc, stdout="", stderr="", timed_out=timed_out,
                                 termination=termination, stop_reason=reason,
                                 longest_quiet_s=watch.longest_quiet())
        return self._run_controlled(argv, timeout, log_fh, cwd, env, redactor, should_cancel,
                                    low_priority, stall_s, sample_s)

    @staticmethod
    def _watch(progress, stall_s, timeout, sample_s, token, out_size):
        """The step's limits: the ceiling always; the stall rule only with `stall_s` and a captured
        session token (without one the session cannot be sampled — the ceiling still applies)."""
        sampler = (progress.SessionSampler(token.sid, os.getpid(), out_size)
                   if stall_s is not None and token is not None else None)
        return progress.Watch(stall_s, timeout, sample_s, sampler=sampler)

    def _run_controlled(self, argv, timeout, log_fh, cwd, env, redactor, should_cancel,
                        low_priority: bool = False, stall_s: float | None = None,
                        sample_s: float | None = None) -> CommandResult:
        import os
        import threading

        from .. import proctree, progress
        sample_s = progress.SAMPLE_S if sample_s is None else sample_s
        try:
            proc = subprocess.Popen(
                argv,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                cwd=cwd, env={**_FIXED_ENV, **(env or {})}, shell=False,
                start_new_session=True,
                preexec_fn=self._nice_build_child if low_priority else None,
            )
        except FileNotFoundError:
            return CommandResult(returncode=127, stdout="", stderr="", not_found=True)
        except OSError as exc:
            return CommandResult(returncode=126, stdout="", stderr=str(exc))
        drained = threading.Event()             # set only once the pipe reached EOF
        stop = threading.Event()
        # The log handle is TEXT-mode in production (`runtime_fs.open_log_truncate`), but the redactor
        # yields BYTES — write to the underlying binary buffer (a binary handle, as in tests, has no
        # `.buffer` and is used directly). Keeping it byte-oriented means redaction happens pre-decode.
        sink = getattr(log_fh, "buffer", log_fh)
        write_failed = [False]
        drained_bytes = [0]                              # raw bytes read from the child: the stall rule's "output"

        def _emit(data: bytes) -> None:
            # Best-effort persistence: a write error (e.g. disk full) must NOT crash the thread or stop the
            # DRAIN — we keep reading the pipe to EOF so the child can never block on a full pipe (deadlock).
            if not data or write_failed[0]:
                return
            try:
                sink.write(data)
                sink.flush()
            except Exception:
                write_failed[0] = True

        def _drain():
            def _chunk(c):
                drained_bytes[0] += len(c)
                _emit(redactor.feed(c) if redactor is not None else c)
            if _drain_fd(proc.stdout, _chunk, stop):
                if redactor is not None:
                    _emit(redactor.flush())
                drained.set()

        dt = threading.Thread(target=_drain, daemon=True)
        timed_out = cancelled = False
        termination = reason = ""
        with _ends_its_drain(proc, dt, stop), _ends_with_the_wait(proc.pid) as token:
            if low_priority:
                self._ionice_idle(proc.pid)
            dt.start()
            watch = self._watch(progress, stall_s, timeout, sample_s, token, lambda: drained_bytes[0])
            while True:
                try:
                    proc.wait(timeout=min(0.1, watch.remaining()))
                    break                                     # exited on its own
                except subprocess.TimeoutExpired:
                    if should_cancel is not None and should_cancel():
                        cancelled = True
                        termination = proctree.terminate_session(token, os.getpid()).value
                        break
                    reason = watch.check() or ""
                    if reason:
                        timed_out = True
                        termination = proctree.terminate_session(token, os.getpid()).value
                        break
        output_unverified = dt.is_alive() or not drained.is_set()
        rc = (124 if timed_out else
              (proc.returncode if proc.returncode is not None else -1))
        ident = ({"pid": token.pid, "starttime": token.starttime, "sid": token.sid,
                  "pgid": token.pgid} if token is not None else None)
        return CommandResult(returncode=rc, stdout="", stderr="", timed_out=timed_out,
                             cancelled=cancelled, termination=termination,
                             output_unverified=output_unverified, session_ident=ident,
                             log_write_failed=write_failed[0], stop_reason=reason,
                             longest_quiet_s=watch.longest_quiet())


class RealProcFs:
    def cmdlines(self) -> dict[int, list[str]]:
        result: dict[int, list[str]] = {}
        try:
            entries = os.listdir("/proc")
        except OSError:
            return result
        for entry in entries:
            if not entry.isdigit():
                continue
            pid = int(entry)
            try:
                with open(f"/proc/{pid}/cmdline", "rb") as fh:
                    raw = fh.read(64 * 1024)   # bounded: symmetry with capped drains
            except OSError:
                continue
            if not raw:
                continue
            argv = [a for a in raw.split(b"\x00") if a]
            result[pid] = [a.decode("utf-8", "replace") for a in argv]
        return result

    def tcp_listeners(self) -> list[Listener]:
        """The listening TCP sockets of both tables. [] means not read: half a list would show the other half's
        listeners as absent. Only a missing IPv6 table is normal, IPv6 is off then."""
        out: list[Listener] = []
        for path, fam in (("/proc/net/tcp", "ipv4"), ("/proc/net/tcp6", "ipv6")):
            try:
                with open(path, encoding="ascii", errors="replace") as fh:
                    out.extend(parse_proc_net_tcp(fh.read(), fam))
            except OSError as exc:
                if fam == "ipv6" and isinstance(exc, FileNotFoundError):
                    continue
                return []
        return out

    def owner_pid(self, inode: int, budget_s: float) -> tuple[int | None, bool]:
        """Resolve the PID owning a socket inode, within a strict time budget.

        Returns (pid_or_None, incomplete). `incomplete` is True if the budget was
        exhausted before a definitive answer — callers must not treat that as
        "no owner".
        """
        try:
            return next((pid for ino, pid in _open_sockets(budget_s) if ino == inode), None), False
        except OSError:
            return None, True

    def socket_owners(self, budget_s: float) -> dict[int, set[int]]:
        """{socket inode: the PIDs that have it open}, from one walk; a process of another user is not in it. Empty
        when the walk did not end within the budget: part of an answer could miss a socket's second process."""
        owners: dict[int, set[int]] = {}
        try:
            for inode, pid in _open_sockets(budget_s):
                owners.setdefault(inode, set()).add(pid)
        except OSError:
            return {}
        return owners

    def open_sockets(self, pid: int) -> set[int] | None:
        """The inodes of the sockets that process `pid` has open. None: not read. The console's unit lists the files of a
        process outside it but may not read what they are: its sandbox is a user namespace of its own."""
        out: set[int] = set()
        try:
            for fd in os.listdir(f"/proc/{pid}/fd"):
                try:
                    target = os.readlink(f"/proc/{pid}/fd/{fd}")
                except FileNotFoundError:
                    continue                            # closed since the list was read
                if target.startswith("socket:["):
                    out.add(int(target[8:-1]))
        except OSError:
            return None
        return out


def _open_sockets(budget_s: float):
    """(inode, pid) of each socket a readable process has open. TimeoutError (an OSError) past the budget."""
    deadline = time.monotonic() + budget_s

    def check_time():
        if time.monotonic() > deadline:
            raise TimeoutError("the walk of /proc took too long")
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        check_time()
        fd_dir = f"/proc/{entry}/fd"
        try:
            fds = os.listdir(fd_dir)
        except OSError:
            continue
        for fd in fds:
            check_time()
            try:
                target = os.readlink(f"{fd_dir}/{fd}")
            except OSError:
                continue
            if target.startswith("socket:["):
                yield int(target[8:-1]), int(entry)


def _read_text_or_empty(path: str) -> str:
    """Best-effort read of a small text file; "" on any OSError (never raises)."""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return ""


def _parse_id_map(text: str) -> list[tuple[int, int, int]]:
    """Parse a `/proc/<pid>/{uid,gid}_map` into `(inside, outside, count)` rows. Each valid line has
    three integer columns; skip malformed / impossible ranges (negative starts or count <= 0)."""
    rows: list[tuple[int, int, int]] = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) != 3:
            continue
        try:
            inside, outside, count = (int(parts[0]), int(parts[1]), int(parts[2]))
        except ValueError:
            continue
        if inside < 0 or outside < 0 or count <= 0:
            continue
        rows.append((inside, outside, count))
    return rows


def _is_full_identity_map(rows: list[tuple[int, int, int]]) -> bool:
    """The single unrestricted identity map (the init namespace / no restriction)."""
    return rows == [(0, 0, 4294967295)]


def _identity_mapped(idv: int, rows: list[tuple[int, int, int]]) -> bool:
    """True when `idv` maps to itself within some row (inside==outside and inside <= idv < inside+count)."""
    return any(inside == outside and inside <= idv < inside + count
               for inside, outside, count in rows)


class RealFileSystem:
    def exists(self, path: str) -> bool:
        return os.path.exists(path)

    def read_text(self, path: str, max_bytes: int) -> str:
        """Bounded, fail-soft file read (procfs/sysfs values). The bound is a BYTE bound: read
        binary then decode with replacement — a character bound would diverge on multibyte data."""
        try:
            with open(path, "rb") as fh:
                return fh.read(max_bytes).decode("utf-8", errors="replace")
        except OSError:
            return ""

    def mtime(self, path: str) -> float | None:
        """Modification time in epoch seconds, or None. Fail-soft like the other readers: a
        missing file is a normal answer ("no such artifact"), never an error to the caller."""
        try:
            return os.stat(path).st_mtime
        except OSError:
            return None

    def readlink(self, path: str) -> str:
        """The symlink target, or "" when the path is not a symlink / unreadable. Used to name
        the timezone from `/etc/localtime` without parsing binary tzdata."""
        try:
            return os.readlink(path)
        except OSError:
            return ""

    def statvfs(self, path: str) -> dict | None:
        """{"total_b","free_b","free_inodes","total_inodes","dev"} or None. free_b is the
        UNPRIVILEGED-available space (f_bavail × f_frsize); free_inodes/total_inodes are f_favail /
        f_files (total_inodes 0 = a dynamic-inode filesystem); dev identifies the filesystem so
        callers can drop duplicates."""
        try:
            sv = os.statvfs(path)
            return {"total_b": sv.f_blocks * sv.f_frsize,
                    "free_b": sv.f_bavail * sv.f_frsize,
                    "free_inodes": sv.f_favail,
                    "total_inodes": sv.f_files,
                    "dev": os.stat(path).st_dev}
        except OSError:
            return None

    def listdir(self, path: str, max_entries: int) -> list[str]:
        """GENUINELY bounded, fail-soft directory listing: lazy scandir stops AT the cap —
        os.listdir would read the whole directory before any slice. The first `max_entries`
        entries (directory order) are then sorted for determinism."""
        out: list[str] = []
        try:
            with os.scandir(path) as it:
                for entry in it:
                    out.append(entry.name)
                    if len(out) >= max_entries:
                        break
        except OSError:
            return []
        return sorted(out)

    def is_socket(self, path: str) -> bool:
        try:
            return stat.S_ISSOCK(os.stat(path).st_mode)
        except OSError:
            return False

    def is_char_device(self, path: str) -> bool:
        try:
            return stat.S_ISCHR(os.stat(path).st_mode)
        except OSError:
            return False

    @staticmethod
    def _names_for_gids(gids) -> frozenset[str]:
        import grp
        names = set()
        for gid in gids:
            try:
                names.add(grp.getgrgid(gid).gr_name)
            except (KeyError, OSError):
                pass
        return frozenset(names)

    def _groups_view_squashed(self) -> bool:
        """True ONLY for the systemd unprivileged `--user` sandbox pattern that squashes supplementary
        groups to the overflow gid, making `os.getgroups()` non-authoritative. A hardened `--user`
        service is wrapped in a user namespace whose gid_map maps only the primary gid and whose
        setgroups is `deny`, so every supplementary group appears as the overflow `nogroup` gid — even
        though the process's real (init-ns) kgids are retained and STILL grant group-owned device
        access. Recognised by the conjunction: setgroups=deny AND the overflow gid present in
        os.getgroups() AND that overflow gid genuinely UNmapped AND a restricted/non-full gid/uid map in
        which THIS process's primary uid+gid are identity-mapped (so `configured_groups()` still refers
        to the correct account). On any uncertainty return False (keep the os.getgroups() result).

        `setgroups=deny` alone is necessary but NOT sufficient (it only disables setgroups(2) and is
        inherited by child user namespaces), hence the full conjunction."""
        try:
            if _read_text_or_empty("/proc/self/setgroups").strip() != "deny":
                return False
            groups = list(os.getgroups())
            overflow = int(_read_text_or_empty("/proc/sys/kernel/overflowgid").strip() or "65534")
            if overflow not in groups:                        # allow-mapped groups → trust getgroups
                return False
            gid_map = _parse_id_map(_read_text_or_empty("/proc/self/gid_map"))
            uid_map = _parse_id_map(_read_text_or_empty("/proc/self/uid_map"))
            return (bool(gid_map) and bool(uid_map)
                    and not _is_full_identity_map(gid_map)    # a restricted / non-full map …
                    and not _identity_mapped(overflow, gid_map)   # … where overflow is genuinely UNmapped …
                    and _identity_mapped(os.getgid(), gid_map)    # … with our primary IDs identity-mapped
                    and _identity_mapped(os.getuid(), uid_map))   # (else configured_groups → wrong account)
        except (OSError, TypeError, ValueError):
            return False

    def effective_groups(self) -> frozenset[str]:
        """Unix-group NAMES the current PROCESS is EFFECTIVELY in — `os.getgroups()` plus the primary
        gid, i.e. exactly what a child process spawned NOW would inherit and use to open group-owned
        devices (/dev/spidev*). This is the START-GATE basis: it answers 'can the child we are about to
        spawn actually get in?'. A group granted via `usermod -aG` AFTER this process started is NOT
        here until the process/session restarts (under systemd lingering it stays stale until reboot),
        so gating on it fails closed — start stays blocked rather than spawning a child that then dies
        with a raw permission error. Read-only, no subprocess (safe on GET).

        CAVEAT — user namespace: a hardened systemd `--user` service (our web console) runs in a user
        namespace that squashes supplementary groups to the overflow `nogroup` gid, so `os.getgroups()`
        would falsely report spi/gpio absent even though the child CAN still open the device (the kernel
        checks the retained init-ns kgids). When that exact squash is detected (`_groups_view_squashed`)
        we return the namespace-independent `configured_groups()` — the real membership, which matches
        those retained kgids — instead of the squashed getgroups() view."""
        if self._groups_view_squashed():
            return self.configured_groups()
        return self._names_for_gids(set(os.getgroups()) | {os.getgid()})

    def configured_groups(self) -> frozenset[str]:
        """Unix-group NAMES the invoking OPERATOR is CONFIGURED into — from the group database
        (`os.getgrouplist`: /etc/group memberships + the primary group), i.e. exactly what
        `usermod -aG` grants and what `id -nG` shows. This is the HINT basis: it answers 'has the grant
        been made?' even when the running process has not yet picked it up (see effective_groups) — used
        to tell a genuine 'not granted' apart from a 'granted, restart pending'. Read-only, no subprocess
        (safe on GET)."""
        import pwd
        try:
            gids = os.getgrouplist(pwd.getpwuid(os.getuid()).pw_name, os.getgid())
        except (KeyError, OSError):
            gids = list(set(os.getgroups()) | {os.getgid()})   # fallback if the passwd entry is absent
        return self._names_for_gids(gids)

    def group_exists(self, name: str) -> bool:
        """The group is in the group database. A PC has no spi/gpio groups, and a group the system does not
        have is no start requirement; an unreadable database counts as present (fail-closed)."""
        import grp
        try:
            grp.getgrnam(name)
        except KeyError:
            return False
        except OSError:
            return True
        return True


# The lines a LoRaHAM daemon pushes to every CONF client on its own (its docs/conf-protocol.md,
# "Unsolicited broadcasts"; RADIO= from daemon 1.6.0). No reply starts with one of them.
_DAEMON_BROADCASTS = (b"TX=", b"CAD=", b"RSSI=", b"RADIO=")


class RealUnixClient:
    def request(
        self, path: str, payload: bytes, timeout: float, max_bytes: int
    ) -> bytes:
        """Connect to a Unix stream socket, send `payload`, read one bounded reply.

        A complete line the daemon sends on its own (`_DAEMON_BROADCASTS`) is dropped and the
        read goes on; it stops at the first other complete line, EOF or `max_bytes`, and returns
        the bytes from that line on. At `max_bytes` it returns every byte read, so a caller's
        cap check still sees the cap. Raises OSError on any transport problem; callers convert
        that to evidence.
        """
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(path)
            sock.sendall(payload)
            data = b""                              # every byte read: the cap counts them all
            reply = b""                             # the bytes from the first non-broadcast line on
            while len(data) < max_bytes:
                chunk = sock.recv(min(512, max_bytes - len(data)))
                if not chunk:
                    break
                data += chunk
                reply += chunk
                while reply.startswith(_DAEMON_BROADCASTS) and b"\n" in reply:
                    reply = reply.split(b"\n", 1)[1]
                if b"\n" in reply:
                    break
            return data if len(data) >= max_bytes else reply

    def send(self, path: str, payload: bytes, timeout: float) -> None:
        """Fire-and-forget: connect, send, close. No reply is read (used for the
        daemon's raw DATA socket, which transmits but does not answer)."""
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(path)
            sock.sendall(payload)


@dataclass
class System:
    """Facade bundling the four backends used by the probes, and the host facts the USB probes read: the sysfs
    root (None: no USB bus), the root holding the udev rule (None: no rule installed) and the group reader
    (None: no group can be named, UNKNOWN). The defaults are a System built in a test: no host read."""

    runner: CommandRunner
    procfs: ProcFs
    fs: FileSystem
    unix: UnixClient
    daemon_dir: str = ""           # the folder of the sockets of the daemon LHPC starts (Paths.daemon_dir)
    sys_root: str | None = None
    etc_root: str | None = None
    usb_groups: Callable[[], tuple] | None = None


@dataclass(frozen=True)
class SystemProvider:
    """What a $LHPC_SYSTEM_PROVIDER factory returns (services._load_system_provider reads the fields)."""
    system: object                 # the System to use in place of RealSystem
    manifest_path: object          # the manifest to load in place of the packaged one, or None
    wrap_spawn: object             # wrap_spawn(real_spawn) -> guarded spawn, or None


def _gid_name(gid: int) -> str:
    import grp
    return grp.getgrgid(gid).gr_name


def host_usb_groups() -> tuple:
    """(effective group names, the account's configured group names, euid) of this process for the USB access
    checks, the names as frozensets (the library's input type). A group that cannot be named makes that set None,
    which the library reads as UNKNOWN: never a guessed "no access"."""
    import grp
    import pwd
    euid = os.geteuid()
    try:
        effective = frozenset(_gid_name(g) for g in {os.getegid(), *os.getgroups()})
    except (KeyError, OSError):
        effective = None
    try:
        pw = pwd.getpwuid(euid)
        configured = frozenset({g.gr_name for g in grp.getgrall() if pw.pw_name in g.gr_mem}
                               | {_gid_name(pw.pw_gid)})
    except (KeyError, OSError):
        configured = None
    return effective, configured, euid


def RealSystem(daemon_dir: str = "") -> System:
    return System(
        runner=RealCommandRunner(),
        procfs=RealProcFs(),
        fs=RealFileSystem(),
        unix=RealUnixClient(),
        daemon_dir=daemon_dir,
        sys_root="/sys",
        etc_root="/",
        usb_groups=host_usb_groups,
    )


# --- fake implementation (for tests) --------------------------------------


FAKE_DAEMON_DIR = "/fake/state/loraham"


@dataclass
class FakeSystem:
    """A fully data-driven System for tests. Build it, then read `.system`.

    A test's runtime root is a new temp folder, so the daemon's sockets have one fixed folder here: a socket in
    any root's `state/loraham` is looked up, and recorded in `sent`, as FAKE_DAEMON_DIR/<name>."""

    commands: dict[tuple[str, ...], CommandResult] = field(default_factory=dict)
    cmdlines_data: dict[int, list[str]] = field(default_factory=dict)
    listeners: list[Listener] = field(default_factory=list)
    owners: dict[int, int] = field(default_factory=dict)
    owner_incomplete: set[int] = field(default_factory=set)
    paths: set[str] = field(default_factory=set)
    sockets: set[str] = field(default_factory=set)
    char_devices: set[str] = field(default_factory=set)
    unix_replies: dict[str, bytes] = field(default_factory=dict)
    unix_errors: dict[str, str] = field(default_factory=dict)
    set_replies: dict[str, bytes] = field(default_factory=dict)  # path -> the ack to a SET (default OK)
    files: dict[str, str] = field(default_factory=dict)          # path -> text (fs.read_text)
    # path -> {"total_b","free_b","dev"} plus, optionally, "free_inodes"/"total_inodes" (absent = 0:
    # no inode test, as on a dynamic-inode filesystem)
    statvfs_data: dict[str, dict] = field(default_factory=dict)
    dirs: dict[str, list[str]] = field(default_factory=dict)     # path -> entries (fs.listdir)
    mtimes: dict[str, float] = field(default_factory=dict)       # path -> epoch seconds (fs.mtime)
    links: dict[str, str] = field(default_factory=dict)          # path -> target (fs.readlink)
    calls: list[list[str]] = field(default_factory=list)
    # Distinct names from the group methods (a dataclass field cannot share a method's name). Permissive
    # defaults, so a test that starts a hardware stack needs no group setup; the missing-capability case is
    # opted into with effective_group_names=frozenset(), and a "granted, restart pending" state with
    # configured_group_names={...} while effective_group_names=frozenset().
    effective_group_names: frozenset[str] = frozenset({"spi", "gpio"})
    configured_group_names: frozenset[str] = frozenset({"spi", "gpio"})
    sys_root: str | None = None                                  # a sysfs tree for the USB probes (None: no USB bus)
    etc_root: str | None = None                                  # a root holding the udev rule (None: none installed)
    absent_group_names: frozenset[str] = frozenset()              # groups the system does not have (a PC)

    # CommandRunner
    def run(self, argv: list[str], timeout: float, cwd: str | None = None, env: dict | None = None,
            stdin_text: str | None = None) -> CommandResult:
        self.calls.append(list(argv))
        return self.commands.get(
            tuple(argv),
            CommandResult(returncode=127, stdout="", stderr="no fake", not_found=True),
        )

    # ProcFs
    def cmdlines(self) -> dict[int, list[str]]:
        return dict(self.cmdlines_data)

    def tcp_listeners(self) -> list[Listener]:
        return list(self.listeners)

    def owner_pid(self, inode: int, budget_s: float) -> tuple[int | None, bool]:
        if inode in self.owner_incomplete:
            return None, True
        return self.owners.get(inode), False

    @staticmethod
    def _socket(path: str) -> str:
        _root, sep, name = path.rpartition("/state/loraham/")
        return f"{FAKE_DAEMON_DIR}/{name}" if sep else path

    def socket_owners(self, budget_s: float) -> dict[int, set[int]]:
        return {} if self.owner_incomplete else {inode: {pid} for inode, pid in self.owners.items()}

    def open_sockets(self, pid: int) -> set[int] | None:
        # A listener that a test gives no owner is the asked process's own.
        return None if self.owner_incomplete else {
            li.inode for li in self.tcp_listeners()
            if li.uid in (None, os.getuid()) and self.owners.get(li.inode, pid) == pid}

    # FileSystem
    def exists(self, path: str) -> bool:
        return (path in self.paths or self._socket(path) in self.sockets or path in self.char_devices
                or path in self.files)

    def read_text(self, path: str, max_bytes: int) -> str:
        # Reproduce the REAL byte semantics (encode → byte-slice → replacement-decode); a plain
        # string slice would be character-bounded and diverge on multibyte content.
        return self.files.get(path, "").encode("utf-8")[:max_bytes].decode(
            "utf-8", errors="replace")

    def statvfs(self, path: str) -> dict | None:
        return self.statvfs_data.get(path)

    def mtime(self, path: str) -> float | None:
        return self.mtimes.get(path)

    def readlink(self, path: str) -> str:
        return self.links.get(path, "")

    def listdir(self, path: str, max_entries: int) -> list[str]:
        # Mirror the REAL semantics: first max_entries in directory (insertion) order, then sorted.
        return sorted(list(self.dirs.get(path, []))[:max_entries])

    def is_socket(self, path: str) -> bool:
        return self._socket(path) in self.sockets

    def is_char_device(self, path: str) -> bool:
        return path in self.char_devices

    def effective_groups(self) -> frozenset[str]:
        return self.effective_group_names

    def configured_groups(self) -> frozenset[str]:
        return self.configured_group_names

    def group_exists(self, name: str) -> bool:
        return name not in self.absent_group_names

    # UnixClient
    sent: list[tuple[str, bytes]] = field(default_factory=list)

    def request(
        self, path: str, payload: bytes, timeout: float, max_bytes: int
    ) -> bytes:
        path = self._socket(path)
        if path in self.unix_errors:
            raise OSError(self.unix_errors[path])
        if payload.startswith(b"SET "):         # a CONF SET: recorded like send(), acked like the daemon
            self.sent.append((path, payload))
            return self.set_replies.get(path, b"OK\n")[:max_bytes]
        return self.unix_replies.get(path, b"")[:max_bytes]

    def send(self, path: str, payload: bytes, timeout: float) -> None:
        path = self._socket(path)
        if path in self.unix_errors:
            raise OSError(self.unix_errors[path])
        self.sent.append((path, payload))

    @property
    def system(self) -> System:
        # The USB group reader answers from the fake's group fields (one group model for SPI and USB); euid -1 =
        # unknown, so node_access never stats a real /dev node.
        return System(runner=self, procfs=self, fs=self, unix=self, daemon_dir=FAKE_DAEMON_DIR,
                      sys_root=self.sys_root, etc_root=self.etc_root,
                      usb_groups=lambda: (self.effective_group_names, self.configured_group_names, -1))
