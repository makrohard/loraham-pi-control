import os, re as _re, select, socket, stat, sys, time, subprocess
STEPS = []
# Exact position values THIS launcher passes to a child, so a failing step's error text
# cannot echo them back into the log. Filled by the renderer; empty when no GPS step runs.
_POS_VALUES = []
BINDING = None
GATED = False
META = {}
ROOT = ""
RESULT_REL = ()
RESULTS = []
_CLOCKS = {}                               # shares_clock group -> the monotonic start of its first wait
_MAX_RECORDS = 32
_MAX_DETAIL = 200

def _close_all(fds):
    for fd in reversed(fds):
        try:
            os.close(fd)
        except OSError:
            pass

def _walk_parent():
    # DESCRIPTOR-ANCHORED descent to the sidecar's PARENT under ROOT, mirroring
    # lhpc.core.runtime_fs._walk_parent (this runner is standalone stdlib-only and cannot import
    # lhpc — keep the two in step; tests/core/test_post_runner_file.py::test_the_two_walkers_agree
    # checks it). The ROOT is the trusted anchor and may LEGITIMATELY be a
    # symlink in the operator's setup, so it is opened WITHOUT O_NOFOLLOW; every component UNDER
    # it is opened O_DIRECTORY|O_NOFOLLOW relative to its parent's fd, so a parent swapped to a
    # symlink or a non-directory between validation and use is refused AT THE SYSCALL. O_NOFOLLOW
    # on the leaf alone never covered that. Returns the fd list (deepest last) or None.
    fds = []
    try:
        fds.append(os.open(ROOT, os.O_RDONLY | os.O_DIRECTORY))
        for comp in RESULT_REL[:-1]:
            fds.append(os.open(comp, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                               dir_fd=fds[-1]))
        return fds
    except OSError:
        _close_all(fds)
        return None

def _flush_results(done=False):
    # Terminal-outcome sidecar for the controller's status view. Best-effort: a write failure
    # must never change the runner's exit semantics, and an unsafe parent or leaf must never
    # cause a write OUTSIDE the runtime root — it fails the sidecar only.
    if not RESULT_REL:
        return
    try:
        import json
        blob = json.dumps({"v": 1, "meta": META, "binding": BINDING,
                           "steps": RESULTS[:_MAX_RECORDS], "done": done}).encode("utf-8")
    except Exception:
        return
    fds = _walk_parent()
    if fds is None:
        return
    pfd, name = fds[-1], RESULT_REL[-1]
    tmp = None
    try:
        try:
            lst = os.stat(name, dir_fd=pfd, follow_symlinks=False)
            if not stat.S_ISREG(lst.st_mode):
                return        # symlink / dir / FIFO / device leaf -> never publish through it
        except FileNotFoundError:
            pass              # first write: no leaf yet
        # UNIQUE temp leaf created RELATIVE to the held parent fd. NOTHING is pre-unlinked: the
        # old code deleted a path it had only predicted. O_EXCL means a collision is retried,
        # never consumed.
        fd = None
        for _ in range(64):
            cand = ".%s.tmp-%d-%s" % (name, os.getpid(), os.urandom(8).hex())
            try:
                fd = os.open(cand, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                             0o600, dir_fd=pfd)
            except FileExistsError:
                continue
            tmp = cand
            break
        if tmp is None:
            return
        with os.fdopen(fd, "wb") as f:
            f.write(blob)
            f.flush()
            os.fchmod(f.fileno(), 0o600)   # mode on the HELD fd (umask-proof, no re-resolve)
            fst = os.fstat(f.fileno())     # what we hold IS a fresh, single-link regular file
            if not stat.S_ISREG(fst.st_mode) or fst.st_nlink != 1:
                raise OSError("unsafe temp leaf")
            os.fsync(f.fileno())           # the rename must publish DURABLE content
        os.rename(tmp, name, src_dir_fd=pfd, dst_dir_fd=pfd)
        tmp = None
        os.fsync(pfd)                      # durable rename (parent dir entry)
    except Exception:
        if tmp is not None:
            try:
                os.unlink(tmp, dir_fd=pfd)
            except OSError:
                pass
    finally:
        _close_all(fds)

