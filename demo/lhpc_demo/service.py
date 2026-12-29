"""DemoService — a ControllerService that SIMULATES the stack lifecycle in memory. It keeps
a per-stack model {installed, built, running} and makes the REAL console reflect it two ways:
the low-level predicates (is_installed/is_built/stack_running) read the model, and
build_snapshot() — the single source of truth the dashboard/apps use for run-state — is
post-processed so Start/Stop are actually visible. No git, gcc, processes, or hardware;
everything else (rendering, config, CSRF, routing) is the unmodified lhpc app."""
from __future__ import annotations

import dataclasses
import json
import os
import re
import time

from lhpc.core import commands, known_bands, radio_start, utcstamp
from lhpc.core.service_base import ActionResult
from lhpc.core.services import ControllerService

from .network_sim import SYSFS, NetworkSim


class _DaemonSocket:
    """The demo daemons' CONF sockets: GET STATUS / GET STATS / GET RADIO on a radio's loraconf-<rid>.sock (in
    /run/loraham or the daemon folder) answer daemon_sim's line while that radio's daemon is up (DemoService._radio_up), else
    nothing, as a socket nobody serves. Every other request (SET included) and send() go to the stock fake unchanged;
    a radio param SET it acks (OK) is what that radio's RADIO and STATUS report from then on (DemoService._radio_set)."""
    _GETS = (b"GET STATUS\n", b"GET STATS\n", b"GET RADIO\n")
    _PATH = re.compile(r".*/loraham/loraconf-(r[0-9]+)\.sock")

    def __init__(self, svc, inner):
        self._svc, self._inner = svc, inner

    def request(self, path, payload, timeout, max_bytes):
        m = self._PATH.fullmatch(path)
        if not (m and payload in self._GETS):
            reply = self._inner.request(path, payload, timeout, max_bytes)
            if m and payload.startswith(b"SET ") and reply.startswith(b"OK"):
                self._svc._radio_set(m.group(1), payload)
            return reply
        band = self._svc._radio_up(m.group(1))
        if not band:
            return b""
        from . import daemon_sim
        key = payload.split()[1].decode()
        if key == "STATUS":
            fields = self._svc._sim_status(band, m.group(1))
        elif key == "STATS":
            fields = daemon_sim.stats(band)
        else:
            fields = daemon_sim.radio(band, self._svc._radio_sets.get(m.group(1)))
        return f"{key} {' '.join(f'{k}={v}' for k, v in fields.items())}\n".encode()[:max_bytes]

    def send(self, path, payload, timeout):
        return self._inner.send(path, payload, timeout)


OTHER_PROGRAMS_PORT = 9090          # a program on the box that LHPC does not know holds it


class _DemoProcfs:
    """The processes a box would show for the demo's model (DemoService._projection), computed at each read, so they
    follow every start, stop, reset, restore and hardware-list save without a hook: their argv and the TCP listeners
    they own (inode -> pid). Everything else: the stock fake."""

    def __init__(self, svc, inner):
        self._svc, self._inner = svc, inner

    def cmdlines(self):
        return {**self._inner.cmdlines(), **{p[4]: p[5] for p in self._svc._projection()}}

    def _owned(self) -> dict:
        from lhpc.core.probes.backends import Listener
        out = {}
        for p in self._svc._projection():
            for i, (kind, addr) in enumerate(p[6]):
                if kind == "tcp":
                    ip, _, port = addr.rpartition(":")
                    out[Listener("ipv4", ip, int(port), p[4] * 16 + i)] = p[4]
        return out

    def tcp_listeners(self):
        from lhpc.core.probes.backends import Listener
        nginx = [Listener("ipv4", ip, port, 1 + i) for i, (ip, port) in enumerate(self._svc._nginx_listens)]
        # Another user's program: an Apply of the console or a stack page on its port shows the refusal and a free port.
        other = Listener("ipv4", "127.0.0.1", OTHER_PROGRAMS_PORT, 15, uid=os.getuid() + 1)
        return [*nginx, other, *self._inner.tcp_listeners(), *self._owned()]

    def owner_pid(self, inode, budget_s):
        return next(((pid, False) for li, pid in self._owned().items() if li.inode == inode), None) \
            or self._inner.owner_pid(inode, budget_s)

    def socket_owners(self, budget_s):
        return {**self._inner.socket_owners(budget_s), **{li.inode: {pid} for li, pid in self._owned().items()}}

    def open_sockets(self, pid):                     # asked for nginx's master only: the sockets nginx has above
        return set(range(1, 1 + len(self._svc._nginx_listens)))

    def __getattr__(self, name):
        return getattr(self._inner, name)


class _BoxCommands:
    """The nginx commands of a box with the web server set up: the binary is there and accepts every config the console
    renders; a reload, a start or a restart makes the live config the one it serves (DemoService._nginx_load). GitHub's
    latest release of a fetched package is the one LHPC pins. Every other command: the stock fake."""
    _UNIT = "lhpc-nginx.service"

    def __init__(self, svc, inner):
        self._svc, self._inner = svc, inner

    def run(self, argv, timeout, cwd=None, env=None, stdin_text=None):
        from lhpc.core.probes.backends import CommandResult
        argv = list(argv)
        loads = argv[:3] == ["nginx", "-s", "reload"] or (argv[:2] == ["systemctl", "--user"] and argv[-1] == self._UNIT
                                                         and argv[2] in ("enable", "restart"))
        if loads:
            self._svc._nginx_load()
        if loads or argv[:2] in (["nginx", "-v"], ["nginx", "-t"]):
            return CommandResult(returncode=0, stdout="", stderr="")
        if argv[0] == "curl" and argv[-1].endswith("/releases/latest"):
            return CommandResult(returncode=0, stdout=json.dumps({"tag_name": self._svc._latest_release(argv[-1])}), stderr="")
        if argv[0] == "git" and any("/lhpc-pin-" in a for a in argv):      # a pin's lookup: every full sha is a commit there
            return CommandResult(returncode=0, stdout="commit", stderr="")
        if (body := self._release(argv)) is not None:
            return CommandResult(returncode=0, stdout=body, stderr="")
        return self._inner.run(argv, timeout, cwd=cwd, env=env, stdin_text=stdin_text)

    @staticmethod
    def _release(argv) -> str | None:
        """What the lookup of a version number is told (version_pin.lookup): every number is a release with its checksum."""
        if argv[:2] == ["dpkg", "--print-architecture"]:
            return "arm64\n"
        if argv[0] != "curl" or argv[-1].count("/") < 3:
            return None
        *_, repo, number, end = argv[-1].split("/")
        if "/pypi.org/" in argv[-1]:
            return json.dumps({"info": {"version": number}, "urls": [{}]}) + "\n200"
        if "/ghcr.io/" in argv[-1]:                    # one answer for the registry's three: index, image, history
            sha = "sha256:" + "a" * 64
            return json.dumps({"manifests": [{"digest": sha, "platform": {"os": "linux", "architecture": "arm64"}}],
                               "config": {"digest": sha}, "layers": [{"digest": sha}],
                               "history": [{"created_by": "ADD ./apps/web/dist . # buildkit"}]}) + "\n200"
        if repo == "releases" and number == "tags":
            return json.dumps({"assets": [{"name": "build.tar", "digest": "sha256:" + "a" * 64}]}) + "\n200"
        return f"{'a' * 64}  graywolf_{number[1:]}_arm64.deb\n\n200" if end == "checksums.txt" else None

    def __getattr__(self, name):
        return getattr(self._inner, name)


