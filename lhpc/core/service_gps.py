"""ControllerService mixin: GPS settings, the GPS monitor, and the GPS plan (who owns and who consumes a position)."""
from __future__ import annotations

import time
from pathlib import Path
from typing import ClassVar

from . import commands, gps, instances, procident, runtime_fs
from . import meshcore_mode as _meshcore_mode
from .config import ConfigError, _is_loopback_host
from .gps import USE_GPS_PARAM
from .model import UP_STATES, ComponentKind, RunState
from .paths import PathContainmentError
from .service_base import ActionResult
from .snapshot_memo import invalidates_snapshot


class GpsOpsMixin:

    def _gps_config_values(self, target: str, inst) -> dict:
        """The `{gps_*}` values for a stack's generated config, from the global plan: a stack does not choose its own
        source.

        `{gps_device}`: MeshCore gets the bridge's PTY when it needs a feed (not under `fixed`). Under `nmea` the others
        get the real device, so that meshtasticd finds a chip and does not sweep baud rates. Under `gpsd` Meshtastic
        gets the bridge's PTY (2.7 has no gpsd client, 2.8 prefers `{gpsd_host}`). Else it is empty."""
        from .gps import CONSUMER_MESHCORE, CONSUMER_MESHTASTIC, bridge_endpoint_path
        # The stack's plan, not the global one: with its switch off no device is rendered.
        plan = self.gps_plan(target, inst)
        owner = self.gps_owner_stack(target)
        device = ""
        if plan.enabled:
            if owner == CONSUMER_MESHCORE:
                # Not the receiver itself: the bridge reads that, and a second reader would disturb it. Empty for
                # `fixed`, which needs no feed.
                device = (bridge_endpoint_path(self._paths.runtime_root, CONSUMER_MESHCORE, commands.own_rid(inst))
                          if plan.needs_bridge(CONSUMER_MESHCORE) else "")
            elif plan.source == "nmea":
                device = plan.device
            elif owner == CONSUMER_MESHTASTIC and plan.needs_bridge(CONSUMER_MESHTASTIC):
                device = bridge_endpoint_path(self._paths.runtime_root, CONSUMER_MESHTASTIC, commands.own_rid(inst))
        # Loopback only: the firmware's gpsd connect blocks the node's main loop, and only there a dead gpsd refuses at once.
        node_gpsd = plan.source == "gpsd" and _is_loopback_host(plan.host)
        return {
            "{gps_source}": plan.source,
            "{gps_host}": plan.host or "127.0.0.1",
            "{gps_port}": str(plan.port or 2947),
            "{gpsd_host}": plan.host if node_gpsd else "",
            "{gpsd_port}": str(plan.port or 2947) if node_gpsd else "",
            "{gps_device}": device,
            "{gps_nmea_device}": plan.device,
            "{gps_baud}": str(plan.nmea_baud or 9600),
            "{gps_lat}": plan.fixed_lat,
            "{gps_lon}": plan.fixed_lon,
            "{gps_alt}": plan.fixed_alt,
        }

    # Per-stack position keys that `[gps]` supersedes (reported when still saved on disk).
    _LEGACY_GPS_KEYS: ClassVar[tuple] = (
        "location_source", "gpsd_host", "gpsd_port", "nmea_device", "nmea_baud",
        "fixed_lat", "fixed_lon", "fixed_alt")

    def legacy_gps_values(self) -> dict:
        """Old per-stack position values still saved on disk: {stack: [keys]}. `[gps]` decides the position, so they
        have no effect and are reported. A config that cannot be read is reported too."""
        found = {}
        for sid in ("reticulum",):
            try:
                cfg = self._stack_config_cached(sid)
            except (ConfigError, OSError) as exc:
                # Reported, not raised: the status and the console read this.
                found[sid] = [f"unreadable stack config: {exc}"]
            else:
                keys = sorted(k for k in self._LEGACY_GPS_KEYS
                              if f"file_{k}" in cfg or k in cfg)
                if keys:
                    found[sid] = keys
        return found

    # UNKNOWN blocks a GPS change too: a probe that could not answer reads so.
    _GPS_LIVE_STATES: ClassVar[tuple] = (*UP_STATES, RunState.UNKNOWN)

    def gps_liveness_blockers(self, stack_ids, snap=None, require_enabled: bool = False) -> list:
        """The components that must stop before a GPS setting changes: the position consumers and the feeds of
        `stack_ids` that run or are unknown, by the caller's `snap` or a fresh snapshot. A feed can run on its own and
        hold the receiver while its stack reads as stopped. With `require_enabled` a running stack whose switch is off
        does not count. A snapshot that cannot be built blocks."""
        watch = self._gps_consumer_ids() | self._all_gps_feed_ids()
        if not _meshcore_mode.running_reads_position(self):
            watch = watch - {_meshcore_mode.NODE_ID}     # no running MeshCore instance reads a position
        wanted = {s for s in stack_ids if s}
        if require_enabled:
            # With its switch off a running stack takes nothing from the global source. An unknown running set counts.
            wanted = {s for s in wanted if (ri := instances.running_insts(self, s)) is None or any(self.gps_enabled_for(s, i) for i in ri)}
        try:
            snap = snap if snap is not None else self.build_snapshot(fresh=True)
        except Exception:
            return sorted(f"{sid} (state unknown)" for sid in wanted)
        live = []
        for ss in snap.stacks:
            if getattr(ss.stack, "id", "") not in wanted:
                continue
            for cid, st in ss.components.items():
                if cid in watch and getattr(st, "run_state", None) in self._GPS_LIVE_STATES:
                    live.append(f"{cid} (state unknown)"
                                if st.run_state is RunState.UNKNOWN else cid)
        return sorted(set(live))

    def _gps_fresh_snapshot(self):
        """A fresh snapshot, or None when it cannot be built."""
        try:
            return self.build_snapshot(fresh=True)
        except Exception:
            return None

    def gps_consumers_running(self, snap=None) -> list:
        """The components that must stop before the global position source changes: their claims and their rendered
        config come from the current one."""
        return self.gps_liveness_blockers(
            tuple(sorted(self._gps_stacks())), snap=snap,
            require_enabled=True)

    def gps_settings(self) -> dict:
        """The global GPS view for the CLI and the console."""
        from .gps import plan_from_config
        cfg = self.config()
        g = cfg.gps
        plan = plan_from_config(cfg)
        return {"source": g.source, "host": g.host, "port": g.port, "device": g.device,
                "nmea_baud": g.nmea_baud, "fixed_lat": g.fixed_lat, "fixed_lon": g.fixed_lon,
                "fixed_alt": g.fixed_alt, "valid": g.valid, "reason": g.reason,
                "local_gpsd": g.local_gpsd, "claims_serial": g.claims_local_serial,
                "device_key": plan.device_key, "plan_reason": plan.reason,
                # What `auto` is right now ("gpsd" or "off"); else the source, or "off" when it does not resolve.
                "resolved_source": plan.source,
                # False when the source does not resolve, as with an `nmea` device that is missing or is no character
                # device: `resolved_source` then reads "off".
                "plan_valid": plan.valid}

    def gps_view(self) -> dict:
        """The console's view of the position source: `gps_settings()`, the choices and what uses it now."""
        from .config import GPS_BAUDS, GPS_SOURCES
        labels = {"off": "Off — no position",
                  "auto": "Auto — use gpsd if one runs on this box (default)",
                  "gpsd": "gpsd (USB / HAT / network GPS server)",
                  "nmea": "Direct NMEA device (not shared with gpsd)",
                  "fixed": "Fixed position (station does not move)"}
        v = self.gps_settings()
        v["sources"] = [(s, labels.get(s, s)) for s in GPS_SOURCES]
        v["bauds"] = list(GPS_BAUDS)
        # The display names for the card.
        v["consumers"] = [s.name for s in self.stacks() if s.id in self._gps_stacks()]
        # The memoized snapshot is enough for the display: a fresh one per page render costs a second full assessment. A
        # change of the source takes a fresh one (`set_gps`).
        v["running"] = self.gps_consumers_running(snap=self._snapshot_or_none())
        v["legacy"] = self.legacy_gps_values()
        return v

    # ---- GPS Monitor ------------------------------------------------------------------------
    # docs/gps.md, "Monitor". For a gpsd source gpsd's own JSON, for `fixed` the configured values. For a direct
    # receiver the owning feed's monitor socket, "held" when the device is not proven free, else one bounded sample
    # under the lifecycle's claim.

    _MONITOR_HOLD_BUDGET_S = 4.5       # the whole hold must fit under the lifecycle's 5 s wait
    _MONITOR_SAMPLE_S = 2.5
    _MONITOR_FEED_BUDGET_S = 1.0

    def gps_monitor(self, state_only: bool = False) -> dict:
        """The Monitor snapshot for the console and `lhpc gps --monitor`; a failed read is its state `unavailable`. The
        shapes: `gps.gpsd_snapshot` and `gps.NmeaSnapshot`. With
        `state_only` (`system_box.gnss`) only state and label count: a shorter gpsd read, and a direct receiver is left closed."""
        from . import gps as _gps
        v = self.gps_settings()
        out = {"source": v["source"], "resolved_source": v["source"], "available": False,
               "state": "off", "label": "", "note": "", "error": "", "nmea_ok": False,
               "devices": [], "device": None, "mode": None, "lat": None, "lon": None,
               "alt": None, "alt_kind": None, "time": None, "time_has_date": False,
               "sats_used": None, "sats_seen": None, "satellites": [], "nmea": []}
        try:
            if not v["valid"]:
                out.update(state="off", error=v["reason"])
            elif v["source"] == "off":
                out.update(state="off")
            elif v["source"] == "fixed":
                out.update(state="fixed", available=True, resolved_source="fixed")
                for k, src in (("lat", "fixed_lat"), ("lon", "fixed_lon"), ("alt", "fixed_alt")):
                    raw = str(v.get(src) or "").strip()
                    try:
                        out[k] = float(raw) if raw else None
                    except ValueError:
                        out[k] = None
                out["alt_kind"] = "msl" if out["alt"] is not None else None
            elif v["source"] == "auto" and not _gps.local_gpsd_listening():
                # Probed now: the verdict in the loaded config stays as it is (`refresh_gps_auto` renews that).
                out.update(state="auto-off", resolved_source="off")
            elif v["source"] in ("auto", "gpsd"):
                host, port = ((_gps.AUTO_GPSD_HOST, _gps.AUTO_GPSD_PORT) if v["source"] == "auto"
                              else (v["host"], int(v["port"])))
                out.update(resolved_source="gpsd", available=True)
                snap = _gps.gpsd_snapshot(host, port, state_only=state_only)
                out.update({k: snap[k] for k in ("state", "devices", "device", "mode", "lat",
                                                  "lon", "alt", "alt_kind", "time", "time_age",
                                                  "time_has_date", "sats_used", "sats_seen",
                                                  "satellites", "nmea_ok", "note", "error")})
                if not snap["ok"]:
                    out.update(state="unavailable", nmea_ok=False)
            elif v["source"] == "nmea":
                out.update(resolved_source="nmea", available=True)
                out.update(self._gps_feed_state() if state_only else self._gps_monitor_nmea())
        except Exception as exc:
            out.update(state="unavailable", error=f"monitor failed ({type(exc).__name__})")
        out["label"] = _gps.monitor_label(out["state"])
        return out

    def _gps_feed_state(self) -> dict:
        """The state a running feed reports for the direct receiver, "" without one."""
        from . import gps as _gps
        consumers = sorted({_gps.consumer_for_component(c) for c in self._all_gps_feed_ids()})
        got = next((g for c in consumers for d in _gps.feed_state_dirs(self._paths, c)
                    if (g := self._gps_feed_monitor(c, str(d))) is not None), None)
        return {"state": (got.get("state") or "no-data") if got else ""}

    def gps_nmea(self) -> list[str]:
        """gpsd's NMEA output for a gpsd source, bounded; [] for another source and on an error. A direct receiver is
        not opened here: its sample is in `gps_monitor()`."""
        from . import gps as _gps
        v = self.gps_settings()
        try:
            if v["source"] == "gpsd" and v["valid"]:
                return _gps.gpsd_nmea_window(v["host"], int(v["port"]))
            if v["source"] == "auto" and v["valid"] and _gps.local_gpsd_listening():
                return _gps.gpsd_nmea_window(_gps.AUTO_GPSD_HOST, _gps.AUTO_GPSD_PORT)
        except Exception:
            return []
        return []

    # -- direct NMEA: holders, the feed socket, the one sample ------------------------------

    def _gps_positively_disabled(self, stack_id: str) -> bool:
        """Whether the stack's `use_gps` reads as off. An unreadable config is not off: `gps_enabled_for` answers False
        there, which would drop a reader that holds the device."""
        try:
            cfg = self._stack_config_cached(stack_id, "", instances.store_inst(self, stack_id))   # its instance's
        except Exception:
            return False
        return str(cfg.get("use_gps", "")).strip().lower() == "off"

    def _gps_monitor_holders(self, snap=None) -> list[dict]:
        """What can hold the direct receiver now: the GPS consumers and feeds that run or are unknown, without the
        running consumers whose switch is off. Each: {"cid", "stack", "kind": "feed"|"native", "unknown",
        "consumer"}."""
        from .gps import consumer_for_component
        live = self.gps_liveness_blockers(tuple(sorted(self._gps_stacks())), snap=snap,
                                          require_enabled=False)
        feeds = self._all_gps_feed_ids()
        out = []
        for entry in live:
            cid = entry.split(" ", 1)[0]
            unknown = "(state unknown)" in entry
            sid = self._owner_stack_id(cid) or cid
            kind = "feed" if cid in feeds else "native"
            if kind == "native" and not unknown and self._gps_positively_disabled(sid):
                continue
            out.append({"cid": cid, "stack": sid, "kind": kind, "unknown": unknown,
                        "consumer": consumer_for_component(cid) if kind == "feed" else ""})
        return out

    def _gps_runtime_holders(self, deadline: float) -> list[dict] | None:
        """`_gps_monitor_holders` for the check under the receiver's claim: the same components, judged by their
        processes and units and not by a snapshot, whose source probes can outlive `deadline`. A component whose units
        give no answer counts as a holder. None when the time is over or the check fails: the caller takes that as
        held."""
        from .gps import consumer_for_component
        from .probes.process import probe_process
        from .probes.systemd import _TIMEOUT_S as _UNIT_PROBE_S
        from .probes.systemd import UnitState, probe_unit
        try:
            watch = self._gps_consumer_ids() | self._all_gps_feed_ids()
            if not _meshcore_mode.running_reads_position(self):
                watch = watch - {_meshcore_mode.NODE_ID}
            feeds = self._all_gps_feed_ids()
            index = self._component_index()
            out = []
            for cid in sorted(watch):
                if time.monotonic() >= deadline:
                    return None
                hit = index.get(cid)
                if hit is None:
                    continue
                sid, comp = hit[0].id, hit[1]
                if comp.kind in (ComponentKind.LIBRARY, ComponentKind.FIRMWARE) or (
                        comp.kind == ComponentKind.ONESHOT and not comp.interactive):
                    continue
                states = []
                for u in comp.units:
                    # A unit probe can take its whole timeout, so none is started that could end past the deadline.
                    if time.monotonic() + _UNIT_PROBE_S > deadline:
                        return None
                    states.append(probe_unit(self._system, u.name, u.scope).state)
                matched = comp.process is not None and probe_process(self._system, comp.process).matched
                live = matched or any(st is UnitState.ACTIVE for st in states)
                unknown = (not live and bool(states)
                           and all(st in (UnitState.UNAVAILABLE, UnitState.TIMEOUT) for st in states))
                if not live and not unknown:
                    continue
                kind = "feed" if cid in feeds else "native"
                if kind == "native" and not unknown and self._gps_positively_disabled(sid):
                    continue
                out.append({"cid": cid, "stack": sid, "kind": kind, "unknown": unknown,
                            "consumer": consumer_for_component(cid) if kind == "feed" else ""})
            return out
        except Exception:
            return None

    def _gps_feed_monitor(self, consumer: str, state_dir: str = "") -> dict | None:
        """The monitor snapshot of the feed in `state_dir` (one per instance), or None without live evidence: a stale
        marker, a dead pid or no answer on its socket."""
        import json
        import os as _os
        import socket as _socket
        from pathlib import Path

        from . import runtime_fs
        from .gps import bridge_state_dir, marker_is_fresh, marker_owner_pid
        state_dir = state_dir or bridge_state_dir(self._paths.runtime_root, consumer)
        try:
            marker = json.loads(runtime_fs.read_text(self._paths, Path(state_dir) / "readiness.json"))
        except Exception:
            return None
        if not isinstance(marker, dict) or not marker_is_fresh(marker, time.time()):
            return None
        pid = marker_owner_pid(marker)
        if pid is None:
            return None
        try:
            _os.kill(pid, 0)
        except OSError:
            return None
        deadline = time.monotonic() + self._MONITOR_FEED_BUDGET_S
        try:
            with _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM) as sock:
                sock.settimeout(self._MONITOR_FEED_BUDGET_S)
                sock.connect(_os.path.join(state_dir, "monitor.sock"))
                buf = b""
                while b"\n" not in buf and len(buf) < 65536 and time.monotonic() < deadline:
                    chunk = sock.recv(8192)
                    if not chunk:
                        break
                    buf += chunk
            line = buf.split(b"\n", 1)[0]
            got = json.loads(line) if line else None
            return got if isinstance(got, dict) and got.get("ok") else None
        except Exception:
            return None

    def _gps_monitor_nmea(self) -> dict:
        """The Monitor's fields for a direct receiver (docs/gps.md, "Monitor")."""
        from . import gps as _gps
        cfg = self.config()
        plan = _gps.plan_from_config(cfg)
        if not plan.valid or plan.source != "nmea" or not plan.device:
            return {"state": "unavailable", "error": plan.reason or "direct source not resolvable"}
        held = {"state": "held", "device": plan.device, "nmea_ok": False}
        holders = self._gps_monitor_holders()
        feeds = [h for h in holders if h["kind"] == "feed"]
        natives = [h for h in holders if h["kind"] == "native"]
        if feeds:
            h = feeds[0]
            got = None if h["unknown"] else next((g for d in _gps.feed_state_dirs(self._paths, h["consumer"])
                                                  if (g := self._gps_feed_monitor(h["consumer"], str(d))) is not None), None)
            if got is None:
                held["note"] = f"feed running ({h['cid']}); monitor unavailable"
                return held
            res = {k: got.get(k) for k in ("state", "mode", "lat", "lon", "alt", "alt_kind", "time", "time_age",
                                            "time_has_date", "sats_used", "sats_seen",
                                            "satellites", "nmea")}
            res.update(device=plan.device, nmea_ok=True,
                       note=f"via the {h['stack']} GPS feed",
                       feed_state=got.get("state"))
            res["state"] = got.get("state") or "no-data"
            return res
        if natives:
            names = ", ".join(sorted({h["stack"] for h in natives}))
            held["note"] = (f"device {plan.device} is read by {names} directly; nothing else can "
                            "read a serial port at the same time")
            return held
        return self._gps_direct_sample(plan)

    def _gps_direct_sample(self, plan) -> dict:
        """One bounded read of an idle receiver, in this order: gpsd must not own the device; the lifecycle's own
        `claim.gps.<key>` lock, without waiting for it; a new check for holders under it; the read. The hold has one
        deadline, shorter than the lifecycle's wait for the lock."""
        from . import gps as _gps
        from . import reslock
        held = {"state": "held", "device": plan.device, "nmea_ok": False}
        deadline = time.monotonic() + self._MONITOR_HOLD_BUDGET_S
        owned, detail = _gps.local_gpsd_owns(plan.device, timeout=1.0)
        if owned is not False:
            held["note"] = ("cannot establish that the device is free" +
                            (f" ({detail})" if detail else "") +
                            " — use the gpsd source to monitor a receiver gpsd owns")
            return held
        key = f"claim.gps.{plan.device_key}"
        try:
            with reslock.operation_lock(self._paths, key, self.GPS_MONITOR_OP, "gps"):
                # Again under the claim, as a start can have begun since the first check. Not by a snapshot: its source
                # probes (git) would run while a starting stack waits for this claim.
                holders = self._gps_runtime_holders(deadline)
                if holders is None or time.monotonic() >= deadline:
                    held["note"] = "monitor budget exhausted before the device could be read"
                    return held
                if holders:
                    held["note"] = "a GPS consumer started while the monitor was checking"
                    return held
                remaining = min(self._MONITOR_SAMPLE_S, deadline - time.monotonic())
                if remaining <= 0.2:
                    held["note"] = "monitor budget exhausted before the device could be read"
                    return held
                return self._gps_read_device(plan, remaining)
        except reslock.ResourceBusy as busy:
            who = busy.holder.get("operation", "") if isinstance(busy.holder, dict) else ""
            held["note"] = "device claimed by " + (who or "another operation")
            return held

    def _gps_read_device(self, plan, budget: float) -> dict:
        """The read itself, with the open flags and the identity check of the pump. It configures the port and sends the
        receiver no command."""
        import os as _os
        import stat as _stat

        from . import gps as _gps
        from .gps_bridge import _configure_port
        snap = _gps.NmeaSnapshot()
        fd = -1
        try:
            fd = _os.open(plan.device, _os.O_RDONLY | _os.O_NOCTTY | _os.O_NONBLOCK)
            st = _os.fstat(fd)
            if not _stat.S_ISCHR(st.st_mode):
                return {"state": "unavailable", "error": "not a character device"}
            if plan.device_key and \
                    f"serial.dev.{_os.major(st.st_rdev)}:{_os.minor(st.st_rdev)}" != plan.device_key:
                return {"state": "unavailable",
                        "error": "device now resolves to a different receiver than the one claimed"}
            _configure_port(fd, plan.nmea_baud)
            end = time.monotonic() + budget
            buf = b""
            raw = 0
            while time.monotonic() < end:
                try:
                    chunk = _os.read(fd, 4096)
                except BlockingIOError:
                    time.sleep(0.05)
                    continue
                if not chunk:
                    break
                raw += len(chunk)
                buf += chunk
                lines = buf.split(b"\n")
                buf = lines.pop() if len(lines[-1]) <= 4096 else b""
                for line in lines:
                    if line.startswith(b"$"):
                        snap.feed(line)
        except OSError as exc:
            return {"state": "unavailable", "error": f"device unreadable ({type(exc).__name__})"}
        finally:
            if fd >= 0:
                try:
                    _os.close(fd)
                except OSError:
                    pass
        got = snap.snapshot()
        got.update(device=plan.device, nmea_ok=True, note="one sample of the idle receiver")
        if got["state"] == "no-data":
            got["note"] = ("data but no NMEA sentences — receiver in binary mode? (a u-blox left in "
                           "UBX mode by gpsd does this)" if raw > 0 and snap.sentences == 0
                           else "no data from the device in the sampling window")
        return got

    @invalidates_snapshot
    def set_gps(self, **fields) -> ActionResult:
        """Set the global position source (`[gps]` in local.toml), or show it without fields. A stack only turns GPS on
        or off."""
        from . import config as _config
        from .gps import local_gpsd_owns
        if not fields:
            v = self.gps_settings()
            det = [f"  source:  {v['source']}"]
            if v["source"] == "auto":
                det.append("  auto:    using gpsd on localhost:2947  (found running)"
                           if v["resolved_source"] == "gpsd" else
                           "  auto:    no gpsd on this box — running without position")
            if v["source"] == "gpsd":
                det.append(f"  gpsd:    {v['host']}:{v['port']}"
                           + ("  (local)" if v["local_gpsd"] else "  (remote)"))
            if v["source"] == "nmea":
                det.append(f"  device:  {v['device']} @ {v['nmea_baud']} baud")
            if v["source"] == "fixed":
                det.append("  fixed position configured")     # never echo coordinates
                if "graywolf" in self._gps_stacks():
                    # graywolf's API takes serial, gpsd or none, so under `fixed` its GPS is off while its switch reads
                    # on. That is no refusal, as graywolf would then not start with the default switch, so the note says
                    # it.
                    det.append("  note: graywolf has no fixed GPS mode — it runs with GPS off "
                               "under this source; a fixed station's coordinates belong to "
                               "its beacons (set them in graywolf's web UI)")
            if not v["valid"]:
                det.append(f"  INVALID: {v['reason']} — position is DISABLED")
            elif not v.get("plan_valid", True):
                det.append(f"  UNUSABLE: {v['plan_reason']} — no stack can start with GPS on")
            for sid, keys in self.legacy_gps_values().items():
                det.append(f"  note: {sid} still has old per-stack position values on disk "
                           f"({', '.join(keys)}) — IGNORED; this setting is authoritative")
            det.append("  choose with: lhpc gps --source <" + "|".join(_config.GPS_SOURCES) + ">")
            return ActionResult(True, f"position source: {v['source']}", details=det)

        # Checked under the config lock: a start that completes before it would keep claims and a config from the old
        # source.
        blocked: list = []

        def _recheck() -> str:
            # One fresh snapshot for every component, taken under the lock.
            blocked[:] = self.gps_consumers_running(snap=self._gps_fresh_snapshot())
            if not blocked:
                return ""
            return ("in use by: " + ", ".join(blocked))

        try:
            _config.save_gps(self._paths, recheck=_recheck, **fields)
        except _config.ConfigError as exc:
            if blocked:
                # A blocker is a component, "<id> (state unknown)" too, or its stack: each stack is stopped once.
                sids = dict.fromkeys(self.stack_of(b.partition(" ")[0]) or "" for b in blocked)
                return ActionResult(
                    False, "cannot change the position source while it is in use by: " + ", ".join(blocked),
                    details=["  a running stack holds claims and a config derived from the "
                             "CURRENT source",
                             *(f"  stop it first:  lhpc stack stop {k}" for sid in sids for k in instances.stop_keys(self, sid))])
            return ActionResult(False, f"could not save GPS settings: {exc}")
        except OSError as exc:
            return ActionResult(False, f"could not save GPS settings: {exc}")
        self._invalidate_config()

        v = self.gps_settings()
        details = [f"  source: {v['source']}"]
        if not v["valid"]:
            # The values are valid one by one, so the section as a whole is not.
            return ActionResult(False, f"GPS settings rejected on reload: {v['reason']}")
        # Two readers on one receiver fail only now and then, so this is said now.
        if v["source"] == "nmea" and v["device"]:
            owned, detail = local_gpsd_owns(v["device"])
            if owned is True:
                details.append(f"  WARNING: local gpsd already owns {detail} — starting a stack in "
                               "this mode will be refused; use --source gpsd instead")
            elif owned is None:
                details.append(f"  note: could not check whether gpsd owns {v['device']} ({detail})")
        return ActionResult(True, f"position source set to {v['source']}", details=details)

    def gps_plan(self, target: str = "", inst=None):
        """The resolved GPS plan: `[gps]` and, with `target`, the stack's saved `use_gps` switch. Without `target` the
        global source as it is."""
        from .gps import plan_from_config
        plan = plan_from_config(self.config())
        if target and plan.enabled and not self.gps_enabled_for(target, inst):
            # Off for this stack alone; `gps_enabled_for` names the cases.
            return plan.disabled_for_stack()
        return plan

    def refresh_gps_auto(self) -> None:
        """Renew the `auto` verdict, per web request. A loaded config holds one verdict, so that an operation has one
        decision, and the console keeps its config: a gpsd that is installed later would go unnoticed. When the verdict
        changed, the cached config is dropped, but not while a transition or a save holds the config lock."""
        cfg = self._config
        g = getattr(cfg, "gps", None) if cfg is not None else None
        if g is None or g.source != "auto":
            return
        from .gps import local_gpsd_listening
        if bool(g.auto_listening) == local_gpsd_listening():
            return
        import fcntl

        from . import runtime_fs
        try:
            fh = runtime_fs.open_lock(self._paths, self._paths.under("config", ".lock"))
        except (OSError, PathContainmentError):
            return
        try:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return                  # a transition/save is running — its verdict stands
            self._invalidate_config()
        finally:
            fh.close()

    def gps_enabled_for(self, target: str, inst) -> bool:
        """The stack's saved `use_gps` switch, per instance; unset it is the manifest's default. False for a stack
        without GPS and for an unreadable config. `target` can be a component."""
        stack_id = self.gps_owner_stack(target)
        if not stack_id:
            return False
        try:
            cfg = self._stack_config_cached(stack_id, "", instances.store_inst(self, stack_id, "", inst))   # its own
        except (OSError, ValueError, KeyError, ConfigError):
            return False
        raw = str(cfg.get("use_gps", "")).strip().lower()
        if raw in ("on", "off"):
            return raw == "on"
        # Unset is the manifest's default, which the Settings page shows too.
        from .gps import use_gps_default
        return use_gps_default(self.stacks(), stack_id) == "on"

    def _gps_stacks(self) -> frozenset:
        """The stacks that can use a position: those with a component that declares the `use_gps` param. Derived from
        the manifest, as a list kept by hand goes stale. Cached as long as `self._stacks`: a page asks for it many
        times."""
        if self._gps_stacks_cache is None:
            self._gps_stacks_cache = frozenset(
                s.id for s in self.stacks()
                for c in s.components
                if any(p.name == USE_GPS_PARAM for p in c.run_params))
        return self._gps_stacks_cache

    def gps_owner_stack(self, target: str) -> str:
        """The GPS-capable stack that `target`, a stack or a component, belongs to, or ""."""
        if not target:
            return ""
        gps_stacks = self._gps_stacks()
        if target in gps_stacks:
            return target
        try:
            owner = self._owner_stack_id(target)
        except (KeyError, AttributeError):
            owner = ""
        return owner if owner in gps_stacks else ""

    def _gps_components_for(self, target: str, inst) -> set:
        """The GPS feed that the stack of `target` runs under the current plan, as a set: empty when the plan has no
        position or its consumer needs no bridge (`GpsPlan.needs_bridge`)."""
        target = self.gps_owner_stack(target)
        if not target:
            return set()
        if not self._meshcore_consumes_position(target):
            return set()
        plan = self.gps_plan(target, inst)
        if not plan.enabled:
            return set()
        cid = gps.FEED_COMPONENTS.get(target)
        if not cid or not plan.needs_bridge(target):
            return set()
        # A manifest without the feed component does not get one.
        s = self.stack(target)
        return {cid} if s and any(c.id == cid for c in s.components) else set()

    def _all_gps_feed_ids(self) -> set:
        """The ids of the production feed components."""
        return set(gps.FEED_COMPONENTS.values())

    def _gps_consumer_ids(self) -> frozenset:
        """The components that read a position: `reads_position = true` in the manifest. The flag is on the component
        because the `use_gps` param does not name the reader: reticulum declares it on `rns`, and `sideband` reads."""
        if self._gps_consumers_cache is None:
            self._gps_consumers_cache = frozenset(
                c.id for s in self.stacks() for c in s.components if c.reads_position)
        return self._gps_consumers_cache

    def _gps_run_order_uses_position(self, target: str, inst=None) -> bool:
        """Whether the run order of this start has a position reader or a feed. The stack is the wrong unit:
        `meshcom-bridge` belongs to a GPS stack and reads none, and a Reticulum start without Sideband reads none."""
        order = self._run_order(target, inst)                # its radio's ticks
        if not order:
            return False
        ids = {c.id for _s, c in order}
        consumers = self._gps_consumer_ids()
        if not self._meshcore_consumes_position(self.gps_owner_stack(target)):
            consumers = consumers - {_meshcore_mode.NODE_ID}
        return bool(ids & (consumers | self._all_gps_feed_ids()))

    def _meshcore_consumes_position(self, stack_id: str, mode: str | None = None) -> bool:
        """Whether the MeshCore stack reads a position in `mode`, by default the saved one, which a start uses; True for
        another stack."""
        if stack_id != _meshcore_mode.STACK_ID:
            return True
        return _meshcore_mode.position_consumed(
            self.meshcore_mode() if mode is None else mode)

    # The MeshCom fixture relay replays a synthetic NMEA file, for tests. It writes to the UART socket of the production
    # feed.
    _FIXTURE_FEEDS: ClassVar[dict] = {"meshcom": "meshcom-gps-relay"}

    def optional_role(self, c) -> str:
        """The place of an optional component on the operator's surfaces: "hidden", "listed" or "tickable".
          * hidden: nothing to run (a library, a firmware), or admitted by something else: a production GPS feed by the
            position plan, a component that a `backend_depends` names by the backend, a `test_fixture` by its name;
          * listed: run on demand, by name: a one-shot or a client in the operator's terminal (the MeshCore CLI);
          * tickable: a service that can start with the stack (`autostart_<id>`). For an interactive one (nomadnet) the
            start gives the command and does not spawn it.
        A saved `autostart_<id>` counts only for a tickable component. One that is not optional is hidden."""
        if (not c.optional or c.kind in (ComponentKind.LIBRARY, ComponentKind.FIRMWARE)
                or c.test_fixture or c.id in self._all_gps_feed_ids()
                or any(c.id in deps for st in self.stacks() for o in st.components for _b, deps in o.backend_depends)):
            return "hidden"
        return "tickable" if c.kind == ComponentKind.SERVICE else "listed"

    def _autostart_on(self, c, stored) -> bool:   # THE tick reading: saved ("on"/"off") else `autostart_default`
        dflt = "on" if c.autostart_default else ""
        return self.optional_role(c) == "tickable" and stored.get(f"autostart_{c.id}", dflt) == "on"

    def _gps_components_excluded(self, target: str, inst) -> set:
        """The feed components that must not run under the current plan: the fixture relay, when the plan has the
        production feed. Both write to the same UART socket, so the node would get a synthetic position between the real
        ones."""
        target = self.gps_owner_stack(target)                 # stack OR component id
        cid = self._FIXTURE_FEEDS.get(target)
        if not cid:
            return set()
        return {cid} if self._gps_components_for(target, inst) else set()

    def _gps_device_claim(self, target: str, inst=None, on: bool = False) -> str:
        """The exclusive resource key of the local receiver that this start would open, or "": for a source without a
        local device, and for a start that reads no position, which must not take the receiver from another one."""
        raw, target = target, self.gps_owner_stack(target)
        if not target:
            return ""
        if not self._gps_run_order_uses_position(raw, inst):
            return ""
        try:
            plan = self.gps_plan("" if on else target, inst)     # on: the switch taken as on (an unknown holder)
        except (OSError, ValueError, AttributeError):
            return ""
        if not plan.enabled or not plan.claims_device or not plan.device_key:
            return ""
        return f"gps.{plan.device_key}"

    def gps_feed_state(self, comp, inst=None) -> dict:
        """The feed's own readiness marker, or {} without a current one. The endpoint's path tells nothing about a
        position."""
        from .gps import bridge_state_dir, consumer_for_component
        consumer = consumer_for_component(comp.id)
        if not consumer:
            return {}
        marker = Path(bridge_state_dir(self._paths.runtime_root, consumer, commands.own_rid(inst))) / "readiness.json"
        try:
            raw = runtime_fs.read_text_regular(self._paths, marker, max_bytes=4096)
            got = runtime_fs.loads_json(raw)
        except (OSError, ValueError, PathContainmentError):
            return {}
        if not isinstance(got, dict):
            return {}
        # The marker of an earlier run must not approve this start.
        if not self._gps_marker_is_current(got):
            return {}
        return got

    def _gps_marker_is_current(self, got: dict) -> bool:
        """Whether a live feed wrote this readiness marker lately: it is fresh, and its owner pid is alive."""
        if not gps.marker_is_fresh(got, time.time()):
            return False
        pid = gps.marker_owner_pid(got)
        return pid is not None and procident.pid_exists_signal0(pid)

    def _gps_feed_admission(self, comp, inst=None) -> tuple[bool, str]:
        """The start's verdict on a GPS feed: `_gps_feed_ready`, but under `auto` a live feed without its source passes
        too. The stack then starts without a position, and the feed keeps trying. An explicit source that cannot be
        reached, a dead feed and a missing marker fail."""
        ready_ok, ev = self._gps_feed_ready(comp, inst)
        if ready_ok:
            return True, ev
        if getattr(getattr(self.config(), "gps", None), "source", "") == "auto":
            st = self.gps_feed_state(comp, inst) or {}
            if str(st.get("state", "")) in gps.AUTO_SOFT_STATES:
                return True, ("running WITHOUT position (auto: "
                              f"{st.get('detail') or st.get('state')}; the feed stays up "
                              "and reconnects if gpsd delivers later)")
        return False, ev

    def _gps_feed_ready(self, comp, inst=None) -> tuple[bool, str]:
        """(ok, evidence) for a GPS feed at START time, polled within the readiness budget."""
        budget = getattr(comp, "readiness_timeout", 0.0) or self.ENDPOINT_VERIFY_TIMEOUT_S
        waited, last = 0.0, "no readiness marker"
        while True:
            st = self.gps_feed_state(comp, inst)
            state = str(st.get("state", "")) if st else ""
            if state == "ready":
                return True, f"position source live ({st.get('sentences', 0)} sentences)"
            if state == "connected":
                # A receiver can need minutes for its first fix, so this is no failure.
                last = "source reachable, waiting for a fix"
            elif state:
                last = f"source not reachable ({st.get('detail') or state})"
            if budget <= 0 or waited >= budget:
                return (state == "connected"), last
            time.sleep(self.ENDPOINT_VERIFY_POLL_S)
            waited += self.ENDPOINT_VERIFY_POLL_S

    def gps_block(self, target: str, inst=None) -> tuple[str, list]:
        """(reason, next commands) when the GPS plan refuses this start, else ("", []). Refused are a feed started by
        name that the plan does not use, an invalid `[gps]` section, a source that does not resolve, and direct NMEA on
        a device that gpsd owns or may own. Two readers on one receiver lose fixes only now and then, so the device must
        be proven free."""
        from .gps import local_gpsd_owns
        raw = target
        target = self.gps_owner_stack(target)
        if not target:
            return "", []
        if not self._gps_run_order_uses_position(raw, inst):
            return "", []
        # Outside the plan a feed would claim the receiver for a consumer that is not there. The fixture relay is no
        # production feed, so it passes.
        if (raw != target and raw in self._all_gps_feed_ids()
                and raw not in self._gps_components_for(target, inst)):
            return (f"'{raw}' is the GPS feed for '{target}', and the current position plan "
                    f"does not use it — starting it alone would claim the receiver for a "
                    f"consumer that is not running",
                    ["lhpc gps", f"lhpc config {target} use_gps on",
                     f"lhpc stack start {instances.named(self, target, inst)}"])
        cfg = self.config()
        g = getattr(cfg, "gps", None)
        if g is not None and not getattr(g, "valid", True):
            return (f"the global position source is invalid ({g.reason}) and has been disabled — "
                    "fix it or set it to off", ["lhpc gps"])
        # The switch on without a source (`off`, or `auto` without a gpsd) is no refusal: "on" is the default, so the
        # stack starts without a position.
        plan = self.gps_plan(target, inst)
        # Before `enabled`: a plan that does not resolve reads as `off` and would pass.
        if not plan.valid:
            return (f"the global position source could not be resolved: {plan.reason}",
                    ["lhpc gps"])
        if not plan.enabled:
            return "", []
        if not plan.claims_device:
            return "", []
        owned, detail = local_gpsd_owns(plan.device)
        if owned is True:
            return (f"the position source reads {plan.device} directly, but the local gpsd already "
                    "owns that receiver — two readers on one device lose fixes intermittently; "
                    "use the gpsd source instead",
                    ["lhpc gps --source gpsd"])
        if owned is None:
            return (f"cannot prove that {plan.device} is free for direct use ({detail}) — refusing "
                    "rather than risking two readers on one receiver",
                    ["lhpc gps --source gpsd"])
        return "", []