def _clean(text):
    # BOUNDED, SANITISED excerpt of a child's stderr. Tracebacks and file lines are dropped
    # whole (they leak the venv layout and, via a repr'd argument, potentially a secret); what
    # remains is collapsed to ONE printable line and hard-capped. The status view NEVER renders
    # this field — the full text goes to the post-start log, which the operator opens on purpose.
    out = []
    for line in (text or "").splitlines():
        s = line.strip()
        if not s or s.startswith("Traceback") or s.startswith("File "):
            continue
        out.append(s)
    joined = " ".join(out[-4:])
    joined = "".join(c for c in joined
                     if 0x20 <= ord(c) < 0x7F and c not in ('"', "'", "`"))
    return joined[:_MAX_DETAIL]

def _scrub(text):
    # POSITION SCRUB. A failing GPS step reports what it was asked to do, so a child's error
    # text can carry the operator's coordinates ("--setlat 51.4779"), a raw NMEA sentence, or
    # gpsd JSON. This log is written to disk and read by the console, so the child's output is
    # masked before it is emitted anywhere. Two layers: the exact values THIS launcher passed,
    # and generic position-shaped patterns for anything the child produced on its own.
    if not text:
        return text
    for _v in _POS_VALUES:
        if _v:
            text = text.replace(_v, "<redacted>")
    text = _re.sub(r"\$G[A-Z]{3,4}[^\r\n]*", "<nmea redacted>", text)
    text = _re.sub(r"(?i)\b(lat|lon|latitude|longitude)\b(\s*[:=]\s*)-?\d+(\.\d+)?",
                   r"\1\2<redacted>", text)
    return text

def _record(entry):
    # Flushed on EVERY append, so a failed step can never leave a successful empty sidecar
    # behind when the launcher exits non-zero.
    if len(RESULTS) < _MAX_RECORDS:
        RESULTS.append(entry)
        _flush_results()

def _armed():
    # ARM GATE: the controller writes ONE arm byte on stdin ONLY after this runner's ownership
    # record is durable. Until then the runner performs NO post-step side effect. EOF (the gate
    # closed without arming) or a bounded timeout -> exit having done nothing.
    try:
        r, _w, _x = select.select([0], [], [], 30)
        return bool(r) and os.read(0, 1) == b"1"
    except OSError:
        return False

def _main_ok():
    # BOUND to one exact main launch: before any side-effectful step re-verify that main pid is
    # ALIVE (not zombie/dead) and still has the SAME start time + session/group. A ceased, replaced
    # (pid reused with a new start time), or zombie main -> stop: never touch a restarted main.
    if not BINDING:
        return True
    try:
        with open("/proc/%d/stat" % BINDING["main_pid"], "rb") as f:
            rest = f.read().rsplit(b") ", 1)[1].split()
        state = rest[0].decode("ascii", "replace")
        pgrp, session, starttime = int(rest[2]), int(rest[3]), int(rest[19])
    except (OSError, ValueError, IndexError):
        return False
    if state in ("Z", "X", "x"):          # zombie / dead -> treat as ceased
        return False
    return (starttime == BINDING["main_starttime"] and session == BINDING["main_sid"]
            and pgrp == BINDING["main_pgid"])

def _main_gone_stop(rest):
    # The bound main is gone: no further step runs. The outcome is judged by EVERY step left, not
    # by the one that noticed: each REQUIRED step that never ran is recorded as main-gone and the
    # runner exits 1; only an all-optional remainder stops quietly with 0.
    req = [r for r in rest if r["kind"] != "delay" and not r.get("optional", True)]
    for r in req:
        _lbl = r.get("label") or ("exec" if r["kind"] == "exec" else "%s:%s" % (r["host"], r["port"]))
        entry = {"kind": r["kind"], "label": _lbl, "outcome": "main-gone", "attempts": 0,
                 "elapsed_s": 0.0, "skipped": True}
        if r["kind"] in ("tcp_wait", "tcp_send"):
            entry.update(host=r["host"], port=r["port"])
        _record(entry)
    sys.exit(1 if req else 0)

def _main_gone(s, si):
    # The bound main is gone at step s (STEPS[si]). A required step that never ran is not a success;
    # an optional one ends the run by the steps left: no further side effects, a required rest fails.
    if not s.get("optional", True):
        sys.exit(1)
    _main_gone_stop(STEPS[si + 1:])

def _why_stop(end):
    # THE exit test of every wait: the bound main gone, else the step's deadline passed; None = go on.
    if not _main_ok():
        return "main-gone"
    return "timeout" if time.monotonic() >= end else None