class _DemoFs:
    """The demo's filesystem as the console probes it: a projected process's unix socket exists while it runs (the
    daemon's loraconf-<rid>.sock; probes.unixsock.probe_socket reads `exists` then `is_socket`), an installed stack
    has its source folders, and the Time page's two stored times read as on a Pi 5: its hardware clock, and
    fake-hwclock's hourly save. nmcli and dnsmasq are installed, and /sys/class/net holds the box's network devices (both:
    network_sim.py). The host figures behind the System box's folded lines are system_sim's. Everything else: the stock
    fake."""

    _SAVED = "/etc/fake-hwclock.data"
    _FILES = (_SAVED, "/usr/bin/nmcli", "/usr/sbin/dnsmasq")

    def __init__(self, svc, inner):
        self._svc, self._inner = svc, inner

    def _sock(self, path) -> bool:
        root = self._svc.paths.runtime_root
        return any(k == "unix" and str(root / a) == path for p in self._svc._projection() for k, a in p[6])

    def _source(self, path) -> bool:                 # an installed component's source folder; a prebuilt binary has none
        return any(self._svc.is_installed(cid) and not self._svc.binary_covers(cid)
                   for cid in self._svc._source_folders().get(path, ()))

    def exists(self, path):
        return path in self._FILES or path in self._svc._fw_files() or self._sock(path) or self._source(path) \
            or (path.startswith(SYSFS) and self._svc._nm.sys_file(path) is not None) \
            or self._inner.exists(path)

    def statvfs(self, path):
        from . import system_sim
        return system_sim.disk()

    def is_socket(self, path):
        return self._sock(path) or self._inner.is_socket(path)

    def read_text(self, path, max_bytes):
        from . import system_sim
        live = {"/proc/uptime": system_sim.uptime, "/proc/stat": system_sim.proc_stat, "/proc/meminfo": system_sim.meminfo,
                "/proc/net/wireless": system_sim.proc_wireless,
                "/sys/class/thermal/thermal_zone0/temp": lambda: f"{system_sim.temp_mc()}\n"}.get(path)
        if live:
            return live()
        if path == self._SAVED:
            return time.strftime("%Y-%m-%d %H:17:01\n", time.gmtime(time.time() - 3600))
        if path.startswith("/sys/class/rtc/rtc0/"):
            return {"name": "rpi-rtc\n", "since_epoch": f"{int(time.time())}\n"}.get(path.rsplit("/", 1)[1], "")
        if path.startswith(SYSFS):
            return self._svc._nm.sys_file(path) or ""
        return self._inner.read_text(path, max_bytes)

    def listdir(self, path, max_entries):
        return self._svc._nm.sys_devices() if path + "/" == SYSFS else self._inner.listdir(path, max_entries)

    def __getattr__(self, name):
        return getattr(self._inner, name)


_KEYS = ("installed", "built", "running")


