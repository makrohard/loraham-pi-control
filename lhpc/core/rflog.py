"""RF logs: the registry behind the log page, its switches and Clear, and `lhpc rflog`.

A stack's own process writes one line per frame the radio heard or sent; meshtasticd writes its native per-packet JSON
trace instead. `logs/<job>` is an RF log when `by_job` finds it: a REGISTRY job or a radio's own `<rid>/<file>`.
Graywolf is a proxy: its entry holds the kiss-owned switch and file, because the TNC is where its frames cross the
radio boundary. `rf_log` is each instance's own setting (in its `<sid>@<rid>.toml`).
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass

from . import commands, config, runtime_fs, utcstamp
from .config import ConfigError
from .paths import PathContainmentError
from .service_base import ActionResult

RF_LOG_PARAM = "rf_log"
RADIO_FILE = "rf-daemon.log"
# a radio's own RF log one level under logs/: the daemon's, or a listed instance's
RADIO_JOB = re.compile(rf"({commands.RID_PATTERN})/(rf-daemon|rf-kiss|rf-meshcore|rf-meshcom|rf-meshtastic|rf-reticulum)\.log")
GROUP = "RF-Logs"
ON, OFF = "on", "off"
MAX_BYTES = 5 * 1024 * 1024         # the writers' cap; LHPC applies it to meshtastic itself
PREVIOUS_SUFFIX = ".1"              # the one retained previous segment: <job>.1

# The meshtastic derivation: the public switch sets a HIDDEN `Logging.TraceFile` file param.
MESHTASTIC_TRACE_PARAM = "trace_file"


@dataclass(frozen=True)
class Entry:
    surface: str          # the stack name the log page and `lhpc rflog` use
    owner: str            # the stack whose config store holds the switch
    writer: str           # the component that writes the file; its run state is the badge
    key: str              # the switch's bundle key on the owner: run `rf_log` / file `file_rf_log`
    jobs: tuple           # ((band, job), …) — band "" for a single file
    native: bool = False  # the process's own trace (meshtasticd): LHPC rolls it opportunistically
    per_radio: bool = False  # the file is the radio's, `<rid>/rf-daemon.log`; no `jobs` of its own
    decoder: str = ""     # the offline decoder that can open this log's encrypted payloads ("" = plaintext)

    @property
    def kind(self) -> str:
        return "file" if self.key.startswith("file_") else "run"

    def job(self, band: str = "") -> str | None:
        """The job for `band` ("" for a single-file entry); None when the band does not fit."""
        for b, j in self.jobs:
            if b == (band or ""):
                return j
        return None

    @property
    def instanced(self) -> bool:
        """Whether a listed instance's file is its own `<rid>/<file>` (RADIO_JOB names it). Not the daemon's (per_radio)."""
        return not self.per_radio and bool(self.jobs) and RADIO_JOB.fullmatch(f"r1/{self.job()}") is not None

    def radio_job(self, rid) -> str | None:
        """The radio's own job `<rid>/rf-daemon.log`; None when `rid` is no r1..r99 or the entry is not per radio."""
        if self.per_radio and commands.is_rid(rid):
            return f"{rid}/{RADIO_FILE}"
        return None


REGISTRY: tuple[Entry, ...] = (
    # the daemon's files are per radio: a band file (rf-daemon-<band>.log) is no registered RF log
    Entry("daemon", "daemon", "loraham-daemon", "rf_log", (), per_radio=True),
    Entry("graywolf", "kiss", "loraham-kiss-tnc", "rf_log", (("", "rf-kiss.log"),)),
    Entry("meshcom", "meshcom", "meshcom-bridge", "rf_log", (("", "rf-meshcom.log"),)),
    Entry("meshtastic", "meshtastic", "meshtastic", "rf_log", (("", "rf-meshtastic.log"),),
          native=True, decoder="meshtastic"),
    Entry("meshcore", "meshcore", "meshcore-node", "file_rf_log", (("", "rf-meshcore.log"),),
          decoder="meshcore"),
    Entry("reticulum", "reticulum", "rns", "file_rf_log", (("", "rf-reticulum.log"),),
          decoder="reticulum"),
)


def entry(surface: str) -> Entry | None:
    return next((e for e in REGISTRY if e.surface == surface), None)