_CAP = 16 << 20                            # a log is read from its start up to this; a larger one is said so

def _said(text, t, final):
    # `text` in the answer `t` as a whole token: on each side where it starts or ends in a letter, digit or "-", it
    # must not run on into one ("Call:DL1AB-1" is in neither "OldCall:DL1AB-1" nor "Call:DL1AB-12"). A match at the
    # answer's end counts only for a complete answer (`final`: the peer closed it); before that it waits for more.
    tok = r"[A-Za-z0-9-]"
    head = "(?<!" + tok + ")" if _re.match(tok, text[:1]) else ""
    tail = "" if not _re.match(tok, text[-1:]) else "(?!" + tok + ")" if final else "(?=[^A-Za-z0-9-])"
    return _re.search(head + _re.escape(text) + tail, t) is not None

def _kept(a, b):
    # The same file, unchanged or only grown since `a` (an append keeps the bytes read before it valid).
    return a.st_ino == b.st_ino and (b.st_size > a.st_size or (b.st_size, b.st_mtime_ns) == (a.st_size, a.st_mtime_ns))

def _snapshot(rfd, end):
    # The file's first _CAP bytes, read to that size, as one consistent version: read in full and the file kept
    # (_kept) from before the read to after it, else it is read once more. Returns (bytes, larger than the cap,
    # the fstat before the read); None: no consistent read in two (or a stop).
    for _ in (1, 2):
        a = os.fstat(rfd)
        want, data = min(a.st_size, _CAP), b""
        while len(data) < want:
            if _why_stop(end):
                return None                       # nothing starts after the deadline or main's end
            chunk = os.pread(rfd, want - len(data), len(data))
            if not chunk:
                break                             # shrunk meanwhile: this read is not the whole version
            data += chunk
        if len(data) == want and _kept(a, os.fstat(rfd)):
            return data, a.st_size > _CAP, a
    return None

def _log_scan(s, end, t0, lbl):
    # ONE pass per poll and no state between passes. The path's file is pinned with O_PATH, which opens no device
    # (a FIFO, a tty or a serial port is never opened), must be a regular file under the roots, and is read from
    # its start through the pin as one consistent version (_snapshot); a hit counts only if the path still names
    # that file afterwards and the deadline and the bound main still hold. Both descriptors are closed on every
    # exit, each on its own. Boundary: the files are LHPC's own, under its runtime and source roots on local block
    # storage; FUSE and network filesystems there are out of scope, and so are a rewrite within one mtime tick, an
    # in-place rewrite that also grows the file during or right after the read, and a log truncated and regrown on every pass.
    path, pat = s["path"], s["pattern"].encode()
    tries, seen, nxt, warned, big, closewarn = 0, "", t0 + 30, False, False, False
    while True:
        why = _why_stop(end)
        if why:
            return why, tries, seen, time.monotonic(), big
        tries += 1
        hit = again = False
        pfd = rfd = None
        seen, big = "", False                     # what THIS pass saw: a rotated or absent file keeps no old state
        try:
            pfd = os.open(path, os.O_PATH | os.O_CLOEXEC)
            st = os.fstat(pfd)
            real = os.readlink("/proc/self/fd/%d" % pfd)
            seen = os.path.basename(real)
            outside = not real.startswith(tuple(r.rstrip("/") + "/" for r in s["roots"]))
            if outside or not stat.S_ISREG(st.st_mode):
                if not warned:                    # the pinned file itself, wherever the path's symlinks led
                    sys.stderr.write("log_wait %s: %s %s\n" % (lbl, path, "is outside the runtime and source roots"
                                                                  if outside else "is not a regular file"))
                    warned = True
            elif not _why_stop(end):              # no reopen once a stop holds
                rfd = os.open("/proc/self/fd/%d" % pfd, os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY | os.O_CLOEXEC)
                got = _snapshot(rfd, end)         # checks the stop before every read, the reopen's time included
                if got is not None:
                    data, big, snap = got
                    if pat in data and not _why_stop(end):   # nothing starts after a stop, this look included
                        cur = os.stat(path)
                        hit = cur.st_dev == st.st_dev and _kept(snap, cur)
                        again = not hit           # another file, or this one rewritten since the read: read again
        except OSError:
            pass                                  # absent (a guest provisioning) or unreadable: not yet
        finally:
            for fd in (rfd, pfd):
                if fd is not None:
                    try:
                        os.close(fd)              # each on its own: an error closing one never skips the other
                    except OSError as e:          # the descriptor is released anyway; said once per step
                        if not closewarn:
                            sys.stderr.write("log_wait %s: closing %s failed: %s\n" % (lbl, path, e.strerror))
                            closewarn = True
        if hit:
            now = time.monotonic()
            return _why_stop(end) or "ready", tries, seen, now, big
        if again:
            continue
        if time.monotonic() >= nxt:
            sys.stderr.write("log_wait %s: waiting %d s (%s)\n" % (lbl, time.monotonic() - t0, seen or "no log yet"))
            nxt += 30
        why = _why_stop(end)
        if why:
            return why, tries, seen, time.monotonic(), big
        time.sleep(max(0.0, min(2.0, end - time.monotonic())))   # the deadline may pass since the check