class DemoService(ControllerService):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self._system.unix = _DaemonSocket(self, self._system.unix)    # the cards read the daemon on its socket
        self._system.procfs = _DemoProcfs(self, self._system.procfs)  # ... its instances' processes + listeners
        self._system.fs = _DemoFs(self, self._system.fs)              # ... and their unix sockets
        self._nm = NetworkSim(self._system.runner, self.box_name(), self._NET_ACTIONS)
        self._system.runner = self._nm                                # ... and nmcli
        self._system.runner = _BoxCommands(self, self._system.runner)
        self._nginx_listens = []                                      # the seed starts nginx (webserver_start_service)
        self._net_helper: list[str] = []                               # the argv of the helper a join or a switch asked for
        self._fw_built: dict | None = None
        self._demo: dict[str, dict] = {}
        self._projected: tuple = (None, [])                            # _projection's last (state, processes)
        self._comp2stack: dict[str, str] | None = None
        self._sources: dict[str, list] | None = None
        self._radio_sets: dict[str, dict[str, str]] = {}               # rid -> the radio params its daemon acked

    def box_name(self) -> str:
        from . import system_sim
        return system_sim.info()["hostname"]                         # the simulated box, as its System card shows

    # --- model access (robust to untrusted/partial localStorage state) -----------------
    def _d(self, sid) -> dict:
        d = self._demo.get(str(sid))
        if not isinstance(d, dict):
            d = {}
            self._demo[str(sid)] = d
        for k in _KEYS:
            if not isinstance(d.get(k), bool):
                d[k] = False
        if not (isinstance(d.get("opt"), list) and all(isinstance(x, str) for x in d["opt"])):
            d["opt"] = []                            # the optional parts it runs (a restored state is checked too)
        return d

    def _mark_stopped(self, sid) -> None:
        """THE stop transition of a stack: not running, and none of its optional parts either (a later start brings
        only its required ones back). Every stop path uses it: stop, cascades, takeovers, clean, uninstall."""
        d = self._d(sid)
        d["running"], d["opt"] = False, []

    def _mark_started(self, sid, band) -> None:
        """A start or restart of stack `sid` went through: it runs, and values set live before are gone from its radio.
        Reticulum's node file is written with it, as on a box: a live SF or BW looks there for the RNode framing the node runs
        with (daemon_page.preamble_follows)."""
        self._d(sid)["running"] = True
        self._radio_sets.pop(radio_start.key_for(self._paths, band), None)
        if sid == "reticulum":
            self.write_config_files("rns", band)

    def _opt_running(self, sid, cid) -> bool:
        """Optional part `cid` of stack `sid` runs: started on its own (Run) while its stack runs."""
        d, comp = self._d(sid), self.stack(sid).component(cid) if self.stack(sid) else None
        return bool(d["running"] and comp is not None and comp.optional and cid in d["opt"])

    def seed_all_installed(self) -> None:
        """Default demo state: every stack installed + built, none running — so a visitor
        lands on a fully set-up box (like a provisioned Codespace) and just starts/stops."""
        try:
            for s in self.stacks():
                if s.id == "loraham-pi-control":
                    continue
                d = self._d(s.id)
                d["installed"], d["built"], d["running"], d["opt"] = True, True, False, []
                d.pop("band", None)                  # no stale per-band state: nothing runs, nothing is placed
            self._set_dbands(set())
        except Exception:
            pass

    def _comp_map(self) -> dict:
        if self._comp2stack is None:
            self._comp2stack = {}
            try:
                for s in self.stacks():
                    for c in getattr(s, "components", []) or []:
                        cid = getattr(c, "id", None)
                        if cid:
                            self._comp2stack[str(cid)] = s.id
            except Exception:
                pass
        return self._comp2stack

    def _sid(self, target) -> str:
        """Resolve a stack id OR a component id (or a component object) to its stack id."""
        cid = getattr(target, "id", target)
        if cid is None:
            return ""
        if self.stack(cid) is not None:      # already a stack id
            return str(cid)
        return self._comp_map().get(str(cid), str(cid))

    # --- dependencies: present a satisfied box (_satisfy), so the dashboard banner is green and no non-GUI
    #     dependency blocks install or build. -------------------------------------------------------------------
    @staticmethod
    def _satisfy(d: dict) -> dict:
        """THE dependency normalization of every view (stack deps, the overview, LHPC's own): a non-GUI dependency
        reads satisfied, and a status detail the probe left ("missing: …") reads "present", as on box H."""
        if not d.get("gui"):
            d["satisfied"] = True
            if str(d.get("detail") or "").startswith("missing"):
                d["detail"] = "present"
        return d

    def system_deps(self, target: str, source: str = ""):
        return [self._satisfy(d) for d in super().system_deps(target, source=source)]

    def deps_report(self, stack_id: str) -> dict:                # a stack's panel, its overview fold and Doctor
        return {kind: [dataclasses.replace(it, **self._satisfy(dataclasses.asdict(it))) for it in items]
                for kind, items in super().deps_report(stack_id).items()}

    def controller_system_deps(self) -> list:                    # LHPC's own dependencies
        groups = super().controller_system_deps()
        for g in groups:
            g["deps"] = [self._satisfy(d) for d in g.get("deps", [])]
        return groups

    def dependency_overview(self):
        ov = super().dependency_overview()
        secs = ov.get("sections", [])
        for sec in secs:
            sec["deps"] = [self._satisfy(d) for d in sec.get("deps", [])]
        ov["mandatory_missing"] = sum(1 for s in secs for d in s["deps"]
                                      if not d["satisfied"] and d.get("mandatory"))
        ov["optional_missing"] = sum(1 for s in secs for d in s["deps"]
                                     if not d["satisfied"] and not d.get("mandatory")
                                     and not d.get("gui"))
        return ov

    # --- state predicates: read the demo model -----------------------------------------
    def is_installed(self, target: str) -> bool:
        return self._d(self._sid(target))["installed"]

    def stack_running(self, target: str) -> bool:
        return self._d(self._sid(target))["running"]

    def is_built(self, comp) -> bool:
        return self._d(self._sid(comp))["built"]

    def install_blocker(self, comp) -> str:
        """The ONE start readiness (the web start gate, the stack page, the radio cards) from the demo model, so every
        start reader agrees with start() below: not installed, or not built (the daemon starts unbuilt there too)."""
        sid = self._sid(comp)
        if not self.is_installed(sid):
            return f"not installed — run: lhpc install {sid}"
        if sid != "daemon" and not self.is_built(comp):
            return f"not built — run: lhpc build {sid}"
        return ""

    # --- run-state is rendered from build_snapshot(); reflect the model there so Start/Stop
    #     are visible everywhere the console reads run_state (dashboard, apps, dash poll). --
    def build_snapshot(self, *a, **k):
        from lhpc.core.model import ProfileState, RunState, SourceState
        snap = super().build_snapshot(*a, **k)
        for ss in snap.stacks:
            d = self._d(ss.stack.id)
            for cid, cs in ss.components.items():
                comp = ss.stack.component(cid)
                if d["installed"]:
                    # installed -> source present (drives radio_overview's daemon_installed
                    # and every source_state-based "installed" check the dashboard reads), at the version a box's
                    # install leaves (the Apps row and Info show it).
                    cs.source_state = SourceState.MATCH
                    if comp is not None and comp.source is not None:
                        cs.source_state, cs.source_version = self._installed_version(ss.stack.id, comp)
                        cs.source_head, cs.profile_state = comp.source.pin_commit, ProfileState.INSTALLED_UNVALIDATED
                if cs.run_state == RunState.NOT_APPLICABLE:
                    continue                 # libraries/firmware have no run state
                optional = bool(getattr(comp, "optional", False)) if comp else False
                if not d["installed"]:
                    cs.run_state = RunState.NOT_INSTALLED
                elif d["running"] and (not optional or self._opt_running(ss.stack.id, cid)):
                    # A running stack runs its required components; an optional part (e.g. kiss-serial, or
                    # meshcom's GPS) runs only after its own Run (_opt_running).
                    cs.run_state = RunState.RUNNING
                else:
                    cs.run_state = RunState.STOPPED
        return snap

    # --- simulated daemon: make the radio panels LIVE. lhpc runs one daemon process per radio, so the daemon
    #     serves a band when a start named that band (a start without one serves the configured bands, both if none
    #     is) or when a stack runs on it. The set lives in the daemon model dict (`bands`), so it persists through
    #     localStorage. ------------------------------------------------------------------------------------------------
    def _dbands(self) -> set:
        raw = self._d("daemon").get("bands")
        return {b for b in raw if b in known_bands.ALL} if isinstance(raw, list) else set()

    def _set_dbands(self, bands) -> None:
        d = self._d("daemon")
        d["bands"] = sorted(b for b in bands if b in known_bands.ALL)
        d["running"] = bool(d["bands"])          # daemon stack row reflects "any band up"

    def _req_band(self, k) -> str:
        """The band a lifecycle call targets: its `band`, else its instance's radio (`inst`, the web's `<sid>@<rid>`,
        whose `@rid` the console strips before the call) by the hardware list; "" for neither."""
        from lhpc.core import radios
        b = str((k or {}).get("band") or "")
        rid = commands.own_rid((k or {}).get("inst"))
        return b if b in known_bands.ALL else next((r.band for r in radios.load(self.paths).radios
                                                  if rid and r.id == rid), "")

    def _daemon_start_bands(self, k) -> list:
        """Which bands a daemon start/restart affects: the explicit `band` if given, else
        every configured radio-mode band (a bandless start serves the whole configured set —
        matching real dual/single mode), falling back to both."""
        b = self._req_band(k)
        if b in known_bands.ALL:
            return [b]
        try:
            bands = [x for x in self.active_bands() if x in known_bands.ALL]
        except Exception:
            bands = []
        return bands or list(known_bands.ALL)

    def _daemon_up_on(self, band: str) -> bool:
        if band not in known_bands.ALL:
            return False
        if band in self._dbands():
            return True
        return any(self._d(o)["running"] and self._band(o) == band
                   for o in list(self._demo) if o != "daemon")

    def _radio_up(self, rid: str) -> str:
        """The band of radio `rid` while its daemon is up, else "": ONE rule for every reader (the CONF socket, and
        daemon_view / daemon_channel / daemon_channel_scan on a radio). An enabled radio of the hardware list, the only
        enabled one of its band, whose band the model has up. The demo models one daemon per band, so a second radio
        on a band reads offline everywhere (a demo limit)."""
        from lhpc.core import radios
        band = next((r.band for r in radios.load(self.paths).radios if r.enabled and r.id == rid), "")
        return band if band and self._band_rid(band) == rid and self._daemon_up_on(band) else ""

    def _band_rid(self, band: str) -> str:
        """The radio the demo runs `band` on: the band's only enabled radio of the hardware list, else ""."""
        from lhpc.core import radios
        on = [r.id for r in radios.load(self.paths).radios if r.enabled and r.band == band]
        return on[0] if len(on) == 1 else ""

    def _projection(self) -> list:
        """[(stack, rid, band, component, pid, argv, endpoints)] of each process a box would run now, from the model by the ONE
        radio rule: a radio's daemon while `_radio_up`, and each process component of a running stack on its band's
        radio (`_band_rid`). The procfs and the launch records the console reads are both rendered from it: a page reads
        it hundreds of times, so it is built once per state of the model and the hardware list. The argv is the
        component's process spec (what probes.process.matches accepts) and the option of each start-time TCP port (the
        console reads a movable port from argv); the instance is named by the record (lhpc's own launches are recorded; a
        daemon has no instance argv at all). `endpoints`: its component's endpoints as (kind, address) rendered for its
        radio, the ones it serves while it runs. The pid is above the kernel's highest (pid_max, 4194304): under CPython
        no process of the host has it."""
        from lhpc.core import radios
        state = (radios.revision(self.paths), json.dumps(self._demo, sort_keys=True))
        if self._projected[0] != state:
            self._projected = (state, self._project())
        return self._projected[1]

    def _project(self) -> list:
        """`_projection`, built."""
        import zlib

        from lhpc.core import commands, radios
        out = []
        for r in (r for r in radios.load(self.paths).radios if r.enabled):
            for sid in sorted(self._demo):
                stk = self.stack(sid)
                if stk is None or not (self._radio_up(r.id) == r.band if sid == "daemon" else
                                       self._d(sid)["running"] and self._band(sid) == r.band
                                       and self._band_rid(r.band) == r.id):
                    continue
                for c in stk.components:
                    if c.process is None or (c.optional and not self._opt_running(sid, c.id)):
                        continue
                    p, inst = c.process, commands.Instance(r.id)
                    argv = [p.exec_path or p.exec_name, *(("-m", p.entry) if p.entry else ()), *p.all_args,
                            *p.any_args[:1]]
                    eps = [(e.kind, inst.subst(getattr(e, "address_template", "") or e.address)) for e in c.endpoints]
                    for e, (kind, addr) in zip(c.endpoints, eps, strict=True):   # a start-time port shows in argv
                        name = getattr(getattr(e, "firewall", None), "port_param", "")
                        arg = next((q.arg for q in c.run_params if name and q.name == name and q.arg), "")
                        argv += [arg, addr.rpartition(":")[2]] if kind == "tcp" and arg else []
                    out.append((sid, r.id, r.band, c.id, 5_000_000 + zlib.crc32(f"{sid}@{r.id}/{c.id}".encode()) % 30000,
                                argv, eps))
        return out

    def _write_logs(self) -> None:
        """The start log and RF log of each projected process, as files under logs/ by the product's own names
        (radio_start.start_log_name; the rflog registry's `<rid>/<file>`), written once and kept after a stop, as a
        box's launches leave them. The log pages tail them through runtime_fs like a box's. Called after every applied
        start/restart and after a state restore."""
        from lhpc.core import rflog
        ts = utcstamp.stamp()
        for sid, rid, band, cid, _pid, _argv, _eps in self._projection():
            logs = {radio_start.start_log_name(cid, band, rid): [
                f"{ts} [demo] {cid} started for {sid}@{rid} on {band} MHz (simulated; no radio in the browser)",
                f"{ts} [demo] {cid}: ready"]}
            for e in self._rflog_entries():
                if e.writer == cid:
                    name = f"{rid}/{rflog.RADIO_FILE}" if e.per_radio else f"{rid}/{e.job()}" if e.instanced else e.job()
                    logs[name] = [f'{ts} RX rssi=-8{i}.00 snr=8.00 len=9 band={band} hex=64656d6f20706b74{i:02x} '
                                  f'ascii="demo pkt{i}"' for i in range(3)]
            for name, lines in logs.items():
                f = self.paths.under("logs", *name.split("/"))
                if not f.exists():
                    f.parent.mkdir(parents=True, exist_ok=True)
                    f.write_text("\n".join(lines) + "\n")

    def _lifecycle(self):
        """lhpc's Lifecycle with the launch records lhpc would have written for the projected processes, read through
        like the procfs and verified while projected: a daemon names its radio only by its record (no instance argv),
        and instances.instance_processes reads both. Each process leads its own group, as a launch does; a signal to
        the group (kill.py) ends it in the model."""
        lc = super()._lifecycle()
        lc.owned_inventory = lambda: ([{"launch_id": f"demo-{p[4]}", "stack": p[0], "rid": p[1], "band": p[2],
                                        "component": p[3], "pid": p[4], "role": "", "launched_at": 0.0, "version": 1,
                                        "starttime": 1, "pgid": p[4], "sid": p[4], "argv_len": len(p[5]),
                                        "exec": p[5][0].rpartition("/")[2], "argv_fp": "demo", "boot_id": "",
                                        "requested_target": p[0], "start_scope": "stack"}
                                       for p in self._projection()], [], "ok")
        lc.verify_owned = lambda rec: ((True, "verified") if any(rec.get("pid") == p[4] for p in self._projection())
                                       else (False, "process gone"))
        lc._group_members = lambda pgid, sid: [{"pid": p[4], "starttime": 1} for p in self._projection() if p[4] == pgid]
        lc._signal_members = lambda pgid, sid, sig: self._process_ended(pgid)
        lc._spawn = self._spawn_helper
        return lc

    def _spawn_helper(self, argv, log_path, **_kw):
        """A process lhpc would start: only the helper of a join or a switch (_net_finish runs it)."""
        if "_network-finalize" not in argv:
            raise OSError("the demo starts no processes")
        self._net_helper = list(argv)
        return os.getpid()

    def _process_ended(self, pid: int) -> None:
        """A kill ended projected process `pid`: an optional part ends alone, a daemon leaves its band with the stacks
        on it, any other process takes its stack down (the model runs a stack's required parts together)."""
        for sid, _rid, band, cid, p_pid, _argv, _eps in self._projection():
            if p_pid == pid:
                if sid == "daemon":
                    self.stop("daemon", apply=True, band=band)
                elif self._opt_running(sid, cid):
                    self._run_optional(sid, cid, False, True)
                else:
                    self._mark_stopped(sid)

    def _up(self, band: str, rid: str) -> bool:
        """A radio's daemon (`rid`) is up, or without a radio the band's daemon."""
        return bool(self._radio_up(rid)) if rid else self._daemon_up_on(band)

    def _sim_status(self, band: str, rid: str = "") -> dict:
        """The simulated STATUS every reader shows (the CONF socket, daemon_view, the socket line): with a radio, its id
        and its saved chip family in the daemon's own CHIPFAMILY spelling (daemon_control._STATUS_FAMILY)."""
        from lhpc.core import daemon_control

        from . import daemon_sim
        fam = (radio_start.chip_family(self, rid) or "") if rid else ""
        return daemon_sim.status(band, rid, next((k for k, v in daemon_control._STATUS_FAMILY.items() if v == fam), ""),
                                 self._radio_sets.get(rid))

    def _radio_set(self, rid: str, payload: bytes) -> None:
        """The radio params of a SET (`SET KEY=VALUE ...`) radio `rid`'s daemon acked: kept in the daemon's print form
        (daemon_sim.printed); a value the daemon would refuse is not kept, so the read-back says NOT applied, and a
        daemon that is down keeps nothing."""
        from . import daemon_sim
        if not self._radio_up(rid):
            return
        for token in payload.decode(errors="replace")[4:].split():
            key, _, value = token.partition("=")
            v = daemon_sim.printed(key, value)
            if key == "MODE" and v:                           # it puts the radio on the daemon's own values
                self._radio_sets[rid] = {}
            if v is not None:
                self._radio_sets.setdefault(rid, {})[key] = v

    def daemon_view(self, band: str, rid: str = "", *, stats: bool = True):  # the core's signature
        from lhpc.core.daemon_control import DaemonView
        if not self._up(band, rid):
            return DaemonView(band=band, reachable=False)
        from . import daemon_sim
        v = DaemonView(band=band, reachable=True)
        v.status, v.channel = self._sim_status(band, rid), daemon_sim.channel(band)
        if stats:                                             # stats=False: STATUS only, as the core's poll
            v.stats = daemon_sim.stats(band)
        return v

    def daemon_channel(self, band: str, rid: str = "") -> dict:
        """Passive channel read — the simulated counterpart of `GET CHANNEL NOSCAN`.

        The core's `daemon_view()` leaves `channel` empty, so the dashboard's RSSI telemetry comes from here. No
        scan is simulated: `CADSCAN=0` and the state says no verdict was taken, as the daemon answers it."""
        if not self._up(band, rid):
            return {}
        from . import daemon_sim
        ch = dict(daemon_sim.channel(band))
        ch["CADSCAN"] = "0"
        ch["CAD"] = "0"
        ch["CADSTATE"] = "NOTSCANNED"
        return ch

    def daemon_channel_scan(self, band: str, rid: str = "") -> dict:
        """Operator-invoked scan — what "Scan now" calls. Here it is where the simulated CAD
        verdict actually appears, since that is the only thing a real scan buys."""
        if not self._up(band, rid):
            return {}
        from . import daemon_sim
        ch = dict(daemon_sim.channel(band))
        ch["CADSCAN"] = "1"
        ch["CAD"] = "1"
        return ch

    def daemon_feed(self, band: str, lines: int = 40, rid: str = "") -> list:
        if not self._up(band, rid):
            return []
        from . import daemon_sim
        return daemon_sim.feed(band, lines)

    def daemon_socket_line(self, band: str, rid: str = "") -> str:
        if not self._up(band, rid):
            return ""
        return "STATUS " + " ".join(f"{k}={v}" for k, v in self._sim_status(band, rid).items())

    # --- simulated GPS receiver: make the Monitor under Position LIVE. Synthetic NMEA goes through
    #     the product's own parser (gps.NmeaSnapshot), so the snapshot has the real shape. A
    #     browser has no gpsd and no serial port; the real probe would only report "no receiver".
    def _gps_sim_snapshot(self) -> dict:
        from lhpc.core import gps as _gps

        from . import gps_sim
        snap = _gps.NmeaSnapshot()
        for line in gps_sim.sentences():
            snap.feed(line)
        return snap.snapshot()

    def gps_monitor(self, state_only: bool = False) -> dict:
        from lhpc.core import gps as _gps
        s = self._gps_sim_snapshot()
        out = {"source": "nmea", "resolved_source": "nmea", "available": True,
               "note": "Simulated receiver (demo): a fixed position and sky.", "error": "",
               "nmea_ok": True, "devices": [], "device": "simulated receiver (demo)"}
        out.update({k: s[k] for k in ("state", "mode", "lat", "lon", "alt", "alt_kind", "time",
                                      "time_age", "time_has_date", "sats_used", "sats_seen", "satellites",
                                      "nmea")})
        out["label"] = _gps.monitor_label(out["state"])
        return out

    def gps_nmea(self) -> list[str]:
        return list(self._gps_sim_snapshot()["nmea"])

    # --- simulated clock: a box synced by systemd-timesyncd, so the product's own Time-row logic
    #     shows green "NTP" (a demo seen by new users must not show a fault it does not have). ---
    def _kernel_time_state(self):
        return {"synced": True, "maxerror_us": 20_000}

    def _time_daemons(self, fs):
        return ["systemd-timesyncd"]

    # --- the Network panel: the real console on a simulated NetworkManager (network_sim.py). A join and the way back to
    #     the AP leave their work to a helper process, which a browser cannot start: it runs here, once lhpc's own call
    #     is through and has let go of its lock. ------------------------------------------------------------------------
    def _net_finish(self, res):
        argv, self._net_helper = self._net_helper, []
        if not (argv and res.ok):
            return res
        opt = dict(zip(argv[4::2], argv[5::2], strict=True))                               # --uuid, --op-id, --delay
        failed = self.network_finalize(uuid=opt["--uuid"], op_id=opt["--op-id"], delay=0)
        self._net_view_invalidate()
        if failed:
            return ActionResult(False, f"The switch failed: {self.network_view()['outcome'].get('error') or 'no result'}")
        return ActionResult(True, f"{res.summary} (simulated: the demo page stays reachable)", details=res.details)

    def network_connect(self, *, ssid: str = "", uuid: str = "", psk: str = "", allow_console: bool = False,
                        without_login=(), apply: bool = False, card: str = "", hidden: bool = False, pages=None):
        return self._net_finish(super().network_connect(ssid=ssid, uuid=uuid, psk=psk, allow_console=allow_console,
                                                        without_login=without_login, apply=apply, card=card, hidden=hidden, pages=pages))

    def network_look_now(self, ask: bool = False):
        return self._net_finish(super().network_look_now(ask))

    def network_ap_off(self, *, remove: bool = False, apply: bool = False, warned: str | None = None):
        return self._net_finish(super().network_ap_off(remove=remove, apply=apply, warned=warned))

    def network_ap_now(self, apply: bool = False, *, ssid: str = "", psk: str = "", allow_console: bool = True,
                       without_login=(), card: str = "", pages=None):
        return self._net_finish(super().network_ap_now(apply, ssid=ssid, psk=psk, allow_console=allow_console,
                                                       without_login=without_login, card=card, pages=pages))

    def network_ap_on(self, apply: bool = False, *, ssid: str = "", psk: str = "", allow_console: bool = False,
                      without_login=(), card: str = "", pages=None):
        return self._net_finish(super().network_ap_on(apply, ssid=ssid, psk=psk, allow_console=allow_console,
                                                      without_login=without_login, card=card, pages=pages))

    def _source_folders(self) -> dict:
        """{path: the components whose source is there}, fixed by the manifest."""
        if self._sources is None:
            self._sources = {}
            for st in self.stacks():
                for comp in st.components:
                    if comp.source is not None:
                        self._sources.setdefault(str(self.paths.resolve_source(comp.source.path)), []).append(comp.id)
        return self._sources

    def _web_integration_proven(self) -> tuple[bool, str]:      # the core reads the console's systemd units
        return True, ""

    # --- the firewall of a box whose apply command ran once: its root-owned files are there (_DemoFs.exists) and its helper
    #     has verified the saved settings, whatever they are. So each save is in force at once; the status, the page and
    #     the gates are the core's. ---------------------------------------------------------------------------------
    def _fw_files(self) -> tuple:
        from lhpc.core import firewall
        wants = "/etc/systemd/system/{}.target.wants/{}"
        return (*self._fw_required_artifacts(), firewall.REQUEST_SOCKET,
                wants.format("multi-user", firewall.LOADER_UNIT), wants.format("timers", firewall.CHECKER_TIMER))

    def firewall_candidate(self, fwcfg=None) -> dict:
        cand = super().firewall_candidate(fwcfg)
        if fwcfg is None:
            self._fw_built = cand                    # the saved settings' rules, which the receipt below is for
        return cand

    def _fw_read_receipt(self, path=None):           # the core reads the helper's root-owned file
        from lhpc.core import firewall
        built = self._fw_built or self.firewall_candidate()       # built once per status: it takes a while in a browser
        return {"protocol": firewall.PROTOCOL_VERSION, "integration_rev": firewall.integration_rev(),
                "verdict": "verified", "detail": "", "intent_hash": firewall.intent_hash(built), "model_hash": "",
                "boot_id": "", "boottime": 0.0, "walltime": time.time(), "transitional": False, "foreign_tables": []}

    def _fw_receipt_fresh(self, receipt) -> bool:    # the core compares boot id and boot clock; a browser has neither
        return True

    def _fw_ap_live(self, iface: str, cidr: str) -> bool:      # the core reads the helper's snapshot
        fw = self.config().firewall
        return bool(fw.ap_enabled and (fw.ap_interface, fw.ap_cidr) == (iface, cidr))

    # --- the web server: nginx serves the config it loaded last, on that config's own `listen` lines, so a saved change that
    #     was not applied still reads as not applied. Its process is this one: the core asks whether the pid is alive. ------
    def _nginx_load(self) -> None:
        from lhpc.core import runtime_fs, webserver
        conf = runtime_fs.read_text_regular(self.paths, self.paths.under(*webserver.NGINX_CONF))
        self._nginx_listens = [(ip, int(port)) for ip, port in re.findall(r"^\s*listen ([\d.]+):(\d+)", conf, re.MULTILINE)]
        runtime_fs.atomic_write(self.paths, self.paths.under(*webserver.NGINX_PID), f"{os.getpid()}\n", 0o644)

    # --- simulated host metrics: make the System box LIVE. Feed synthetic RAW /proc text
    #     through the REAL parsers so the shape can never drift from the product; the browser
    #     derives rates from the growing counters between polls. -----------------------------
    def system_stats(self) -> dict:
        from lhpc.core import service_system as ss
        from lhpc.core import system_box

        from . import system_sim
        out: dict = {"ts": system_sim.ts()}
        out["cpu"] = ss.parse_proc_stat(system_sim.proc_stat())
        out["load"] = ss.parse_loadavg(system_sim.loadavg())
        out["net"] = ss.parse_net_dev(system_sim.net_dev())
        out["wifi"] = ss.parse_proc_wireless(system_sim.proc_wireless())
        out["uptime_s"] = ss.parse_uptime(system_sim.uptime())
        out.update(system_box.health_stats(self))    # _DemoFs.statvfs: one filesystem, as on a Pi's card
        out["info"] = self._host_info(self._system.fs)
        # The clock IS real (time.time() in the browser); reuse the product's own time row so
        # local/utc/tz render, degrading gracefully when the demo fs lacks the sync sources.
        try:
            out["time"] = self._time_state(self._system.fs)
        except Exception:
            pass
        return out

    def _power_stats(self, fs) -> dict:
        from . import system_sim
        return system_sim.power()

    def _host_info(self, fs) -> dict:
        from . import system_sim
        return system_sim.info()

    # --- auto-install and the binary channel, from the model: the demo models a Raspberry Pi 5 on Trixie (box H), whose
    #     binary target offers the manifest's prebuilt stacks; Pyodide's own platform (wasm32) is not a target. ---------
    def binary_target(self) -> str:                  # the core reads the CPU and /etc/os-release
        return "aarch64-trixie"

    def on_binary_channel(self, stack_id: str) -> bool:      # the core reads the binary receipt
        """An installed stack whose prebuilt binary this target is offered sits on the binary channel: the demo's install
        is the default one a box makes (binary where available, service_binary_channel default_channel). binary_covers
        and every binary gate read it."""
        return bool(self._d(stack_id)["installed"] and self.binary_available(stack_id)[0])

    def _inputs_current(self, comp) -> bool:                  # the core reads the build-input sidecars
        """A built component's build inputs are the ones it was built from (the demo builds nothing to drift)."""
        return self._d(self._sid(comp))["built"]

    def fetched_artifacts_present(self, target: str) -> bool:   # the core looks for a fetched package's files on disk
        return self._d(self._sid(target))["installed"]

    def _auto_install_stack_installed(self, st) -> bool:   # the core reads the source leaves
        return self._d(st.id)["installed"]

    def auto_install_mode(self) -> str:              # the core's three answers, from the model
        got = {self._d(st.id)["installed"] for st in self.stacks() if st.id != "loraham-pi-control"}
        return "update" if got == {True} else "install" if got <= {False} else "mixed"

    def _meshcore_running_role(self, inst=None):     # the core reads the generated config, which the demo never writes
        return self.meshcore_mode(inst)

    def _installed_version(self, sid, comp) -> tuple:
        """(source state, version) of an installed component, as a box's install leaves it: covered by its stack's
        prebuilt binary (binary_covers, the product's one primitive), BINARY "binary@<9 hex>"; else its
        manifest pin (the tag, else the short commit). The demo has no artifact index (no network), so the 9 hex
        are the manifest pin commit's, standing in for the artifact sha a box records (status.py:255-275)."""
        from lhpc.core.model import SourceState
        pin = comp.source
        if self.binary_covers(comp.id):
            return SourceState.BINARY, f"binary@{pin.pin_commit[:9]}"
        return SourceState.MATCH, pin.pin_tag or pin.pin_commit[:7]

    # --- self-update: one simulated view, the cached one a box's last check leaves (up to date, its identity checked),
    #     at the bundled build's own commit; both readers of the product's cached view take it. -------------------
    def _selfupdate_view(self) -> dict:
        import time

        from lhpc.core import selfupdate
        try:                                           # written by demo/tools/assemble.sh: the bundled HEAD
            from ._build import SHA
        except ImportError:
            SHA = ""
        v, now = selfupdate.status_view(self.paths), int(time.time())
        v.update({"is_git": True, "available": True, "head": SHA, "head_short": SHA, "branch": "main", "dirty": False,
                  "have_upstream": True, "upstream_error": "", "upstream_version": v.get("version", ""),
                  "upstream_head_short": SHA, "origin_canonical": True, "checked_at": now,
                  "origin_line": "updates from https://github.com/makrohard/loraham-pi-control.git",
                  "ver_color": "green", "commit_color": "green", "update_available": False,
                  "identity": {"ok": True, "status": "ok", "reason": "", "checked_at": now}})
        return v

    def self_update_status(self) -> dict:                      # footer, update panel
        return self._selfupdate_view()

    def controller_status(self):                              # the LHPC row
        d, v = super().controller_status(), self._selfupdate_view()
        if d is not None:
            d.update({k: v[k] for k in ("version", "head_short", "update_available", "identity", "origin_line")})
        return d

    def self_update_check(self):                              # the core runs `git fetch` (no network here)
        """"Check for updates": the simulated view's answer, as a box's up-to-date check flashes it."""
        v = self._selfupdate_view()
        return ActionResult(True, f"Up to date (simulated): the demo runs its bundled build. {v['origin_line']}", data=v)

    def source_check_view(self) -> dict:                      # read by stackupdates.verdicts
        """The cached freshness view a box's last "Check for updates" leaves: each installed component current, on the
        head and lane key the snapshot reads (stackupdates.effective_status honours an entry only on those)."""
        import time

        from lhpc.core import stackupdates
        from lhpc.core.model import SourceState
        view, lhpc = super().source_check_view(), stackupdates.lhpc_heads(self.paths)
        comps = dict(view.get("components") or {})
        for st in self.stacks():
            for comp in (st.components if self._d(st.id)["installed"] else ()):
                if comp.source is not None:
                    binary = self._installed_version(st.id, comp)[0] == SourceState.BINARY
                    comps[comp.id] = {"status": stackupdates.UP_TO_DATE, "local_head_at_check": comp.source.pin_commit,
                                      "lane_key": stackupdates.lane_key(self, comp, binary, lhpc)}
        return {"checked_at": view.get("checked_at") or int(time.time()), "components": comps}

    def _update_probe(self, comp, stable_target=None, planned=None) -> dict:     # the core asks git and the network
        from lhpc.core import stackupdates
        return self.source_check_view()["components"].get(comp.id) if self.is_installed(comp.id) else \
            {"status": stackupdates.UNKNOWN, "local_head_at_check": "", "lane_key": ""}

    def source_check(self, target: str = "") -> ActionResult:
        return self._simulated(super().source_check(target))

    def graywolf_upstream_check(self, target: str) -> ActionResult:              # its release list: _BoxCommands
        return self._simulated(super().graywolf_upstream_check(target))

    def _latest_release(self, url: str) -> str:
        repo = url.partition("/repos/")[2].removesuffix("/releases/latest")
        return next((self.fetched_version_state(st.id)["pinned"] for st in self.stacks()
                     if getattr(st.main_component, "release_repo", "") == repo), "")

    @staticmethod
    def _simulated(res: ActionResult) -> ActionResult:
        return dataclasses.replace(res, summary=f"{res.summary} (simulated)")

    def fetched_version_state(self, target: str) -> dict:     # the core reads the build marker a fetch writes
        r = super().fetched_version_state(target)
        if r and not r.get("installed") and self._d(self._sid(target))["installed"]:
            r = {**r, "installed": r.get("pinned", "")}       # an installed fetched stack is at its pin
        return r

    def auto_install_welcome(self):
        # A pre-provisioned demo box is never "fresh" — suppress the first-run
        # "Nothing is installed yet" banner (it reads the real filesystem, which the demo
        # does not populate; the model is the source of truth here).
        if any(isinstance(v, dict) and v.get("installed") for v in self._demo.values()):
            return None
        return super().auto_install_welcome()

    # --- Reboot / Shut down: a box with the reboot/shutdown authorization installed offers both (box H does); the
    #     demo answers them as simulated and its box keeps running. -------------------------------------------------
    def power_supported(self, kind: str | None = None) -> bool:        # the core asks logind
        return True

    def console_restart_supported(self) -> bool:                       # the core reads INVOCATION_ID
        return True

    def self_update_trigger(self, *, overwrite: bool = False, queue: bool = True, restart: bool = False):
        if not restart:
            return super().self_update_trigger(overwrite=overwrite, queue=queue)
        return ActionResult(True, "Restart requested (simulated) — the demo console keeps running.")

    def power_action(self, kind: str, apply: bool = False, client: str = ""):
        word = {"reboot": "reboot", "poweroff": "shut down"}.get(kind, kind)
        if not apply:                                                  # the product's own notes and warnings
            return ActionResult(True, f"{word.capitalize()} the box? (simulated in the demo)", details=super().power_action(kind).details)
        return ActionResult(True, f"{word.capitalize()} requested (simulated) — the demo box keeps running.")

    # --- the Time page: offered as on a box with the polkit rule; the questions are the product's, a click on yes and the
    #     switch are answered as simulated. --------------------------------------------------------------------------------
    def clock_supported(self) -> bool:                                 # the core asks polkit
        return True

    def clock_sync(self, on: bool):
        return ActionResult(True, f"NTP/GPS switched {'on' if on else 'off'} (simulated) — the demo box keeps its clock.")

    def clock_use(self, row: str, value: str = "", apply: bool = False):
        if not apply:
            return super().clock_use(row, value)
        return ActionResult(True, "The clock is set (simulated) — the demo box keeps its clock.")

    # --- lifecycle actions: mutate the model, honouring apply (apply=False is a dry run) --
    def install(self, stack_id=None, apply: bool = False, source: str = "pinned", **k):
        sid = self._sid(stack_id)
        if not sid:
            return ActionResult(False, "Pick a stack to install.")
        if self.stack(sid) is None:
            return self._unknown_stack(sid)
        if apply:
            self._d(sid)["installed"] = True
        return ActionResult(True, f"Installed {sid} (simulated)." if apply
                            else f"Would install {sid} (simulated).")

    def build(self, target: str, apply: bool = False, **k):
        sid = self._sid(target)
        d = self._d(sid)
        if not d["installed"]:
            return ActionResult(False, f"{sid} is not installed yet.")
        if apply:
            d["built"] = True
        return ActionResult(True, f"Built {sid} (simulated)." if apply
                            else f"Would build {sid} (simulated).")

    def _bandswitchable(self, sid) -> tuple:
        """The bands a band-switchable stack MAY run on (e.g. kiss/graywolf/meshtastic on
        ('433','868')); () for a fixed-band stack."""
        mc = getattr(self.stack(sid), "main_component", None) if self.stack(sid) else None
        return tuple(getattr(mc, "bands", None) or ()) if mc else ()

    def _band(self, sid) -> str:
        """The radio band a stack occupies (the resource that allows only ONE running stack at
        a time). A band-SWITCHABLE stack occupies the band it was STARTED with (persisted in the
        model); otherwise the main component's declared band. '' for band-less stacks."""
        rb = self._d(sid).get("band")               # the band this stack was started on
        if rb in known_bands.ALL:
            return rb
        mc = getattr(self.stack(sid), "main_component", None) if self.stack(sid) else None
        if mc is None:
            return ""
        b = getattr(mc, "band", None)
        if not b:
            bands = getattr(mc, "bands", None) or []
            b = bands[0] if bands else None
        return b or ""

    def _launch_bands_of(self, stack_id: str) -> set:
        """Override the core's launch bands (the demo writes no instance records): a RUNNING
        stack's band is the one recorded in the model. launch_band and the dashboard's
        _effective_band read this to PLACE the stack under a radio, so it must agree with the
        band our lifecycle used (else graywolf shows under 433 while the daemon is up on 868)."""
        d = self._d(self._sid(stack_id))
        rb = d.get("band")
        return {rb} if (d.get("running") and rb in known_bands.ALL) else set()

    def _band_owners(self, sid, band=None) -> list:
        """Running stacks that COMPETE for `band` (default: the target's band) — the ones a
        start must stop. Excludes the daemon, the target, and the target's own dependencies: a
        provider reached RF THROUGH (e.g. the KISS TNC under graywolf) shares the band but is a
        partner, not a rival (lhpc's _radio_competitors filter)."""
        band = self._band(sid) if band is None else band
        if not band:
            return []
        partners = set(self._dep_stacks(sid))
        return [o for o in self._demo
                if o not in (sid, "daemon") and o not in partners
                and self._d(o)["running"] and self._band(o) == band]

    def _dep_stacks(self, sid) -> list:
        """Stack ids this stack must have RUNNING (its components' `depends_on`, resolved to
        stacks) — e.g. graywolf -> the KISS TNC. The daemon is excluded (a running band-stack
        brings it up via _daemon_up_on); self is excluded."""
        s = self.stack(sid)
        if s is None:
            return []
        out: list = []
        for c in getattr(s, "components", []) or []:
            for dep in getattr(c, "depends_on", None) or ():
                dsid = self._sid(dep)
                if dsid and dsid not in (sid, "daemon") and dsid not in out:
                    out.append(dsid)
        return out

    def _dependents(self, sid) -> list:
        """RUNNING stacks that depend on `sid` (reverse of _dep_stacks) — e.g. graywolf on
        the KISS TNC. Stopping/uninstalling a provider must take these down too."""
        return [o for o in list(self._demo)
                if o != sid and self._d(o)["running"] and sid in self._dep_stacks(o)]

    def _deps_needing_start(self, sid, band) -> list:
        """The dependency stacks a start on `band` must (re)start: one that is not running, OR
        a band-switchable one running on the WRONG band (it must MOVE onto the parent's band —
        graywolf 868 must not leave its KISS TNC on 433)."""
        out = []
        for dep in self._dep_stacks(sid):
            dep_band = band if band in self._bandswitchable(dep) else ""
            dd = self._d(dep)
            if not dd["running"] or (dep_band and self._band(dep) != dep_band):
                out.append(dep)
        return out

    def _require_and_start_deps(self, sid, apply, band="", stop_owners=False):
        """SHARED by start + restart: the dependency chain must be SATISFIABLE — return an
        error ActionResult if a dependency is absent, unbuilt, or (on apply) fails to start —
        else start (or MOVE onto `band`) each dependency that needs it. Returns
        (error_or_None, started_list)."""
        for dep in self._dep_stacks(sid):
            dd = self._d(dep)
            if not dd["installed"]:
                return ActionResult(False, f"Cannot start {sid}: its dependency '{dep}' "
                                    "is not installed."), []
            if not dd["built"]:
                return ActionResult(False, f"Cannot start {sid}: its dependency '{dep}' "
                                    "is not built."), []
        started: list = []
        if apply:
            for dep in self._deps_needing_start(sid, band):
                dep_band = band if band in self._bandswitchable(dep) else ""
                r = self.start(dep, apply=True, band=dep_band,   # start re-persists the band -> moves it
                               stop_owners=stop_owners)
                if not r.ok:
                    for s in started:              # roll back this call's partial starts
                        self._mark_stopped(s)
                    return ActionResult(False, f"Cannot start {sid}: its dependency "
                                        f"'{dep}' failed to start ({r.summary})."), []
                started.append(dep)
        return None, started

    def _band_takeover(self, sid, band, apply, k):
        """The product's stop-owners contract for a start/restart onto `band`: (refusal or None,
        plan data). Without `stop_owners` an apply never takes the band from a running owner; the
        plan names the owners as `blockers`, so the web asks first."""
        owners = self._band_owners(sid, band)
        if apply and owners and not (k or {}).get("stop_owners"):
            return ActionResult(False, f"Cannot run '{sid}': {', '.join(owners)} must be stopped "
                                "first.", next_commands=[f"lhpc stack stop {o}" for o in owners]), {}
        return None, ({"blockers": [{"resource": f"loraham.radio.{band}", "holder_stack": o,
                                     "holder": o} for o in owners]} if owners else {})

    def _cascade_targets(self, sid) -> list:
        """SHARED by uninstall + clean — the RUNNING stacks taken down when `sid` goes
        away: every band-stack for the daemon (it owns the whole radio), else the TRANSITIVE
        closure of dependents (a dependent's own dependents lose their indirect provider too)."""
        if sid == "daemon":
            return self._running_on_bands(known_bands.ALL)
        out, seen, frontier = [], {sid}, [sid]
        while frontier:
            for dep in self._dependents(frontier.pop()):
                if dep not in seen:
                    seen.add(dep)
                    out.append(dep)
                    frontier.append(dep)
        return out

    def start(self, target: str, apply: bool = False, params=None, **k):
        sid = self._sid(target)
        d = self._d(sid)
        if not d["installed"]:
            return ActionResult(False, f"{sid} is not installed yet.")
        # An unbuilt stack must not start (mirrors the real unbuilt-components gate).
        if sid != "daemon" and not d["built"]:
            return ActionResult(False, f"{sid} needs building before it can run.")
        # An optional component starts on its own, inside its running stack (_run_optional).
        raw = str(getattr(target, "id", target) or "")
        if raw and raw != sid and self.stack(sid) is not None:
            comp = self.stack(sid).component(raw)
            if comp is not None and getattr(comp, "optional", False):
                return self._run_optional(sid, raw, True, apply)
        if sid == "daemon":
            bands = self._daemon_start_bands(k)
            if apply:
                self._set_dbands(self._dbands() | set(bands))
                self._write_logs()
            verb = "Started" if apply else "Would start"
            return ActionResult(True, f"{verb} the daemon on "
                                f"{' + '.join(bands)} MHz (simulated).")
        # The band this start TARGETS: the selector for a band-switchable stack, else the
        # stack's current/declared band. Resolved for BOTH the dry run and apply so the confirm
        # preview reasons about the SAME radio Apply will use (persist only on apply). Starting
        # graywolf on 868 must not touch 433 — plan or apply.
        req_band = self._req_band(k)
        # The production identity gate on the saved configuration: no resolvable callsign or
        # node name refuses the start, and the web sends the visitor to the Settings row.
        if (refused := self._identity_refusal(sid, self._launch_band_hint(sid, req_band),
                                              "start")) is not None:
            return refused
        if (refused := radio_start.power_refusal(self, sid, "start", k.get("inst"))) is not None:
            return refused
        band = req_band if req_band in self._bandswitchable(sid) else self._band(sid)
        refused, plan_data = self._band_takeover(sid, band, apply, k)   # before ANY mutation
        if refused is not None:
            return refused
        # Full-stack: the dependency chain (graywolf needs the KISS TNC, etc.) must be
        # SATISFIABLE — refuse the parent if a required provider is absent, unbuilt, or fails to
        # start; a band-switchable provider follows the parent onto its band (moved if running
        # on the wrong one).
        err, started_deps = self._require_and_start_deps(sid, apply, band,
                                                         bool((k or {}).get("stop_owners")))
        if err:
            return err
        if apply and band in known_bands.ALL:         # committed only once the dependencies hold (a refused start
            d["band"] = band                         # keeps the band it had)
        pending = started_deps if apply else self._deps_needing_start(sid, band)
        owners = self._band_owners(sid, band)          # competitors on the TARGET band
        if apply:
            # One stack per radio band: stop whoever currently holds it (lhpc's stop-owners),
            # so e.g. starting meshcom stops a running graywolf on 433 first.
            for o in owners:
                self._mark_stopped(o)
            self._mark_started(sid, band)
        note = ""
        if started_deps:
            note += f" (also started {', '.join(started_deps)})"
        elif pending and not apply:
            note += f" (will also start {', '.join(pending)})"
        if owners:
            who = ", ".join(owners)
            note += (f" (stopped {who} on band {band})" if apply
                     else f" (will stop {who} on band {band} — one stack per band)")
        verb = "Started" if apply else "Would start"
        if apply:
            self._write_logs()
        return ActionResult(True, f"{verb} {sid} (simulated).{note}",
                            data={} if apply else plan_data)

    def _running_on_bands(self, bands) -> list:
        """Running non-daemon stacks whose band is in `bands` (they use that radio)."""
        return [o for o in list(self._demo)
                if o != "daemon" and self._d(o)["running"] and self._band(o) in bands]

    def _run_optional(self, sid, cid, on: bool, apply: bool):
        """Run (`on`) or Stop optional part `cid` of stack `sid`, as the card's own Run/Stop does: it runs only inside its
        running stack (a box starts it as a process of that instance)."""
        d = self._d(sid)
        if on and not d["running"]:
            return ActionResult(False, f"'{cid}' runs inside {sid}: start {sid} first.")
        if apply:
            d["opt"] = sorted(set(d["opt"]) | {cid}) if on else [x for x in d["opt"] if x != cid]
            if on:
                self._write_logs()
        verb = ("Started" if on else "Stopped") if apply else ("Would start" if on else "Would stop")
        return ActionResult(True, f"{verb} {cid} (simulated).")

    def stop(self, target: str, apply: bool = False, **k):
        sid = self._sid(target)
        # An optional component stops on its own; its stack keeps running (_run_optional).
        raw = str(getattr(target, "id", target) or "")
        if raw and raw != sid and self.stack(sid) is not None:
            comp = self.stack(sid).component(raw)
            if comp is not None and getattr(comp, "optional", False):
                return self._run_optional(sid, raw, False, apply)
        if sid == "daemon":
            b = self._req_band(k)
            # The daemon is 'up' on a band via an explicit start OR a stack running there.
            # Stopping it takes those bands down — which means CASCADING to the stacks on them
            # (they lose the radio), or the daemon view would keep reading reachable.
            served = sorted(self._dbands() | {self._band(o) for o in self._running_on_bands(known_bands.ALL)})
            bands = [b] if b in known_bands.ALL else served
            cascaded = self._running_on_bands(bands)
            if apply:
                self._set_dbands(self._dbands() - set(bands))
                for o in cascaded:
                    self._mark_stopped(o)
            verb = "Stopped" if apply else "Would stop"
            note = f" (also stopped {', '.join(cascaded)})" if cascaded else ""
            if not bands:                           # nothing was served — don't claim "all bands"
                return ActionResult(True, "The daemon is not serving any band (nothing to stop).")
            return ActionResult(True,
                                f"{verb} the daemon on {' + '.join(bands)} MHz{note} (simulated).")
        dependents = self._dependents(sid)          # stacks that lose their provider
        if apply:
            self._mark_stopped(sid)
            for dep in dependents:
                self._mark_stopped(dep)
        note = ""
        if dependents:
            note = (f" (also stopped {', '.join(dependents)})" if apply
                    else f" (will also stop dependents: {', '.join(dependents)})")
        return ActionResult(True, (f"Stopped {sid} (simulated).{note}" if apply
                                   else f"Would stop {sid} (simulated).{note}"))

    def restart(self, target: str, apply: bool = False, params=None, **k):
        sid = self._sid(target)
        d = self._d(sid)
        if not d["installed"]:
            return ActionResult(False, f"{sid} is not installed yet.")
        if sid != "daemon" and not d["built"]:
            return ActionResult(False, f"{sid} needs building before it can run.")
        # An optional part is not restarted on its own: the demo restarts stacks (a part's own Stop and Run are
        # _run_optional).
        raw = str(getattr(target, "id", target) or "")
        if raw and raw != sid and self.stack(sid) is not None:
            comp = self.stack(sid).component(raw)
            if comp is not None and getattr(comp, "optional", False):
                return ActionResult(False, f"'{raw}' is an optional component — the demo "
                                    "restarts stacks, not individual optional parts.")
        if sid == "daemon":
            bands = self._daemon_start_bands(k)
            if apply:
                self._set_dbands(self._dbands() | set(bands))
                self._write_logs()
            verb = "Restarted" if apply else "Would restart"
            return ActionResult(True, f"{verb} the daemon on "
                                f"{' + '.join(bands)} MHz (simulated).")
        # restart brings the FULL stack back with start's dependency check: refuse if a dependency is absent,
        # unbuilt, or won't start. The band selector counts too (dry run + apply).
        req_band = self._req_band(k)
        if (refused := self._identity_refusal(sid, self._launch_band_hint(sid, req_band),
                                              "restart")) is not None:
            return refused
        if (refused := radio_start.power_refusal(self, sid, "restart", k.get("inst"))) is not None:
            return refused
        band = req_band if req_band in self._bandswitchable(sid) else self._band(sid)
        refused, plan_data = self._band_takeover(sid, band, apply, k)   # before ANY mutation
        if refused is not None:
            return refused
        err, started_deps = self._require_and_start_deps(sid, apply, band,
                                                         bool((k or {}).get("stop_owners")))
        if err:
            return err
        if apply and band in known_bands.ALL:         # committed only once the dependencies hold (a refused start
            d["band"] = band                         # keeps the band it had)
        pending = started_deps if apply else self._deps_needing_start(sid, band)
        if apply:
            for o in self._band_owners(sid, band):
                self._mark_stopped(o)
            self._mark_started(sid, band)
        note = (f" (also started {', '.join(pending)})" if (apply and pending)
                else (f" (will also start {', '.join(pending)})" if pending else ""))
        if apply:
            self._write_logs()
        return ActionResult(True, f"Restarted {sid} (simulated).{note}" if apply
                            else f"Would restart {sid} (simulated).{note}",
                            data={} if apply else plan_data)

    def spawn_web_job(self, op: str, target: str, source: str = "pinned", pins: str = ""):
        """The web routes install/build/test through here as DETACHED jobs, which Pyodide cannot run. Run the
        simulated op SYNCHRONOUSLY and return the (None, 'blocked', reason) shape, so the web
        flashes the real result and returns to the stack instead of an empty live-log view."""
        fn = {"install": lambda: self.install(target, apply=True, source=source),
              "build": lambda: self.build(target, apply=True),
              "test": lambda: self.test(target, apply=True)}.get(op)
        if fn is None:
            return None, "blocked", f"{op} is not simulated in the demo."
        return None, "blocked", fn().summary

    def spawn_auto_install_job(self, selection: dict) -> tuple:
        """Install Stacks: the detached run in production; here each selected stack is installed and built in the model
        at once, in the (None, message) shape the web flashes. The route has checked the selection."""
        done = [st.id for st, _work in self._auto_install_scope() if (selection.get(st.id) or {}).get("install")]
        for sid in done:
            for step in (self.install, self.build):
                if not (res := step(sid, apply=True)).ok:
                    return None, res.summary
        return None, f"Installed and built {', '.join(done)} (simulated)." if done else "no stacks selected"

    def spawn_start_job(self, op: str, target: str, band: str = "", stop_owners: bool = False,
                        cascade: bool = False, rid: str = "", plan_hash: str | None = None,
                        join: bool = False):   # the core's signature
        """The web Start/Restart is a DETACHED job in production; Pyodide cannot spawn one, so run
        the simulated operation synchronously and return the `blocked` shape with the real summary
        (the web flashes it and returns to the stack). A Connect (`join`) saves its intent first and
        drops it on a failed start, as the core's job does."""
        from lhpc.core import commands, reticulum_members
        inst = commands.Instance(rid) if rid else None
        if join:
            ok, why = reticulum_members.save_join(self, target, inst)
            if not ok:
                return None, "blocked", f"Cannot connect {target}@{rid}: {why}"
        res = self.run_action(op, target, apply=True, stop_owners=stop_owners,
                              band=band or self._req_band({"inst": inst} if rid else {}),
                              cascade=cascade)
        if join and not res.ok:
            reticulum_members.drop_join(self, inst)
        return None, "blocked", res.summary

    # The remaining visible actions SIMULATE against the model too: the production methods have no filesystem or
    # process to act on here. Uninstall and clean change the in-memory model so the dashboard reflects it, honouring
    # `apply`; update and test only answer.
    def uninstall(self, target: str, apply: bool = False, **k):
        sid = self._sid(target)
        dependents = self._cascade_targets(sid)     # daemon -> all band-stacks; else dependents
        if apply:
            d = self._d(sid)
            d["installed"] = d["built"] = False
            self._mark_stopped(sid)
            for dep in dependents:
                self._mark_stopped(dep)
            if sid == "daemon":
                self._set_dbands(set())
        note = ""
        if dependents:                              # preview the cascade on the dry-run too
            note = (f" (also stopped {', '.join(dependents)})" if apply
                    else f" (will also stop {', '.join(dependents)})")
        return ActionResult(True, f"Uninstalled {sid} (simulated).{note}" if apply
                            else f"Would uninstall {sid} (simulated).{note}")

    def update(self, target: str, apply: bool = False, source: str = "pinned", **k):
        sid = self._sid(target)
        d = self._d(sid)
        if not d["installed"]:
            return ActionResult(False, f"{sid} is not installed yet.")
        # A real update fetches new source but leaves the CURRENT build running until it is rebuilt + restarted,
        # so it keeps built=True (else build_snapshot shows it running while restart refuses it as unbuilt). The
        # demo has no "source differs" state, so update is a no-op with a note.
        return ActionResult(True, f"Updated {sid} (simulated) — rebuild + restart to apply." if apply
                            else f"Would update {sid} (simulated).")

    def clean(self, target: str, apply: bool = False, purge: bool = False, **k):
        sid = self._sid(target)
        # Cleaning removes the build (and stops the stack), so its running dependents lose
        # their provider — cascade them down too, same as stop/uninstall. Cleaning the daemon
        # takes the whole radio away.
        dependents = self._cascade_targets(sid)
        if apply:
            d = self._d(sid)
            d["built"] = False
            self._mark_stopped(sid)
            if purge:
                d["installed"] = False
            for dep in dependents:
                self._mark_stopped(dep)
            if sid == "daemon":
                self._set_dbands(set())
        note = ""
        if dependents:                              # preview the cascade on the dry-run too
            note = (f" (also stopped {', '.join(dependents)})" if apply
                    else f" (will also stop {', '.join(dependents)})")
        done, plan = ("Purged", "purge") if purge else ("Cleaned", "clean")
        return ActionResult(True, f"{done} {sid} (simulated).{note}" if apply
                            else f"Would {plan} {sid} (simulated).{note}")

    def test(self, target: str, apply: bool = False, tx: bool = False, **k):
        sid = self._sid(target)
        if not self._d(sid)["installed"]:
            return ActionResult(False, f"{sid} is not installed yet.")
        kind = "TX self-test" if tx else "self-test"
        # Truthful: there is no real radio in the browser, so nothing is transmitted/measured.
        return ActionResult(True, f"{kind} for {sid} is simulated — no real radio, "
                            "nothing was transmitted or measured.")