def by_job(job: str) -> tuple[Entry, str] | None:
    """(entry, band) for a registered job, (entry, rid) for a radio's own `<rid>/<file>` (a fullmatch of
    RADIO_JOB), else None — the viewer/Clear authorization."""
    for e in REGISTRY:
        for band, j in e.jobs:
            if j == job:
                return e, band
    m = RADIO_JOB.fullmatch(job) if isinstance(job, str) else None
    if m:
        name = job.partition("/")[2]
        e = next((x for x in REGISTRY if (x.per_radio and name == RADIO_FILE) or (not x.per_radio and x.job() == name)), None)
        if e is not None:
            return e, m.group(1)
    return None


PRESENT, ABSENT, UNKNOWN = "present", "absent", "unknown"


def radio_dir_state(paths, job: str) -> str:
    """A radio job's directory `logs/<rid>` is PRESENT (a real directory inside the runtime root), ABSENT (nothing
    there) or UNKNOWN (a symlink, a file, a containment refusal or another error). PRESENT for a job without that
    level."""
    import os
    import stat
    m = RADIO_JOB.fullmatch(job) if isinstance(job, str) else None
    if not m:
        return PRESENT
    logs = paths.runtime_root / "logs"
    try:                                                 # logs/ itself first, before anything is looked up under it
        top = os.lstat(logs)
    except FileNotFoundError:
        return ABSENT
    except Exception:
        return UNKNOWN
    if not stat.S_ISDIR(top.st_mode):                    # a link (or a file): judged by where it leads
        try:
            target = paths.under("logs")
        except Exception:
            return UNKNOWN
        if not os.path.isdir(target):                    # dangling, or not a directory
            return UNKNOWN
    try:
        st = os.lstat(logs / m.group(1))
    except FileNotFoundError:
        return ABSENT
    except Exception:                                    # unreadable (EACCES, ELOOP, ENOTDIR above, …)
        return UNKNOWN
    if not stat.S_ISDIR(st.st_mode):
        return UNKNOWN                                   # a symlink or a file is never this radio's directory
    try:
        paths.under("logs", m.group(1))                  # and it stays inside the runtime root
    except Exception:
        return UNKNOWN
    return PRESENT


def radio_dir_ok(paths, job: str) -> bool:
    """Only a PRESENT directory is listed or read (radio_dir_state)."""
    return radio_dir_state(paths, job) == PRESENT


def resolve_job(surface: str, rid: str = "") -> tuple[Entry, str]:
    """(entry, job) for a CLI surface and radio (`<stack>@<rid>`): the daemon's file and an instance's are the radio's
    `<rid>/<file>`. Raises ValueError with the reason when there is none. Reads no file."""
    e = entry(surface)
    if e is None:
        raise ValueError(f"'{surface}' has no RF log")
    job = e.radio_job(rid) if e.per_radio else (f"{rid}/{e.job()}" if rid else e.job())
    per_instance = e.per_radio or e.instanced
    if not rid and per_instance:
        raise ValueError(f"'{surface}' logs per radio: name one, lhpc rflog {surface}@<rid>")
    if job is None or (rid and not commands.is_rid(rid)):
        raise ValueError(f"'{surface}@{rid}' has no RF log" if rid else f"'{surface}' has no RF log")
    return e, job


def previous(job: str) -> str:
    return job + PREVIOUS_SUFFIX


def is_switch_key(key: str) -> bool:
    """A persisted key that IS the switch, in any of its shapes: flat run `rf_log`, flat file
    `file_rf_log`, or component-scoped `__r__<comp>__rf_log` / `__f__<comp>__rf_log`."""
    return key in (RF_LOG_PARAM, f"file_{RF_LOG_PARAM}") or key.endswith(f"__{RF_LOG_PARAM}")


def switch_key(stack_id: str) -> str:
    """The owner stack's FLAT band-less key for the switch (run or file form per its manifest)."""
    for e in REGISTRY:
        if e.owner == stack_id:
            return e.key
    return RF_LOG_PARAM


