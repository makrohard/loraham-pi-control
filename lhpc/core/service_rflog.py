"""ControllerService mixin: the RF-log console, its switches, clearing, records and decoding."""
from __future__ import annotations

import os

from . import commands, instances, radio_start, runtime_fs, validators
from . import meshcore_identity as _meshcore_identity
from . import meshcore_mode as _meshcore_mode
from . import rflog as _rflog
from .model import UP_STATES
from .paths import PathContainmentError
from .service_base import ActionResult
from .snapshot_memo import invalidates_snapshot


class RflogOpsMixin:

    # ---- RF logs: which files exist comes from `rflog.REGISTRY` ----

    def _rflog_path(self, job: str):
        return radio_start.rf_path(self._paths, job)

    def _rflog_lock(self, job: str):
        """An exclusive flock per RF job, held across a native roll or a Clear. Two that roll at once could both pass
        the size check, and the second would copy the truncated live file over `.1`: the history is gone. So the size is
        checked again under the lock."""
        import fcntl
        from contextlib import contextmanager

        @contextmanager
        def _held():
            fh = runtime_fs.open_lock(self._paths, self._paths.under("state", "locks", f"rflog-{job.replace('/', '-')}.lock"))
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                yield
            finally:
                fh.close()                       # releases the flock
        return _held()

    def _rflog_tail(self, p, lines: int) -> list[str]:
        """The last `lines` lines of <job>.1 + <job>, so the page is not blank right after a rollover."""
        cur = runtime_fs.tail(self._paths, p, lines)
        if len(cur) >= lines:
            return cur
        prev = runtime_fs.tail(self._paths, p.with_name(_rflog.previous(p.name)), lines - len(cur))
        return prev + cur

    def _rflog_roll_native(self, p) -> None:
        """Roll a native trace over the cap: its writer does not rotate it. About the last 5 MB go to <job>.1, and the
        live file is truncated in place, the same inode, because the writer keeps appending to it. Not a hard cap: it
        runs only when LHPC calls it."""
        st = runtime_fs.stat_leaf_nofollow(self._paths, p)
        if st is None or st.st_size <= _rflog.MAX_BYTES:
            return                               # cheap pre-check, no lock
        try:
            with self._rflog_lock(p.name):
                self._rflog_roll_native_locked(p)
        except (OSError, PathContainmentError):
            pass

    def _rflog_roll_native_locked(self, p) -> None:
        try:
            fd = runtime_fs._open_leaf(self._paths, p, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK,
                                       0o644, create_dirs=False)
        except (OSError, PathContainmentError):
            return
        try:
            runtime_fs._require_regular_fd(fd, p)
            size = os.fstat(fd).st_size
            if size <= _rflog.MAX_BYTES:
                return                           # a concurrent roll or Clear
            tail = os.pread(fd, _rflog.MAX_BYTES, max(0, size - _rflog.MAX_BYTES))
            nl = tail.find(b"\n")
            tail = tail[nl + 1:] if nl >= 0 else tail          # whole lines only
            with runtime_fs.open_log_truncate(self._paths, p.with_name(_rflog.previous(p.name))) as prev:
                prev.write(tail.decode("utf-8", "replace"))
            os.ftruncate(fd, 0)
        except (OSError, PathContainmentError):
            pass
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    @invalidates_snapshot
    def rflog_roll_native_all(self) -> None:
        """Try the roll on every native RF log (the Meshtastic trace); the other writers rotate their own. A failed roll
        waits for the next pass."""
        self._rflog_roll_natives("", Exception)

    def _rflog_roll_at_start(self, comp_id: str) -> None:
        self._rflog_roll_natives(comp_id, (OSError, PathContainmentError))

    def _rflog_roll_natives(self, comp_id: str, errors) -> None:
        """Roll each native trace of `comp_id`'s writer ("": of every one): the file without a radio and each radio's
        own."""
        for e in (e for e in _rflog.REGISTRY if e.native and comp_id in ("", e.writer)):
            for job in [j for _b, j in e.jobs] + [f"{r}/{e.job()}" for r in instances.radios_of(self.stack(e.owner), self._paths)]:
                try:
                    self._rflog_roll_native(self._rflog_path(job))
                except errors:
                    pass

    def rflog_job(self, target: str, job) -> dict | None:
        """The registry entry behind `/logs/<target>?job=<job>`: None unless `job` is a registered RF log and `target`
        is its writer. The RF viewer and Clear authorize by it, so it matches whole names, no prefixes."""
        if not job:
            return None
        rf = _rflog.by_job(str(job))
        if rf is None or rf[0].writer != target:
            return None
        e, band = rf
        return {"surface": e.surface, "owner": e.owner, "writer": e.writer, "band": band,
                "job": job, "label": f"{e.surface} {band}".strip(), "native": e.native,
                "decoder": e.decoder}

    def rflog_running(self, job: str) -> bool:
        """The badge: whether the log's writer runs (the daemon's: its socket answers), not a job marker."""
        rf = _rflog.by_job(str(job or ""))
        if rf is None:
            return False
        e, band = rf
        if e.writer == self.DAEMON_ID:
            try:
                return bool(self.daemon_view(band).reachable)
            except Exception:
                return False
        if band:                                                 # a radio's own log
            return _rflog.log_runs(self, e, band)
        for ss in self.build_snapshot(sources=False).stacks:     # a run state: no git per poll
            st = ss.components.get(e.writer)
            if st is not None:
                return st.run_state in UP_STATES
        return False

    def _rflog_entries(self) -> list:
        """The registry entries this manifest installs, in registry order."""
        return [e for e in _rflog.REGISTRY if self.stack(e.surface) is not None]

    def _rflogs_for_band(self, band: str) -> list[dict]:
        """The dashboard's RF-log links for a band: the daemon's, then one per instance launched on that band by its
        launch record (`<rid>/<file>`)."""
        out = []
        for e in self._rflog_entries():
            if e.per_radio:
                out.extend(radio_start.daemon_rf_links(self, e, band))
            elif e.instanced:
                rec = instances.recorded_bands(self, self.stack_of(e.writer) or e.surface)
                out += [{"label": f"{e.surface} {r}", "target": e.writer, "job": f"{r}/{e.job()}", "stack": self.stack_of(e.writer) or e.surface}
                        for r in sorted(rec, key=commands.rid_number) if rec[r] == band]
        return out

    def rflog_switcher(self, job: str, rid: str = "") -> dict:
        """The log page's radio row and the shown radio's RF logs (rflog.switcher)."""
        return _rflog.switcher(self, job, rid)

    def _rflog_switch_value(self, e) -> str:
        """The owner's switch over its instances: "on" or "off" when they agree, else "mixed"; "" without a radio for
        it."""
        values = {_rflog.ON if _rflog.is_on(self._resolved_param_value(
            e.owner, e.kind, e.writer, _rflog.RF_LOG_PARAM, "", inst=i)) else _rflog.OFF for i in instances.saved_insts(self, e.owner)}
        return values.pop() if len(values) == 1 else "mixed" if values else ""

    def rflog_switch(self, surface: str) -> dict | None:
        """The shown stack's switch for the log page's form: the owner, its saved value and whether a restart is pending
        for it."""
        e = _rflog.entry(surface)
        if e is None or self.stack(e.owner) is None:
            return None
        marker = self.restart_required(e.owner) or {}
        return {"owner": e.owner, "value": self._rflog_switch_value(e),
                "restart_required": _rflog.RF_LOG_PARAM in (marker.get("params") or [])}

    def rflog_logging_state(self) -> str:
        """Every installed stack's switch at once: "on" or "off" when they agree, else "mixed"; a stack without a radio
        is left out."""
        values = {self._rflog_switch_value(e) for e in self._rflog_entries()} - {""}
        return values.pop() if len(values) == 1 else "mixed" if values else ""

    def _rflog_save(self, owner: str, key: str, v: str) -> ActionResult:
        """Save the switch on every instance of `owner` through the one-key bundle path."""
        results = [(i, self.save_config_bundle(owner, values={key: v}, inst=i)) for i in instances.saved_insts(self, owner) if i is not None]
        if not results:                       # not the global file: no instance reads it
            return ActionResult(False, f"RF log not saved: no radio for '{owner}' in the hardware list",
                                data={"reason": "no-radio"})
        if all(r.ok for _i, r in results):
            return results[0][1]
        names = {ok: ", ".join(instances.key(owner, i) for i, r in results if r.ok == ok) or "none" for ok in (True, False)}
        return ActionResult(False, f"RF log not saved on every instance: saved {names[True]}; not saved {names[False]}",
                            [d for _i, r in results if not r.ok for d in (r.summary, *r.details)])

    @invalidates_snapshot
    def set_rflog_all(self, value) -> ActionResult:
        """Save the switch on every config owner the manifest installs, through the same path as `set_rflog`, so restart
        markers come with it. One detail line per owner."""
        v = str(value or "").strip().lower()
        if v not in (_rflog.ON, _rflog.OFF):
            return ActionResult(False, "RF log: the switch is 'on' or 'off'.",
                                data={"reason": "invalid-choice"})
        owners = dict.fromkeys((e.owner, e.key) for e in self._rflog_entries())
        results = [(owner, self._rflog_save(owner, key, v)) for owner, key in owners]
        ok = any(r.ok for _o, r in results) and all(r.ok or r.data.get("reason") == "no-radio" for _o, r in results)   # without a radio: skipped
        return ActionResult(ok, f"RF logging {v} on every stack." if ok
                            else "RF logging: not every stack was saved.",
                            [f"{owner}: {'saved' if r.ok else r.summary}" for owner, r in results])

    @invalidates_snapshot
    def rflog_clear_all(self) -> ActionResult:
        """Clear every registered RF log the manifest installs and the radios' own `<rid>/<file>` on disk, each through
        `rflog_clear`."""
        all_jobs, unreadable = _rflog.all_jobs(self._rflog_entries(), self._paths)
        jobs = [(b[0].writer, j) for j in all_jobs if (b := _rflog.by_job(j))]
        results = [(job, self.rflog_clear(writer, job)) for writer, job in jobs]
        missed = [f"not cleared: {u}" for u in unreadable]                 # named in the result
        ok = all(r.ok for _j, r in results) and not missed
        return ActionResult(ok, "Every RF log cleared." if ok else "Not every RF log was cleared"
                            + (f" — {'; '.join(missed)}." if missed else "."),
                            [f"{job}: {'cleared' if r.ok else r.summary}" for job, r in results] + missed)

    @invalidates_snapshot
    def set_rflog(self, stack_id: str, value) -> ActionResult:
        """Save the switch on the stack that owns it, on every instance: graywolf's page writes the kiss store."""
        e = _rflog.entry(stack_id)
        if e is None or self.stack(e.owner) is None:
            return ActionResult(False, _rflog.no_switch(stack_id, self.stack))
        v = str(value or "").strip().lower()
        if v not in (_rflog.ON, _rflog.OFF):
            return ActionResult(False, "RF log: the switch is 'on' or 'off'.")
        return self._rflog_save(e.owner, e.key, v)

    @invalidates_snapshot
    def rflog_clear(self, target: str, job) -> ActionResult:
        """Clear one registered RF log of `target`: truncate the live file in place, because its writer keeps the
        descriptor, and remove the previous segment."""
        rf = self.rflog_job(target, job)
        if rf is None:
            return ActionResult(False, "Not an RF log of this component; nothing cleared.")
        try:
            name = str(job) if _rflog.RADIO_JOB.fullmatch(str(job)) else validators.path_component(str(job), field="job log")
            if not name.endswith(".log"):
                raise validators.ValidationError("not a .log")
            p = self._rflog_path(name)
        except (validators.ValidationError, PathContainmentError) as exc:
            return ActionResult(False, f"RF log not cleared: {exc}")
        st = runtime_fs.stat_leaf_nofollow(self._paths, p)
        try:
            with self._rflog_lock(name):         # never interleaved with a native roll
                if st is not None:
                    # The anchored open refuses a symlink or non-regular leaf.
                    runtime_fs.open_log_truncate(self._paths, p).close()
                runtime_fs.unlink(self._paths, p.with_name(_rflog.previous(p.name)))
        except (OSError, PathContainmentError) as exc:
            return ActionResult(False, f"RF log not cleared: {exc}")
        return ActionResult(True, f"RF log cleared: {name}")

    # ---- records + decode: a decoder runs under its stack's own interpreter, where its libraries are. Results are
    # cached per job by record key (the raw line's hash), so a rollover does not matter; one decode runs per job at a
    # time.

    RFLOG_DECODE_TIMEOUT_S = 10.0
    RFLOG_DECODE_MAX_OUT = 1 << 20          # bytes of decoder stdout ACCEPTED per batch (checked after the run)
    RFLOG_KIND_MAX, RFLOG_PEER_MAX, RFLOG_DECODED_MAX = 40, 120, 4000   # per-field caps on what a decoder may say
    RFLOG_LRU_MAX = 2000                    # cached decoded records per job
    RFLOG_NOKEY_TTL_S = 30.0                # a `no-key` answer is kept this long before the frame is retried

    def _rflog_meshcore_mode(self, inst=None) -> str:
        """The mode the MeshCore RF log is written in: the running mode while the node runs, since a saved change before
        the restart must not switch the decoder's identity and stores under a live writer; else the saved mode."""
        node = self._component_index().get(_meshcore_mode.NODE_ID)
        if (instances.instance_runs(self, node[1], inst, inst.band) if inst is not None and node
                else self.stack_running(_meshcore_mode.STACK_ID)):
            return _meshcore_mode.normalize(self.meshcore_running_mode(inst))
        return _meshcore_mode.normalize(self.meshcore_mode(inst))

    def rflog_records(self, target: str, job, lines: int = 300) -> tuple:
        """(path, records): the log's tail as parsed records."""
        path, raw = self.log_tail(target, lines, job=job)
        return path, _rflog.parse_lines(raw)

    def _rflog_decoder_argv(self, e, rid: str = "") -> tuple:
        """(argv, error): the decoder script under the stack's interpreter, or the reason there is none."""
        try:
            return self._rflog_decoder_argv_inner(e, rid)
        except PathContainmentError as exc:
            return (), f"{e.surface}: a store path is refused ({exc})"

    def _rflog_decoder_argv_inner(self, e, rid: str = "") -> tuple:
        from pathlib import Path as _P
        script = _P(__file__).resolve().parent.parent / "data" / "rfdecode" / f"decode_{e.decoder}.py"
        if e.decoder == "meshtastic":
            from . import meshtastic_tool
            # The venv's `bin/python` is a symlink to the system interpreter, so the path is only joined: `under()`
            # would refuse it.
            py = self._paths.runtime_root.joinpath(*meshtastic_tool.MANAGED_CLI_REL[:-1], "python")
            extra = _rflog.meshtastic_decode_args(self, rid)
        elif e.decoder == "meshcore":
            comp = self.stack(e.owner).component(e.writer) if self.stack(e.owner) else None
            if comp is None or comp.source is None:
                return (), "meshcore is not installed — nothing to decode with"
            py = self._paths.resolve_source(comp.source.path) / ".venv" / "bin" / "python"
            extra = _rflog.meshcore_decode_args(self, e.owner, rid)
        elif e.decoder == "reticulum":
            # LXMF's venv (RNS + LXMF: the message summary) when it is built, else the RNS venv.
            stack = self.stack(e.owner)
            pys = []
            for cid in ("lxmd", e.writer):
                comp = stack.component(cid) if stack else None
                if comp is not None and comp.source is not None:
                    pys.append(self._paths.resolve_source(comp.source.path) / ".venv" / "bin" / "python")
            if not pys:
                return (), "reticulum is not installed — nothing to decode with"
            py = next((p for p in pys if p.is_file()), pys[-1])
            # `--config` is RNS's configdir; the decoder reads its `config` file.
            extra = ["--config", str(self._paths.under("state", "reticulum")),
                     "--meshchat", str(self._paths.under("state", "meshchat")),
                     *(["--interface", f"LoRa {rid}"] if rid else [])]        # the file's own radio
            # RNode framing is undone with the LoRa driver's own module. It is built into the RNS venv, not LXMF's, so
            # the decoder imports it from the driver's source checkout.
            drv = next((c for c in (stack.components if stack else ())
                        if c.source is not None and c.source.path.endswith("loraham-rns-interface")), None)
            if drv is not None and self._paths.resolve_source(drv.source.path).is_dir():
                extra += ["--driver", str(self._paths.resolve_source(drv.source.path))]
        else:
            return (), f"no decoder for {e.surface}"
        if not py.is_file():
            return (), f"{e.surface} is not built — nothing to decode with ({py})"
        if missing := self._rflog_identity_missing(e, extra, rid):     # after "not built": the decoder exists, its key not
            return (), missing
        return (str(py), str(script), *extra), ""

    @staticmethod
    def _rflog_identity_missing(e, extra: list, rid: str) -> str:
        """The note for a missing identity file, "" when it is there or none is needed: MeshCore's repeater key in
        repeater mode, else the Companion's (decode_meshcore.make_decoder); Meshtastic's channels.proto
        (decode_meshtastic._load_channels). A file that is there but unreadable stays the decoder's own error."""
        from pathlib import Path as _P
        args = dict(zip(extra[::2], extra[1::2], strict=True))
        if e.decoder == "meshcore":
            need = _P(args["--secrets"]) / (_meshcore_identity.REPEATER_IDENTITY_FILENAME if args["--mode"] == "repeater"
                                            else _meshcore_identity.IDENTITY_FILENAME)
        elif e.decoder == "meshtastic":
            need = _P(args["--prefs"]) / "channels.proto"
        else:
            return ""
        if need.exists():
            return ""
        return (f"no identity yet for {rid}: {e.surface} has not started on this radio" if rid
                else "no identity yet for this log (no radio)") + "; the frames show undecoded"

    def _rflog_lru(self, job: str):
        from collections import OrderedDict
        store = self.__dict__.setdefault("_rflog_lru_by_job", {})
        return store.setdefault(job, OrderedDict())

    def _rflog_flight(self, job: str):
        import threading
        store = self.__dict__.setdefault("_rflog_flight_by_job", {})
        return store.setdefault(job, threading.Lock())

    def rflog_decode(self, target: str, job, records: list) -> dict:
        """Decode `records` with the job's decoder: {"records": [... with status/kind/peer/decoded ...], "error": ""}.
        `error` names a failure of the whole batch, such as a timeout; a frame whose key the store lacks is a per-record
        `no-key`. Cached per job by record key; a `no-key` answer expires after RFLOG_NOKEY_TTL_S, so a key that appears
        later is picked up."""
        rf = _rflog.by_job(str(job or ""))
        if rf is None or rf[0].writer != target or not rf[0].decoder:
            return {"records": records, "error": "not a decodable RF log"}
        e = rf[0]
        import time as _time
        # One lock from "what is missing" to "cache updated": two polls at once would both see the same misses and run
        # the decoder twice.
        with self._rflog_flight(str(job)):
            lru = self._rflog_lru(str(job))
            # The meshcore cache is only valid for the mode the log is written in.
            if e.decoder == "meshcore":                   # the job's radio (`<rid>/<file>`)
                _jr = str(job).partition("/")[0] if "/" in str(job) else ""
                mode = self._rflog_meshcore_mode(instances.copy_of(self, _meshcore_mode.STACK_ID, _jr)[0] if _jr else None)
                if lru.get("__mode__") not in (None, mode):
                    lru.clear()
                lru["__mode__"] = mode
            now = _time.monotonic()
            out = []
            misses = []
            for i, r in enumerate(records):
                hit = lru.get(r["key"])
                if hit is not None and (hit.get("status") != "no-key"
                                        or now - hit.get("_at", 0) < self.RFLOG_NOKEY_TTL_S):
                    out.append({**r, **{k: v for k, v in hit.items() if k != "_at"}})
                else:
                    # A split packet (RNode framing) is two records, and the decoder needs both in one batch: a cached
                    # "fragment" right before a miss goes back in with it.
                    if i and out[i - 1] is not None and out[i - 1].get("kind") == "fragment":
                        out[i - 1] = None
                        misses.append(records[i - 1])
                    out.append(None)
                    misses.append(r)
            error = ""
            decoded = {}
            if misses:
                argv, error = self._rflog_decoder_argv(e, rf[1])
                if not error:
                    decoded, error = self._rflog_run(argv, misses)
            for i, r in enumerate(records):
                if out[i] is None:
                    d = decoded.get(r["key"])
                    if d is None:
                        out[i] = {**r, "status": "", "kind": "", "peer": "", "decoded": ""}
                    else:
                        out[i] = {**r, **d}
                        # `no-key` is kept briefly, so an unchanged failure is not decoded again on every poll.
                        lru[r["key"]] = {**d, "_at": now} if d.get("status") == "no-key" else d
                        lru.move_to_end(r["key"])
            while len(lru) - ("__mode__" in lru) > self.RFLOG_LRU_MAX:     # the marker is not a record
                k = next(iter(lru))
                if k == "__mode__":
                    lru.move_to_end(k)
                    k = next(iter(lru))
                lru.pop(k, None)
        return {"records": out, "error": error}

    def _rflog_run(self, argv, misses) -> tuple:
        """One decoder subprocess over `misses`: N lines in, N JSON lines out in order with the same keys; anything else
        rejects the whole batch. RFLOG_DECODE_MAX_OUT caps the output accepted, not the child's memory; the timeout
        bounds the child. Of stderr only the first line of an exit 3 is reported, no traceback."""
        import json as _json
        import subprocess
        payload = "".join(_json.dumps({"key": r["key"], "raw": r["raw"]}) + "\n" for r in misses)
        try:
            proc = subprocess.run(list(argv), input=payload.encode("utf-8", "surrogateescape"),
                                  capture_output=True, timeout=self.RFLOG_DECODE_TIMEOUT_S,
                                  check=False, cwd=str(self._paths.runtime_root))
        except subprocess.TimeoutExpired:
            return {}, "decoder timed out"
        except OSError as exc:
            return {}, f"decoder could not start: {exc.strerror or exc}"
        err = proc.stderr[:4096].decode("utf-8", "replace")
        if proc.returncode == 3:
            first = err.strip().splitlines()[0] if err.strip() else "decoder refused"
            return {}, first[:200]
        if proc.returncode != 0:
            return {}, f"decoder failed (exit {proc.returncode})"
        if len(proc.stdout) > self.RFLOG_DECODE_MAX_OUT:
            return {}, "decoder output too large"
        lines = proc.stdout.decode("utf-8", "replace").splitlines()
        if len(lines) != len(misses):
            return {}, f"decoder protocol violation ({len(lines)} results for {len(misses)} records)"
        result = {}
        for r, ln in zip(misses, lines, strict=True):
            try:
                obj = _json.loads(ln)
            except ValueError:
                return {}, "decoder protocol violation (not JSON)"
            if not isinstance(obj, dict) or obj.get("key") != r["key"]:
                return {}, "decoder protocol violation (key mismatch)"
            status = str(obj.get("status", ""))
            if status not in ("ok", "no-key", "undecryptable", "malformed"):
                return {}, "decoder protocol violation (status)"
            result[r["key"]] = {"status": status,
                                "kind": str(obj.get("kind", ""))[:self.RFLOG_KIND_MAX],
                                "peer": str(obj.get("peer", ""))[:self.RFLOG_PEER_MAX],
                                "decoded": str(obj.get("decoded", ""))[:self.RFLOG_DECODED_MAX]}
        return result, ""

    def rflog_tail(self, surface: str, rid: str = "", lines: int = 300) -> tuple:
        """CLI: (path, lines) of a surface's RF log, with `rid` the radio's own; a ValueError when there is none
        (rflog.resolve_job)."""
        e, job = _rflog.resolve_job(surface, rid)
        return self.log_tail(e.writer, lines, job=job)