# The tcp_send step's helpers: what they read of the step (s) and its clock (t0) comes as an argument.
def _done(s, t0, oc, n, reported=None, refusal=None):
    entry = {"kind": "tcp_send",
             "label": s.get("label", "%s:%s" % (s["host"], s["port"])),
             "host": s["host"], "port": s["port"], "outcome": oc,
             "attempts": n, "elapsed_s": round(time.monotonic() - t0, 1)}
    if reported is not None:     # the value the node last reported (an unconfirmed one keeps it)
        entry["reported"] = "".join(c for c in reported if c.isprintable())[:32]
    if refusal is not None:      # the device's refusal of the last send (refused_line)
        entry["refusal"] = "".join(c for c in refusal if c.isprintable())[:64]
    _record(entry)

def _read(conn, done):
    # ONE answer, read to its end: a slow guest (QEMU on a Zero 2 W) may take many
    # seconds for its first byte and pause between chunks. Up to 30 s for the first
    # byte, then at most 2 s of silence; stop as soon as `done` holds. Returns (the answer,
    # closed): only an answer the peer closed is complete - not one cut by the cap, a timeout or an error.
    buf, closed = b"", False
    end2 = time.monotonic() + 30.0
    while len(buf) < 4096:
        left = end2 - time.monotonic()
        if left <= 0:
            break
        conn.settimeout(min(left, 2.0) if buf else left)
        try:
            chunk = conn.recv(1024)
        except OSError:              # includes socket.timeout
            break
        if not chunk:
            closed = True
            break
        buf += chunk
        if done(buf.decode("utf-8", "replace")):
            break
    return buf.decode("utf-8", "replace"), closed

def _full(t):
    # The reply's COMPLETE lines (a last line still arriving is not one yet), without their CR.
    return [ln.rstrip("\r") for ln in t.split("\n")[:-1]]

def _has(rx, t):
    return any(_re.fullmatch(rx, ln) for ln in _full(t))

def _values(s, t):
    # The line form's values: every complete line matching probe_line. Two different ones prove nothing.
    return {m.group(1) for ln in _full(t) if (m := _re.fullmatch(s["probe_line"], ln))}

def _probe_values(s):
    with socket.create_connection((s["host"], s["port"]), 2) as pc:
        pc.sendall(s["probe"].encode())
        return _read(pc, lambda t: False)[0]    # the WHOLE reply: a second power line is seen