def switch_default(stacks, stack_id: str) -> str:
    """The manifest-declared default of an owner stack's switch ("on" unless the manifest
    says otherwise; "on" for a stack without the param, so a missing key never reads as off)."""
    for s in stacks:
        if s.id != stack_id:
            continue
        for c in s.components:
            for p in c.run_params:
                if p.name == RF_LOG_PARAM:
                    return p.default or ON
            if c.config_file:
                for p in c.config_file.params:
                    if p.name == RF_LOG_PARAM:
                        return p.default or ON
    return ON


def is_on(value) -> bool:
    return str(value or "").strip().lower() != OFF


def meshtastic_trace_file(runtime: str, on: bool, rid: str = "") -> str:
    """meshtasticd's `Logging.TraceFile`: the path of the registry job when the switch is on (with `rid` that
    radio's own, logs/<rid>/rf-meshtastic.log), "" when off."""
    e = entry("meshtastic")
    return f"{runtime}/logs/{rid + '/' if rid else ''}{e.job()}" if (on and e is not None) else ""


# --- records: the line contract parsed once, server-side ------------------------------------
# A record is what the log page's table and the decoders work on. Every record carries `key`, the
# hash of its raw line: the decoders echo it (N in, N out, keys matching), and the decoded-result
# cache is keyed by it — so a line is the same record wherever it sits (live file, `.1`, after a
# copy-truncate), and no rotation state is needed anywhere.

_LINE_RE = re.compile(
    r"^(?P<ts>\S+) (?P<dir>RX|TX) rssi=(?P<rssi>-?[\d.]+|-) snr=(?P<snr>-?[\d.]+|-) len=(?P<len>\d+)"
    r"(?: outcome=(?P<outcome>\S+))?(?: band=(?P<band>\S+))?(?: tnc2=\"(?P<tnc2>[^\"]*)\")?"
    r" hex=(?P<hex>[0-9a-f]*) ascii=\"(?P<ascii>.*)\"$")


def record_key(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8", "surrogateescape")).hexdigest()[:32]


def _num(text):
    if text in (None, "", "-"):
        return None
    try:
        v = float(text)
    except (TypeError, ValueError, OverflowError):
        return None
    return v if math.isfinite(v) else None


def _int(v) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError, OverflowError):
        return 0


def parse_line(line: str) -> dict:
    """One RF-log line -> one record (pure). The common contract (five writers) and meshtastic's
    JSON object both map onto the same keys; anything else is `{"key", "raw"}` only — shown as a
    raw line, never dropped and never an exception."""
    raw = line.rstrip("\n")
    rec = {"key": record_key(raw), "raw": raw}
    m = _LINE_RE.match(raw)
    if m:
        g = m.groupdict()
        rec.update({"ts": g["ts"], "dir": g["dir"], "rssi": _num(g["rssi"]), "snr": _num(g["snr"]),
                    "len": _int(g["len"]), "outcome": g["outcome"] or "", "band": g["band"] or "",
                    "summary": g["tnc2"] or "", "hex": g["hex"], "ascii": g["ascii"]})
        return rec
    if raw.startswith("{"):
        try:
            obj = json.loads(raw)
        except (ValueError, RecursionError):
            return rec
        if not isinstance(obj, dict):
            return rec
        ts = obj.get("timestamp")
        try:
            iso = utcstamp.stamp(int(ts)) if ts else ""
        except (TypeError, ValueError, OverflowError, OSError):
            iso = ""

        def node(v):
            try:
                v = int(v)
            except (TypeError, ValueError, OverflowError):
                return ""
            return "^all" if v == 0xFFFFFFFF else ("local" if v == 0 else f"!{v:08x}")
        rec.update({"ts": iso, "dir": "RX" if "rssi" in obj else "TX",
                    "rssi": _num(obj.get("rssi")), "snr": _num(obj.get("snr")),
                    "len": _int(obj.get("size")), "outcome": "", "band": "",
                    "summary": f"{node(obj.get('from'))} \u2192 {node(obj.get('to'))}".strip(),
                    "hex": str(obj.get("bytes") or "").lower(), "ascii": ""})
    return rec


def parse_lines(lines) -> list:
    return [parse_line(ln) for ln in lines]


@dataclass(frozen=True)
class Job:
    key: str              # the radio id
    job: str              # the job under logs/
    label: str


