"""The web and start jobs, their logs and job markers (a ControllerService mixin)."""
from __future__ import annotations

from . import binary_extras, jobs, procident, runtime_fs, validators, web_client
from . import rflog as _rflog
from .model import UP_STATES
from .paths import PathContainmentError
from .service_base import ActionResult, AdmissionRefused, admission_refusal
from .snapshot_memo import invalidates_snapshot


class JobsOpsMixin:

    # Retention of the logs `prune_logs` may delete.
    LOG_RETENTION = 200          # at most this many files
    LOG_RETENTION_BYTES = 64 * 1024 * 1024   # and this many bytes in total

    # A `.job` marker is a small TOML file; a larger one is not read.
    _JOB_MARKER_MAX = 64 * 1024

    def log_tail(self, target: str, lines: int = 300, job: str | None = None, *, rid: str = ""):
        """(path, last lines) of one log for the web log view: the job log `job` (`<name>.log` under logs/), else the
        process log of `target`'s component; `rid` picks the instance on that radio. ("", []) when there is none."""
        if job:
            # `job` comes from the browser: one file name ending in .log, or a radio's own RF log (`<rid>/rf-<x>.log`),
            # and not a symlink.
            try:
                name = job if _rflog.RADIO_JOB.fullmatch(str(job)) else validators.path_component(job, field="job log")
            except validators.ValidationError:
                return "", []
            if not name.endswith(".log"):
                return "", []
            try:
                p = self._paths.under("logs", name)
            except PathContainmentError:
                return "", []
            if p.is_symlink() or not p.is_file() or not _rflog.radio_dir_ok(self._paths, name):
                return "", []
            from . import runtime_fs
            rf = _rflog.by_job(name)
            if rf is not None:
                if rf[0].native:
                    self._rflog_roll_native(p)     # cut it first when it is over its cap
                return str(p), self._rflog_tail(p, lines)
            return str(p), runtime_fs.tail(self._paths, p, lines)
        s = self.stack(target)
        if s is not None and s.main_component:
            comp = s.main_component
        else:
            idx = self._component_index()
            if target not in idx:
                return "", []
            comp = idx[target][1]
        return self._lifecycle().logs(comp, lines, rid=rid)

    _WEB_ADMIT_TIMEOUT_S = 3.0

    def _web_admit_timeout(self) -> float:
        import os
        try:
            t = float(os.environ.get("LHPC_WEB_ADMIT_TIMEOUT_S", str(self._WEB_ADMIT_TIMEOUT_S)))
            return t if t > 0 else self._WEB_ADMIT_TIMEOUT_S
        except (TypeError, ValueError):
            return self._WEB_ADMIT_TIMEOUT_S

    def _web_admit_handshake(self, log: str, attempt_id: str):
        """Wait a short time for the admission of the job just started: ("admitted", ""), ("blocked", why) or
        ("pending", ""). The attempt was reserved before the spawn, so a missing or other one blocks."""
        import time as _t

        from . import jobresult
        deadline = _t.monotonic() + self._web_admit_timeout()
        while True:
            rec = jobresult.read_one(self._paths, log)
            if rec is None or rec.get("attempt_id") != attempt_id:
                return "blocked", "job attempt was superseded"
            st = rec.get("state")
            if st == "running":
                return "admitted", ""
            if st == "unsafe":                     # needs Recover
                return "blocked", (rec.get("detail") or "the job could not be tracked")
            if st in ("done", "failed"):
                # Admitted: it ran, so its log and result are shown. Not admitted: it did not get to run.
                if rec.get("admitted"):
                    return "admitted", ""
                return "blocked", (rec.get("detail") or "the job could not start")
            if _t.monotonic() >= deadline:         # still `starting`
                return "pending", ""
            _t.sleep(0.05)

    def _web_unsafe_source_block(self, src_keys) -> str:
        """Why a web job on these sources is refused, else "": an earlier attempt on one of them reads unsafe, by the
        same projection as the task banner (`_project_job`)."""
        from . import jobresult
        want = set(src_keys or [])
        if not want:
            return ""
        for log, rec in jobresult.read_results(self._paths):
            keys = set(rec.get("source_keys") or [])
            # a record whose target is not in the manifest is skipped
            if not (self.stack_of(rec.get("target", "")) or self.stack(rec.get("target", ""))):
                continue
            if not (want & keys):
                continue
            state, _hint = self._project_job(rec, log)
            if state == "unsafe":
                return (f"blocked — a previous {rec.get('op', 'job')} on this source ended unsafe; "
                        "Recover it first")
        return ""

    @invalidates_snapshot
    def spawn_web_job(self, op: str, target: str, source: str = "pinned", pins: str | None = None):
        """Start the detached build, test or install job(s) of `target`: (log name, admission, text), the admission
        "admitted", "pending" or "blocked" (no log name; the text says why). The main job goes first; when it is
        blocked, no other is started. `pins`: what an install was confirmed for (`manual_pin.confirmation`), None: not compared."""
        import os
        import sys
        import time as _time
        import uuid

        from . import build_plan, commands, jobresult, procident, reslock, runtime_fs
        life = self._lifecycle()
        import contextlib as _contextlib
        _adm_stack = _contextlib.ExitStack()
        try:
            self._admit(_adm_stack, "web-job", target)
        except AdmissionRefused as _adm:
            _adm_stack.close()
            return None, "blocked", _adm.reason
        except reslock.ResourceBusy as busy:
            _adm_stack.close()
            return None, "blocked", busy.message("a task is starting right now — retry")
        try:
            _sid = self.stack_of(target) or target
            if op == "install":
                # any channel the stack allows, a binary one too
                if (_cerr := self.channel_error(_sid, source)):
                    return None, "blocked", _cerr
            elif ((op == "build" and (_blk := binary_extras.build_block_reason(self, target)))
                    or (op == "test" and (_blk := self.binary_block_reason(_sid, "host tests")))):
                return None, "blocked", _blk
            items, err = self._resolve(target)
            if err:
                return None, "blocked", err
            comps = [c for _, c in items]
            # `web_build` picks what one Build builds: its jobs can run in parallel.
            build_dep_note = ""
            by_all = {c.id: c for st in self.stacks() for c in st.components}
            if op == "build":
                from . import web_build
                comps, build_dep_note, why = web_build.round_for(self, comps, self.stack(target))
                if why:
                    return None, "blocked", why
            src_paths = {c.source.path for c in comps if c.source}
            src_keys = sorted({reslock.source_lock_key(c.source.path) for c in comps if c.source})

            # what refuses the request before a job starts
            gate = self._auto_install_gate()
            if gate:
                return None, "blocked", f"blocked — {gate}"
            ublk = self._web_unsafe_source_block(src_keys)
            if ublk:
                return None, "blocked", ublk
            pre = self._web_source_precheck(src_paths)
            if pre:
                return None, "blocked", f"blocked — {pre}"

            runtime = str(self._paths.runtime_root)
            runtime_fs.ensure_dir(self._paths, self._paths.under("state", "locks"))
            post_dir = self._paths.under("state", "jobs")
            runtime_fs.ensure_dir(self._paths, post_dir)
            index_lock = str(reslock.lock_file_path(self._paths, self._installer()._index_key()))

            def _settle_track(log, aid, pid, tracked):
                """Settle the attempt from a `_track_or_terminate` result and return its outcome: not proven stopped =
                `unsafe`, stopped = `failed`, tracked = left as it is."""
                outcome, terr = tracked
                if outcome is jobs.TrackOutcome.TERMINATION_UNVERIFIED:
                    jobresult.terminalize(self._paths, log, aid, "unsafe",
                                          detail="the job could not be identity-tracked and its stop is "
                                                 "UNPROVEN — inspect processes (ps) then Recover",
                                          driver_ident=procident.proc_identity(pid))
                elif outcome is jobs.TrackOutcome.TERMINATED:
                    jobresult.terminalize(self._paths, log, aid, "failed", detail=terr[:200])
                return outcome

            def _spawn_cli(op, cid, keys, args=(), env=None):   # the job is the CLI's own command
                log, aid = f"{op}-{cid}.log", uuid.uuid4().hex
                if not jobresult.reserve(self._paths, log, aid, op, cid, self.stack_of(cid) or "", keys):
                    return None, aid, f"could not record the {op} job (a live attempt exists)"
                with jobresult.settle_on_raise(self._paths, log, aid):
                    argv = [sys.executable, "-m", "lhpc", op, cid, "--yes", *args, "--web-result", log, "--attempt-id", aid]
                    ln, pid = life.spawn_job(log[:-4], argv, runtime, env=env)
                    if not ln or not pid:
                        jobresult.terminalize(self._paths, log, aid, "failed", detail="could not start")
                        return None, aid, f"could not start {op} for '{cid}'"
                return log, aid, (ln, pid, cid)

            def _spawn_build(c, steps, name):
                log, aid = name + ".log", uuid.uuid4().hex
                src = str(life.source_dir(c))
                ckeys = sorted({reslock.source_lock_key(c.source.path)}) if c.source else []
                lock_paths = ([str(reslock.lock_file_path(self._paths, ckeys[0]))] if ckeys else [])
                # A build also locks the other sources it consumes, shared, so parallel jobs can use one of them.
                shared_paths = ([str(reslock.lock_file_path(self._paths, reslock.source_lock_key(sp)))
                                 for sp in build_plan.lock_sources([c], by_all)
                                 if not (c.source and sp == c.source.path)]
                                if op == "build" else [])
                if not jobresult.reserve(self._paths, log, aid, op, c.id,
                                         self.stack_of(c.id) or "", ckeys):
                    return None, aid, f"could not record the {op} job for '{c.id}' (a live attempt exists)"
                with jobresult.settle_on_raise(self._paths, log, aid):
                    try:
                        # The launcher does what lifecycle.build() does with the build marker. It reads the revisions of
                        # the consumed sources itself, once it holds its locks.
                        from .lifecycle import BUILD_MARKER_TEXT
                        # A test run comes through here too; it leaves the build marker alone.
                        _mark = bool(c.build_marker) and op == "build"
                        marker_path = str(life.source_dir(c) / c.build_marker) if _mark else ""
                        marker_text = BUILD_MARKER_TEXT if _mark else ""
                        consumed = (build_plan.consumed_sources(c, by_all, life.source_dir,
                                                                self.binary_capable(c.id))
                                    if _mark else [])
                        inputs = self._build_inputs_to_record(c) if _mark else None
                        # The limits of the CLI path; the launcher puts a build's manifest value through
                        # `progress.build_limits`.
                        step_timeout = (c.build_timeout if op == "build"
                                        else (c.test_timeout or life.TEST_TIMEOUT_S))
                        script = commands.render_build_launcher(
                            steps, runtime, src, lock_paths, index_lock=index_lock,
                            shared_lock_paths=shared_paths, consumed=consumed,
                            result_name=log, attempt_id=aid, op=op, target=c.id, stack=self.stack_of(c.id) or "",
                            marker_path=marker_path, marker_text=marker_text,
                            inputs_path=str(inputs[0]) if inputs else "",
                            inputs_text=inputs[1] if inputs else "",
                            step_timeout=step_timeout, round_lock_path=round_lock,
                            **({"rev_path": str(_own[0]), "rev_consumed": _own[1]}
                               if _mark and (_own := self._own_rev_source(c)) else {}))
                    except commands.CommandError as exc:
                        jobresult.terminalize(self._paths, log, aid, "failed", detail=str(exc)[:200])
                        return None, aid, f"cannot {op} '{c.id}': {exc}"
                    uid = f"{name}-{os.getpid()}-{_time.monotonic_ns()}"
                    try:
                        launcher = runtime_fs.write_launcher(self._paths, post_dir / f"{uid}.py", script)
                    except (OSError, PathContainmentError) as exc:   # the attempt is reserved: settle it
                        jobresult.terminalize(self._paths, log, aid, "failed", detail=str(exc)[:200])
                        return None, aid, f"cannot {op} '{c.id}': {exc}"
                    ln, pid = life.spawn_job(name, [sys.executable, str(launcher)], src)
                    if not ln or not pid:
                        jobresult.terminalize(self._paths, log, aid, "failed", detail="could not start")
                        return None, aid, f"could not start {op} for '{c.id}'"
                return log, aid, (ln, pid, c.id)

            def _launch(spawn_fn, adm_stack):
                """Start one job: reserve and spawn under task admission, read the child's identity, release admission,
                then write the job marker. The child waits for that marker before it asks for admission itself, so the
                parent no longer holds it. Returns (log, attempt id, outcome); without a log the last one is the
                reason."""
                log, aid, spawned = spawn_fn()
                if log is None:
                    adm_stack.close()
                    return None, aid, spawned
                ln, pid, cid = spawned
                ident = procident.proc_identity(pid)              # first, while the pid is fresh
                adm_stack.close()                                  # then release admission
                return log, aid, _settle_track(                    # then write the marker, or stop the child
                    log, aid, pid, self._track_or_terminate(life, ln, pid, cid, op,
                                                            attempt_id=aid, ident=ident))

            # the jobs, the main component's first
            if op == "install":
                spawn_fns = [lambda: _spawn_cli("install", target, src_keys, ("--source", source, *(("--expect-pins", pins) if pins is not None else ())))]
            else:
                bj = []
                for c in comps:
                    if op == "build" and c.build_steps:
                        bj.append((c, list(c.build_steps), f"build-{c.id}"))
                    elif op == "test" and c.test_argv:
                        bj.append((c, [{"argv": list(c.test_argv)}], f"test-{c.id}"))
                if not bj:
                    return None, "blocked", f"nothing to {op} for '{target}'"
                s = self.stack(target)
                main_id = s.main if s else None
                pi = next((i for i, (c, _, _) in enumerate(bj) if c.id == main_id), 0)
                ordered = [bj[pi]] + [j for i, j in enumerate(bj) if i != pi]
                ordered.sort(key=lambda j: op == "build" and j[0].id == web_client.COMPONENT)   # last: it holds admission
                spawn_fns = [(lambda c=c: _spawn_cli("build", c.id, [], env={"PYTHONUNBUFFERED": "1"}))  # live log
                             if op == "build" and c.id == web_client.COMPONENT
                             else (lambda c=c, st=st, nm=nm: _spawn_build(c, st, nm)) for (c, st, nm) in ordered]

            round_lock = build_plan.round_lock(self._paths, self._system.fs)  # "" = this box runs jobs in parallel
            plog, paid, pout = _launch(spawn_fns[0], _adm_stack)   # the main job first
            if plog is None:                        # not started
                self.prune_logs()
                return None, "blocked", f"blocked — {pout}"
            if pout is jobs.TrackOutcome.TERMINATION_UNVERIFIED:   # not proven stopped
                self.prune_logs()
                return None, "blocked", "blocked — the job could not be tracked; Recover it first"
            if pout is jobs.TrackOutcome.TERMINATED:   # proven stopped
                self.prune_logs()
                return None, "blocked", "blocked — the job process was terminated before it ran"
            admission, reason = self._web_admit_handshake(plog, paid)
            if admission == "blocked":
                self.prune_logs()
                return None, "blocked", (f"blocked — {reason}" if reason and not reason.startswith("blocked")
                                         else (reason or "blocked"))
            for fn in spawn_fns[1:]:            # the other jobs
                _sec = _contextlib.ExitStack()  # each with its own admission
                try:
                    self._admit(_sec, "web-job", target)
                except (AdmissionRefused, reslock.ResourceBusy):
                    _sec.close()
                    break
                with _sec:                      # released also when the spawn raises
                    _launch(fn, _sec)
            self.prune_logs()
            return plog, admission, build_dep_note

        finally:
            _adm_stack.close()   # for the returns before the spawn

    @invalidates_snapshot
    def spawn_start_job(self, op: str, target: str, band: str = "", stop_owners: bool = False,
                        cascade: bool = False, rid: str = "", plan_hash: str | None = None, join: bool = False):
        """Start a detached web start or restart (`lhpc _stack-start`): (log name, admission, text) as in
        `spawn_web_job`, with "admission_blocked" for a refused admission. The log is `web-<op>-<target>[-<rid>].log`,
        not the `start-<x>.log` of the process it starts. One attempt per log."""
        import contextlib as _contextlib
        import sys
        import uuid

        from . import jobresult, procident, reslock
        if op not in ("start", "restart"):
            return None, "blocked", f"{op} is not a detached operation"
        if not (self.stack(target) or self.stack_of(target)):
            return None, "blocked", f"unknown stack or component '{target}'"
        if band and not rid:                     # a ?band= request means the band's one radio
            from . import instances
            rid, why = instances.one_radio(self, self.stack_of(target) or target, band)    # none or several: refused
            if why:
                return None, "blocked", why
        life = self._lifecycle()
        _adm = _contextlib.ExitStack()
        try:
            self._admit(_adm, "web-job", target)
        except AdmissionRefused as _a:
            _adm.close()
            # the page shows this text, so it carries the next commands
            res = admission_refusal(_a)
            return None, "admission_blocked", " ".join(
                [res.summary, *(f"Next: {c}" for c in res.next_commands),
                 *(d.strip() for d in res.details)])
        except reslock.ResourceBusy as busy:
            _adm.close()
            return None, "blocked", busy.message("a task is starting right now — retry")
        try:
            name = f"web-{op}-{target}" + (f"-{rid}" if rid else "")
            log, aid = name + ".log", uuid.uuid4().hex
            if not jobresult.reserve(self._paths, log, aid, op, target,
                                     self.stack_of(target) or target, []):
                # An attempt that died before its admission reads `unsafe` and blocks too, so the text names both.
                return None, "blocked", (f"a {op} of '{target}' is already in progress — or its "
                                         "previous attempt is still open in the task banner "
                                         "(Recover or dismiss it first)")
            with jobresult.settle_on_raise(self._paths, log, aid):
                argv = [sys.executable, "-m", "lhpc", "_stack-start", target,
                        "--web-result", log, "--attempt-id", aid]
                argv += ["--radio", rid] if rid else []
                if stop_owners:
                    argv.append("--stop-owners")
                argv += ["--cascade"] if cascade and op == "restart" else []   # "Stop dependents & restart"
                argv += ["--join"] if join and op == "start" else []    # Reticulum's Connect: the start joins the node
                argv += (["--restart"] if op == "restart" else []) + (   # the hash of a confirmed plan
                    [] if plan_hash is None else ["--plan-hash", plan_hash])
                ln, pid = life.spawn_job(name, argv, str(self._paths.runtime_root))
                if not ln or not pid:
                    jobresult.terminalize(self._paths, log, aid, "failed", detail="could not start")
                    return None, "blocked", f"could not start the {op} of '{target}'"
            ident = procident.proc_identity(pid)                   # first, while the pid is fresh
            _adm.close()                                           # then release admission
            tracked, terr = self._track_or_terminate(life, ln, pid, target, op, attempt_id=aid,
                                                     ident=ident)  # then write the marker
            if tracked is not jobs.TrackOutcome.TRACKED:
                if tracked is jobs.TrackOutcome.TERMINATION_UNVERIFIED:
                    jobresult.terminalize(self._paths, log, aid, "unsafe",
                                          detail="the job could not be identity-tracked and its "
                                                 "stop is UNPROVEN — inspect processes (ps) then "
                                                 "Recover", driver_ident=ident)
                    return None, "blocked", "blocked — the job could not be tracked; Recover it first"
                jobresult.terminalize(self._paths, log, aid, "failed", detail=terr[:200])
                return None, "blocked", "blocked — the job process was terminated before it ran"
            admission, reason = self._web_admit_handshake(log, aid)
            if admission == "blocked":
                return None, "blocked", reason or "blocked"
            return log, admission, ""
        finally:
            _adm.close()

    @invalidates_snapshot
    def cap_start_logs(self) -> dict[str, str]:
        """Cap each `start-*.log` in logs/, running or not; symlinks and the `.prev.log` halves are left out. "busy" =
        another capper holds the lock, the log is unchanged. Returns {name: result}; an error is a result too."""
        out: dict[str, str] = {}
        try:
            d = self._paths.under("logs")
            entries = runtime_fs.scandir_nofollow(self._paths, d)
        except Exception as exc:
            return {"logs/": f"error: {type(exc).__name__}"}
        for name, is_link in entries:
            if (is_link or not name.startswith("start-") or not name.endswith(".log")
                    or name.endswith(".prev.log")):
                continue
            try:
                out[name] = runtime_fs.cap_start_log(self._paths, d / name)
            except Exception as exc:
                out[name] = f"error: {type(exc).__name__}"
        return out

    @invalidates_snapshot
    def cap_controller_logs(self) -> dict[str, str]:
        """Cap the controller's own logs (`updater_units.CONTROLLER_LOGS`) like a start log: their writers use O_APPEND.
        Returns {name: result}; an error is a result too."""
        from .updater_units import CONTROLLER_LOGS
        out: dict[str, str] = {}
        for name in CONTROLLER_LOGS:
            try:
                out[name] = runtime_fs.cap_start_log(self._paths, self._paths.under("logs", name))
            except Exception as exc:
                out[name] = f"error: {type(exc).__name__}"
        return out

    def prune_logs(self) -> int:
        """Delete the oldest logs over the count or byte limit, and old job launchers and result files; returns how
        many, a done job's result file not counted. Logs of active jobs, of results other than `done` and of a live
        auto-install or HMAC run stay."""
        from . import auto_install as ai_mod
        from . import jobresult
        from .paths import PathContainmentError
        from .updater_units import CONTROLLER_LOGS
        protected = {j.get("log") for j in self.active_jobs() if j.get("log")}
        # Drop old `done` results. Another result keeps its log: its banner links to it.
        try:
            import time as _t
            jobresult.prune_done(self._paths, int(_t.time()), 60)
            live = {j.get("log") for j in self.active_jobs(cleanup=False) if j.get("log")}
            for log, rec in jobresult.read_results(self._paths):
                if rec.get("state") != "done" or log in live:
                    protected.add(log)
        except Exception:
            pass
        # The step logs of a live auto-install run: its page still reads them.
        try:
            st = self.auto_install_status()
        except Exception:
            st = None
        auto_install_prefix = ""
        if st and not st.get("unsafe") and st.get("state") in ("preparing", "running"):
            try:
                auto_install_prefix = ai_mod.component_log_prefix(st["run_id"])
            except (ValueError, KeyError, TypeError):
                auto_install_prefix = ""
        # The step logs of an HMAC run that is live or ended unsafe.
        hmac_prefix = ""
        try:
            hst = self.hmac_apply_status()
        except Exception:
            hst = None
        import re as _re2
        if (hst and not hst.get("unsafe") and hst.get("phase") in ("running", "unsafe")
                and _re2.fullmatch(r"[0-9a-f]{32}", hst.get("run_id", ""))):
            # All of its step logs: the build prunes at its end, when the log of the secret step is already old.
            hmac_prefix = f"hmac-apply-{hst['run_id']}-"
        # A logs/ that is a symlink or cannot be read: no log is pruned.
        try:
            d = self._paths.under("logs")
            entries = runtime_fs.scandir_nofollow(self._paths, d)
        except (OSError, PathContainmentError, ValueError):
            return 0
        import stat as _stat
        logs = []
        for name, is_link in entries:
            if is_link or not name.endswith(".log"):
                continue
            # A registered RF log is kept and is not part of the limits.
            if not _rflog.prune_targets((name,), lambda _n: False):
                continue
            # So are the controller's own logs: their writers hold them open, `cap_controller_logs` caps them in place.
            if name in CONTROLLER_LOGS:
                continue
            f = d / name
            # Regular files only; what cannot be inspected stays.
            stt = runtime_fs.stat_leaf_nofollow(self._paths, f)
            if stt is None or not _stat.S_ISREG(stt.st_mode):
                continue
            logs.append((stt.st_mtime, name, f, stt.st_size))
        logs.sort(reverse=True)                                    # newest first
        removed, kept, total = 0, 0, 0
        for _mtime, name, f, size in logs:
            if (name in protected or (auto_install_prefix and name.startswith(auto_install_prefix))
                    or (hmac_prefix and name.startswith(hmac_prefix))):
                continue
            kept += 1
            total += size
            if kept > self.LOG_RETENTION or total > self.LOG_RETENTION_BYTES:
                try:
                    runtime_fs.unlink(self._paths, f)  # refuses a symlink
                    removed += 1
                except (OSError, PathContainmentError):
                    pass                               # it stays and is not counted
        removed += jobs.prune_ephemeral_launchers(self._paths, self.LOG_RETENTION)
        live = self._live_post_results()
        if live is not None:                 # None: not known, keep them
            removed += jobs.prune_post_results(self._paths, self.LOG_RETENTION, live)
        return removed

    def _live_post_results(self) -> frozenset | None:
        """The result files a live launch still reads: the required run's of each recorded main launch, and each
        recorded post runner's. None when the ownership records cannot be read in full: then no result file is
        pruned."""
        from pathlib import Path as _P
        try:
            life = self._lifecycle()
            valid, issues, state = life.owned_inventory()
        except Exception:
            return None
        if state == "unsafe" or issues:          # a skipped record could be a live one
            return None
        names = set()
        for rec in valid:
            if rec.get("role", "") == "" and rec.get("launch_id"):
                names.add(life.required_result_leaf({"main_launch_id": rec["launch_id"]}))
            elif rec.get("role") == "post" and rec.get("result_path"):
                names.add(_P(str(rec["result_path"])).name)
        return frozenset(names)

    def _track_or_terminate(self, life, log_name: str, pid: int, cid: str, op: str,
                            attempt_id: str = "",
                            ident: dict | None = None) -> tuple[jobs.TrackOutcome, str]:
        """Write the job marker; when that fails, try to stop the spawned session. Returns (TRACKED, ""), or TERMINATED
        (proven stopped) or TERMINATION_UNVERIFIED with a text for the operator. `ident` is the identity read right
        after the spawn."""
        # The marker and the cleanup use this one identity: a later read could find a reused pid.
        if ident is None:
            ident = procident.proc_identity(pid)
        if jobs.write_job_marker(self._paths, log_name, pid, cid, op, ident=ident, attempt_id=attempt_id):
            return jobs.TrackOutcome.TRACKED, ""
        killed = life._terminate_unobserved(pid, ident)
        if killed:
            return jobs.TrackOutcome.TERMINATED, (
                f"{op} '{cid}' started but could not be tracked; it was stopped.")
        return jobs.TrackOutcome.TERMINATION_UNVERIFIED, (
            f"{op} '{cid}' started but could not be tracked and may still be running — "
            "ORPHAN RISK; check `ps` and kill it.")

    def active_jobs(self, cleanup: bool = True, *, include_unsafe: bool = False) -> list[dict]:
        """The jobs whose own process is still alive, by pid and identity. `cleanup` removes the marker of a job that
        ended. A marker that is a symlink, not a regular file, too large or malformed is not a job; it is left in place.
        `include_unsafe`, for the update and uninstall gates: such a marker or an unreadable jobs directory is reported
        too, as {"unsafe": True, "reason"}, because it could hide a running job. It implies no cleanup."""
        import stat as _stat
        import tomllib
        d = jobs.jobs_dir(self._paths)
        if include_unsafe:
            cleanup = False                     # a gate does not change state
        try:
            entries = runtime_fs.scandir_nofollow(self._paths, d)
        except (OSError, PathContainmentError) as exc:
            return [{"unsafe": True, "reason": f"jobs directory unreadable: {exc}"}] if include_unsafe else []
        out = []
        for name, is_link in sorted(entries):
            if not name.endswith(".job"):
                continue
            if is_link:
                if include_unsafe:
                    out.append({"unsafe": True, "name": name, "reason": "job marker is a symlink"})
                continue
            f = d / name
            # Too large: a cut-off read could still parse and be trusted.
            stt = runtime_fs.stat_leaf_nofollow(self._paths, f)
            if stt is None or not _stat.S_ISREG(stt.st_mode) \
                    or stt.st_size > self._JOB_MARKER_MAX:
                if include_unsafe:
                    why = ("uninspectable" if stt is None
                           else "non-regular" if not _stat.S_ISREG(stt.st_mode) else "oversized")
                    out.append({"unsafe": True, "name": name, "reason": f"job marker {why}"})
                continue                        # left in place
            try:
                raw = tomllib.loads(runtime_fs.read_text_regular(
                    self._paths, f, max_bytes=self._JOB_MARKER_MAX))
                pid = procident.marker_pid(raw)          # ValueError unless a real pid
            except (OSError, PathContainmentError, ValueError, tomllib.TOMLDecodeError) as exc:
                if include_unsafe:
                    out.append({"unsafe": True, "name": name,
                                "reason": f"job marker malformed/unreadable: {exc}"})
                continue                        # left in place
            if procident.identity_matches(raw, pid):
                out.append({"log": raw.get("log"), "target": raw.get("target"),
                            "op": raw.get("op"), "stack": self.stack_of(raw.get("target", "")),
                            "attempt_id": raw.get("attempt_id", "")})
            elif cleanup:
                # The job has ended. A marker that cannot be removed stays.
                try:
                    runtime_fs.unlink(self._paths, f)
                except (OSError, PathContainmentError):
                    pass
        return out

    def logs(self, target: str, lines: int = 200) -> ActionResult:
        items, err = self._resolve(target)
        if err:
            return ActionResult(False, err, next_commands=["lhpc list"])
        life = self._lifecycle()
        details = []
        for _, comp in items:
            path, tail = life.logs(comp, lines)
            if not path:
                details.append(f"[{comp.id}] no log found")
                continue
            details.append(f"[{comp.id}] {path} (last {len(tail)} lines):")
            details.extend(f"  {ln}" for ln in tail)
        return ActionResult(True, f"Logs for '{target}' (last lines).", details=details,
                            next_commands=[f"lhpc status {target}"])

    def _read_job_marker(self, job: str) -> dict | None:
        """The parsed job marker of `job` (`state/jobs/<job>.job`), or None when it is missing, a symlink, too large or
        malformed. It does not prove the process: the caller checks its identity."""
        import stat as _stat
        import tomllib
        try:
            slug = validators.path_component(job, field="job log")
            f = self._paths.under("state", "jobs", slug + ".job")
        except (validators.ValidationError, PathContainmentError):
            return None
        stt = runtime_fs.stat_leaf_nofollow(self._paths, f)
        if stt is None or not _stat.S_ISREG(stt.st_mode) or stt.st_size > self._JOB_MARKER_MAX:
            return None
        try:
            return tomllib.loads(runtime_fs.read_text_regular(
                self._paths, f, max_bytes=self._JOB_MARKER_MAX))
        except (OSError, PathContainmentError, ValueError, tomllib.TOMLDecodeError):
            return None

    def log_running(self, target: str, job: str | None = None) -> bool:
        """Whether the process behind a log runs: a job's by its marker, else the run state of `target`'s main
        component."""
        if job:
            raw = self._read_job_marker(job)
            if not raw or "pid" not in raw:
                return False
            try:
                # pid and identity: the pid could be reused
                return procident.identity_matches(raw, procident.marker_pid(raw))
            except (KeyError, ValueError, TypeError):
                return False
        s = self.stack(target)
        cid = s.main_component.id if (s and s.main_component) else target
        for ss in self.build_snapshot(sources=False).stacks:     # a run state needs no git
            st = ss.components.get(cid)
            if st is not None:
                return st.run_state in UP_STATES
        return False