if __name__ == "__main__":                 # the launcher run; an import (a test) runs nothing
    if GATED and not _armed():
        sys.exit(0)                            # detached runner never armed -> no side effects at all

    for _si, s in enumerate(STEPS):
        k = s["kind"]
        try:
            if k == "delay":
                time.sleep(s["seconds"])
            elif k == "exec":
                t0 = time.monotonic()
                if not _main_ok():
                    _record({"kind": "exec", "label": s.get("label", "exec"), "outcome": "main-gone",
                             "rc": None, "attempts": 0, "elapsed_s": 0.0})
                    _main_gone(s, _si)   # no further side effects; a required rest fails
                rc, err, cut = None, "", None    # cut: (outcome, detail) of an exec that timed out or could not start
                try:
                    # stdout stays DEVNULL (the volume source); ONLY stderr is captured, re-emitted
                    # verbatim to OUR stderr (the post-start log keeps full fidelity) and stored as a
                    # sanitised, bounded excerpt that the status view never renders.
                    cp = subprocess.run(s["argv"], shell=False, timeout=120,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                    rc = cp.returncode
                    err = _scrub((cp.stderr or b"").decode("utf-8", "replace"))
                    if err:
                        sys.stderr.write(err if err.endswith("\n") else err + "\n")
                except subprocess.TimeoutExpired:
                    cut = ("timeout", "")
                except OSError as e:        # ENOENT: the binary is not there at all
                    cut = ("failed", _clean(str(e)))
                if not _main_ok():          # every outcome of an exec that ran up to 120 s counts only for a main still running
                    _record({"kind": "exec", "label": s.get("label", "exec"), "outcome": "main-gone", "rc": rc,
                             "attempts": 1, "elapsed_s": round(time.monotonic() - t0, 1)})
                    _main_gone(s, _si)
                if cut:
                    _record({"kind": "exec", "label": s.get("label", "exec"), "outcome": cut[0],
                             "rc": None, "attempts": 1, "elapsed_s": round(time.monotonic() - t0, 1), "detail": cut[1]})
                    if not s.get("optional", True):
                        sys.exit(1)
                    continue
                _record({"kind": "exec", "label": s.get("label", "exec"),
                         "outcome": ("ok" if rc == 0 else "failed"), "rc": rc, "attempts": 1,
                         "elapsed_s": round(time.monotonic() - t0, 1),
                         "detail": ("" if rc == 0 else _clean(err))})
                if rc != 0 and not s.get("optional", True):
                    sys.exit(rc)            # a required exec that fails fails the launcher
            elif k == "tcp_wait":
                t0 = time.monotonic()
                _lbl = s.get("label", "%s:%s" % (s["host"], s["port"]))
                if not _main_ok():
                    _record({"kind": "tcp_wait", "label": _lbl, "host": s["host"], "port": s["port"],
                             "outcome": "main-gone", "attempts": 0, "elapsed_s": 0.0})
                    _main_gone(s, _si)   # bound main already gone -> do not even wait
                end, tries = t0 + s["timeout"], 0
                while True:                 # the scan's exits: _why_stop before each try, sleep and the commit
                    oc = _why_stop(end)
                    if oc:
                        break
                    rest = end - time.monotonic()
                    if rest <= 0:           # an expired budget starts nothing, not even a short connect
                        oc = _why_stop(end) or "timeout"
                        break
                    tries += 1
                    try:                    # an IP address (the resolver's rule): no name lookup, only the connect
                        socket.create_connection((s["host"], s["port"]), min(2.0, rest)).close()
                        oc = _why_stop(end) or "ready"
                        break
                    except OSError:
                        pass
                    oc = _why_stop(end)
                    if oc:
                        break
                    time.sleep(max(0.0, min(2.0, end - time.monotonic())))   # may pass since the check
                _record({"kind": "tcp_wait", "label": _lbl, "host": s["host"], "port": s["port"],
                         "outcome": oc, "attempts": tries, "elapsed_s": round(time.monotonic() - t0, 1)})
                if oc == "main-gone":
                    _main_gone(s, _si)   # main lost mid-wait: no further step runs
                if oc != "ready" and not s.get("optional", True):
                    sys.exit(1)             # a required endpoint that never appears fails
            elif k == "log_wait":
                t0 = time.monotonic()
                _lbl = s.get("label", "log")
                if not _main_ok():
                    _record({"kind": "log_wait", "label": _lbl, "path": s["path"], "outcome": "main-gone",
                             "attempts": 0, "elapsed_s": 0.0})
                    _main_gone(s, _si)
                # ONE clock per step (a reboot re-reads, never restarts it); a shares_clock group's waits all end by
                # the group's start + their timeout (the stored start is never later than this one's)
                end = (_CLOCKS.setdefault(s["clock"], t0) if s.get("clock") else t0) + s["timeout"]
                oc, tries, seen, now, big = _log_scan(s, end, t0, _lbl)
                _record({"kind": "log_wait", "label": _lbl, "path": s["path"], "outcome": oc, "attempts": tries,
                         "elapsed_s": round(now - t0, 1),
                         **({"detail": "scanned the first %d MiB of a larger log" % (_CAP >> 20)} if big else {})})
                sys.stderr.write("log_wait %s: ready after %d s\n" % (_lbl, now - t0) if oc == "ready" else
                                 "log_wait %s: %s after %d s (log %s%s)\n" % (_lbl, "not ready" if oc == "timeout" else oc,
                                                                             now - t0, s["path"],
                                                                             "; scanned the first %d MiB of a larger log"
                                                                             % (_CAP >> 20) if big else ""))
                if oc == "main-gone":
                    _main_gone(s, _si)   # main lost mid-wait: no further step runs
                if oc != "ready" and not s.get("optional", True):
                    sys.exit(1)                       # a required line that never appears fails the launcher
            elif k == "tcp_send":
                reps = s.get("repeat", 1)
                sent = 0
                t0 = time.monotonic()
                lined = bool(s.get("probe_line"))
                valued = lined or bool(s.get("probe") and s.get("probe_value"))
                probing = valued or bool(s.get("probe") and s.get("probe_stop_on"))
                skipped = False
                answered = False             # some probe got a reply (value forms only)
                reported = None              # the value the node last reported (value forms only)
                refusal = None               # the last send's reply held a refusal line (line form)
                # The schedule is a CLOCK: attempt k starts no earlier than t0 + sum(ivs[:k]), and no
                # NEW attempt starts after its END, the last slot plus its own interval (checked at each
                # attempt's entry, after the sleep) — a required run sits inside the start's outer timeout,
                # so slow reads or a late sleep must not stretch it. An attempt begun before the end may
                # still send after it, behind a slow probe (2 s + 30 s): the required budget counts one
                # whole attempt (lifecycle.py).
                ivs = s.get("intervals") or [s.get("interval", 0)] * (reps - 1)
                window_end = t0 + s.get("window_s", 0)
                n = 0
                for i in range(reps):
                    if i and window_end > t0 and time.monotonic() > window_end:
                        break                # the schedule is over: no NEW attempt
                    n = i + 1
                    if not _main_ok():
                        sys.stderr.write("tcp_send %s:%s: main process gone/replaced -> stop (no send)\n"
                                         % (s["host"], s["port"]))
                        _done(s, t0, "main-gone", i)
                        # exit WITHOUT sending — never hit a restarted main; a required send failed,
                        # and so does an optional one with a required step still to come
                        _main_gone(s, _si)
                    acked = False
                    try:
                        if probing:
                            # READINESS-GATED (18 buffered callsign-push replays
                            # per start): the guest accepts connects long before its console
                            # is alive, and it serves ONE exchange per connection. Probe on
                            # its OWN connection; NO REPLY = still booting -> retry WITHOUT
                            # sending; a matching reply = already set -> ZERO sends, ever.
                            if lined:
                                _hit = lambda t: False                  # the whole reply (G2 B2: every power line)
                            elif valued:
                                _hit = lambda t, rx=s["probe_value"]: _re.search(rx, t) is not None
                            else:
                                _hit = lambda t, rx=s["probe_stop_on"]: _said(rx, t, False)
                            with socket.create_connection((s["host"], s["port"]), 2) as pc:
                                pc.sendall(s["probe"].encode())
                                r, closed = _read(pc, _hit)
                            if not r.strip():
                                sys.stderr.write("tcp_send %s:%s: console not ready "
                                                 "(attempt %d/%d) -> no send\n"
                                                 % (s["host"], s["port"], i + 1, reps))
                                raise OSError("console deaf")
                            if lined:
                                answered = True
                                vals = _values(s, r)
                                if not vals:
                                    sys.stderr.write("tcp_send %s:%s: probe reply incomplete "
                                                     "(attempt %d/%d) -> no send\n"
                                                     % (s["host"], s["port"], i + 1, reps))
                                    raise OSError("probe reply incomplete")
                                reported = vals.pop() if len(vals) == 1 else None
                                if reported is None:
                                    sys.stderr.write("tcp_send %s:%s: the probe reply names different values "
                                                     "(attempt %d/%d) -> no proof, send\n"
                                                     % (s["host"], s["port"], i + 1, reps))
                                elif reported == s["probe_expect"]:
                                    sys.stderr.write("tcp_send %s:%s: probe matched -> already "
                                                     "set, skipping\n" % (s["host"], s["port"]))
                                    skipped = True
                                    break
                            elif valued:
                                answered = True
                                m = _re.search(s["probe_value"], r)
                                if m is None:
                                    sys.stderr.write("tcp_send %s:%s: probe reply incomplete "
                                                     "(attempt %d/%d) -> no send\n"
                                                     % (s["host"], s["port"], i + 1, reps))
                                    raise OSError("probe reply incomplete")
                                reported = m.group(1)
                                if m.group(1) == s["probe_expect"]:
                                    sys.stderr.write("tcp_send %s:%s: probe matched -> already "
                                                     "set, skipping\n" % (s["host"], s["port"]))
                                    skipped = True
                                    break
                            elif _said(s["probe_stop_on"], r, closed):
                                sys.stderr.write("tcp_send %s:%s: probe matched -> already "
                                                 "set, skipping\n" % (s["host"], s["port"]))
                                skipped = True
                                break
                        if not _main_ok():   # the probe read takes up to 30 s: the main is checked again before the send
                            break
                        with socket.create_connection((s["host"], s["port"]), 2) as c:
                            c.sendall(s["data"].encode())
                            if lined:
                                ans, _ = _read(c, lambda t: False)   # the whole reply: a refusal after an ACK is seen
                                # the LAST firmware refusal of the step: a later silent attempt never erases it (G2 N1)
                                refusal = next((m.group(1) for ln in _full(ans)
                                                if (m := _re.fullmatch(s["refused_line"], ln))), refusal)
                                acked = _has(s["ack_line"], ans)     # only starts the confirming probe below
                            elif s.get("stop_on"):
                                acked = _said(s["stop_on"], *_read(c, lambda t, rx=s["stop_on"]: _said(rx, t, False)))
                        sent += 1                # one complete connect + sendall succeeded
                        if acked and lined:
                            # An ACK line only says the console printed one: the set holds when a FRESH probe reports
                            # exactly the wanted value (G2 B3). Unconfirmed until then, a failed probe included.
                            acked = False
                            vals = _values(s, _probe_values(s))
                            if vals:
                                reported = next(iter(vals)) if len(vals) == 1 else None
                            acked = vals == {s["probe_expect"]}
                            if not acked:
                                sys.stderr.write("tcp_send %s:%s: acknowledged, but the probe does not confirm "
                                                 "(attempt %d/%d)\n" % (s["host"], s["port"], i + 1, reps))
                    except OSError as e:
                        sys.stderr.write("tcp_send %s:%s attempt %d/%d failed: %s\n"
                                         % (s["host"], s["port"], i + 1, reps, e))
                    if acked:
                        sys.stderr.write("tcp_send %s:%s: acknowledged on attempt %d\n"
                                         % (s["host"], s["port"], i + 1))
                        break                # ACK received: no further blind repeats
                    if i + 1 < reps:         # a zero-length schedule (plain `repeat`, no interval) has no clock
                        wait = t0 + sum(ivs[:i + 1]) - time.monotonic()
                        if wait > 0:
                            time.sleep(wait)
                if not _main_ok():           # a probe or ack read takes up to 30 s: no result counts for a main gone since
                    sys.stderr.write("tcp_send %s:%s: main process gone/replaced -> stop\n" % (s["host"], s["port"]))
                    _done(s, t0, "main-gone", n)
                    _main_gone(s, _si)
                if skipped:
                    _done(s, t0, "probe-matched", n)
                    continue                 # desired state already present
                # Truthful: a REQUIRED send fails only if EVERY attempt failed (one success is enough,
                # even if later idempotent repeats fail). An OPTIONAL send never gates the start.
                if acked:
                    _done(s, t0, "acked", n)
                elif valued and answered:
                    # The node answered but never reported the wanted value (a cut reply, another
                    # format, or a send it never took): record it as UNVERIFIED so `lhpc status` says
                    # so. Diagnostic only: the step exits 0, as 0.9.2 did for a console that answered
                    # (it sent blind and passed as `sent-unacked`); failing the start here would be a
                    # changed refusal. A console that never answered still ends `exhausted` below.
                    _done(s, t0, "unverified", n, reported, refusal)
                    sys.stderr.write("tcp_send %s:%s: value never confirmed in %d attempt(s); the node may use %s%s\n"
                                     % (s["host"], s["port"], n,
                                        "its own value %r" % reported if reported is not None else "an unknown value",
                                        "; it refused: %r" % refusal if refusal is not None else ""))
                elif sent == 0:
                    _done(s, t0, "exhausted", n)
                    if not s.get("optional", True):
                        sys.stderr.write("tcp_send %s:%s: all %d attempt(s) failed\n"
                                         % (s["host"], s["port"], n))
                        if s.get("on_exhausted") != "warn":
                            sys.exit(1)
                else:
                    _done(s, t0, "sent-unacked", n)
        except Exception:
            _flush_results()
            if not s.get("optional", True):
                sys.exit(1)
    _flush_results(True)