def list_jobs(radios) -> tuple:
    """The daemon's RF-log jobs to list: one per enabled radio, in numeric id order
    ("daemon r1 (433)"). Pure: the caller reads the hardware list."""
    e = next(x for x in REGISTRY if x.per_radio)
    return tuple(Job(r.id, e.radio_job(r.id), f"{e.surface} {r.id} ({r.band})")
                 for r in sorted(radios, key=lambda r: commands.rid_number(r.id)) if r.enabled and e.radio_job(r.id))


def prune_targets(entries, keep_rule) -> list:
    """The names among `entries` a job-log prune may delete: neither a registered RF log (`by_job`) nor one that
    `keep_rule(name)` keeps. The caller deletes."""
    return [n for n in entries if by_job(n) is None and not keep_rule(n)]


# --- a listed instance's own RF log ---------------------------------------------------------

def log_runs(svc, e, rid: str) -> bool:
    """The RF log badge of a listed instance's own log `<rid>/rf-<x>.log`: whether its writer runs as that instance."""
    from . import instances
    inst, why = instances.copy_of(svc, e.owner, rid)
    comp = svc.stack(e.owner).component(e.writer) if svc.stack(e.owner) else None
    return not why and comp is not None and instances.instance_runs(svc, comp, inst, inst.band)


_LAST_RX_LINES = 10_000             # more lines than the tail's bytes hold: the bytes are the bound
_NO_SIGNAL = -327.68                # what the daemon writes for an RSSI or SNR it does not have (FSK has no SNR)


def last_rx(svc, rid: str, stats) -> dict | None:
    """The RSSI and SNR of the last frame radio `rid`'s running daemon received, `{"rssi": -67, "snr": 13}` in whole
    numbers (snr None without one), from its RF log; None when that is not known. `stats` is the daemon's STATS answer.
    The file also keeps earlier runs, so nothing is read before this run counted a frame, nor while the switch is off
    or changed since the daemon's start, nor when the marker that says so does not read. Only `runtime_fs.tail`'s bytes
    are searched, and not the previous segment."""
    e = entry("daemon")
    if _int(stats.get("RX")) < 1:
        return None
    try:
        on = is_on(svc._resolved_param_value(e.owner, e.kind, e.writer, RF_LOG_PARAM, "", inst=commands.Instance(rid)))
        marker = svc.restart_required(f"{e.owner}@{rid}") or {}
        if not on or marker.get("unsafe") or RF_LOG_PARAM in (marker.get("params") or []):
            return None
        lines = runtime_fs.tail(svc._paths, svc._rflog_path(e.radio_job(rid)), _LAST_RX_LINES)
    except (ConfigError, PathContainmentError):          # an unreadable settings file, or logs/<rid> is no real directory
        return None
    rx = next((r for ln in reversed(lines) if ln.split(" ", 2)[1:2] == ["RX"] and "rssi" in (r := parse_line(ln))), None)
    if rx is None or rx["rssi"] in (None, _NO_SIGNAL):
        return None
    return {"rssi": round(rx["rssi"]), "snr": None if rx["snr"] in (None, _NO_SIGNAL) else round(rx["snr"])}


def meshtastic_decode_args(svc, rid: str = "") -> list:
    """The Meshtastic RF decoder's prefs: the instance's own node's (state/<rid>/meshtasticd/prefs, its `-d` dir,
    manifest `state/{instance_dir}meshtasticd`); without a radio, the stack's."""
    own = (rid,) if rid else ()
    return ["--prefs", str(svc._paths.under("state", *own, "meshtasticd", "prefs"))]


def meshcore_decode_args(svc, sid: str, rid: str = "") -> list:
    """The MeshCore RF decoder's mode, secrets and stores: the instance's own (its mode, config/secrets/<rid>,
    state/<rid>/…); without a radio, the stack's."""
    from . import instances
    own = (rid,) if rid else ()
    mode = svc._rflog_meshcore_mode(instances.copy_of(svc, sid, rid)[0] if rid else None)   # the job's instance
    return ["--mode", mode, "--secrets", str(svc._paths.under("config", "secrets", *own)),
            "--store", str(svc._paths.under("state", *own, "meshcore", "companion.db")),
            "--repeater-store", str(svc._paths.under("state", *own, "openhop"))]


def radio_jobs(paths) -> tuple:
    """(jobs, unreadable): the per-radio RF logs on disk, `<rid>/<file>` (RADIO_JOB); a previous segment
    `<file>.1` names its job too. A radio directory that vanishes meanwhile is skipped, an unreadable one is named,
    `rN (reason)`. Without logs/ both are empty."""
    try:
        dirs = sorted(d for d in paths.under("logs").iterdir() if commands.is_rid(d.name) and d.is_dir() and not d.is_symlink())
    except FileNotFoundError:
        return [], []
    jobs, unreadable = [], []
    for d in dirs:
        try:
            names = sorted(f.name for f in d.iterdir())
        except FileNotFoundError:
            continue
        except OSError as exc:
            unreadable.append(f"{d.name} ({(exc.strerror or type(exc).__name__).lower()})")
            continue
        jobs += [j for j in dict.fromkeys(f"{d.name}/{n.removesuffix(PREVIOUS_SUFFIX)}" for n in names) if RADIO_JOB.fullmatch(j)]
    return jobs, unreadable


def all_jobs(entries, paths) -> tuple:
    """(jobs, unreadable): the registered jobs of `entries` and the radios' own on disk (`radio_jobs`)."""
    radio, unreadable = radio_jobs(paths)
    return [job for e in entries for _band, job in e.jobs] + radio, unreadable


def save_all(svc, owners, v: str) -> list:
    """[(owner, result)] of the switch saved on every instance of each (owner, key). A config lock that is held is waited
    for once, not again by each save."""
    try:
        with config.config_lock(svc.paths):
            pass
    except (config.ConfigLockBusy, PathContainmentError) as exc:
        return [(owner, ActionResult(False, str(exc))) for owner, _key in owners]
    return [(owner, svc._rflog_save(owner, key, v)) for owner, key in owners]


def switcher(svc, job: str, rid: str = "") -> dict:
    """The RF log page's two rows for registered `job`: the radios (`radio_start.view_radios`), and the RF logs of the
    shown radio: the daemon's, and of a stack whose declared bands hold the radio's band its own `<rid>/<file>` and the
    band-less file. The shown radio: `rid` when it is one of the radios, else the job's own radio, else one the shown
    stack runs on, else the first on its bands, else the first one."""
    from . import instances, radio_start
    e, key = by_job(job)
    rows, own = radio_start.view_radios(svc._paths), svc._declared_bands(svc.stack(e.surface))
    rids = [r for r, _n, _b in rows]
    shown = next((r for r in (rid, key, *sorted(instances.recorded(svc, e.surface)), *(r for r, _n, b in rows if b in own))
                  if r in rids), rids[0] if rids else "")
    band, stacks = radio_start.rf_band(svc, shown), []
    for x in svc._rflog_entries():
        if x.per_radio:
            jobs = [(x.radio_job(shown), f"{x.surface} {shown}")]
        elif band and band in svc._declared_bands(svc.stack(x.surface)):
            jobs = [(x.job(), x.surface), (f"{shown}/{x.job()}", f"{x.surface} {shown}")]
        else:
            continue
        stacks += [{"target": x.writer, "job": j, "surface": x.surface, "label": label, "current": j == job}
                   for j, label in jobs if j and by_job(j)]

    def pill_job(r, b):                       # the radio's own file, if it has one
        if e.per_radio:
            return e.radio_job(r)
        own = f"{r}/{e.job()}"
        return own if by_job(own) else e.job()                               # a stack of one file: that file
    radios = [{"rid": r, "band": b, "current": r == shown, "target": e.writer, "job": pill_job(r, b)} for r, _n, b in rows]
    return {"radio": shown, "radios": radios, "stacks": stacks}


def no_switch(target: str, stack) -> str:
    """Why `target` has no RF log switch of its own: a `<stack>@<rid>` of a stack with an RF log has that stack's
    one switch, when `stack` (the service's lookup) knows its owner; anything else has no RF log."""
    sid = target.partition("@")[0]
    if sid != target and (e := entry(sid)) is not None and stack(e.owner) is not None:
        return f"Cannot switch the RF log of {target}: the switch is {sid}'s, one for all its radios (switch '{sid}')."
    return f"'{target}' has no RF log."
