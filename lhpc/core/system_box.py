"""Home's System box: the health values with their levels, and what its folded lines show (`GET /api/health` and
`GET /api/gps/state`, each asked once a minute)."""

from __future__ import annotations

from . import service_system as _sys

_MEM_WARN_PCT, _MEM_CRITICAL_PCT = 80, 92          # used
_TEMP_WARN_MC, _TEMP_CRITICAL_MC = 70_000, 80_000  # m°C
_MAX = 64 * 1024


def _level(value: float, warn: float, critical: float) -> str:
    return "critical" if value >= critical else "warn" if value >= warn else "ok"


def health_stats(svc) -> dict:
    """Memory, disks, temperature and power supply, each with its level, and `health`: the worst of them as
    {level: "warn" | "critical", text}. File reads only. A value that cannot be read is left out, and so is `health` when
    nothing is wrong."""
    fs = svc._system.fs
    out: dict = {}
    found: list = []                               # (level, text) in the order of the box's rows
    mem = _sys.parse_meminfo(fs.read_text("/proc/meminfo", _MAX))
    if mem is not None:
        out["mem"] = mem
        if mem["total_kb"] > 0:
            used = 100 * (mem["total_kb"] - mem["available_kb"]) / mem["total_kb"]
            mem["level"] = _level(used, _MEM_WARN_PCT, _MEM_CRITICAL_PCT)
            found.append((mem["level"], f"Memory {used:.0f} %"))
    disk = svc._disk_stats(fs)
    if disk:
        out["disk"] = disk
    for key, name in (("root", "Disk"), ("runtime", "Data")):
        row = disk.get(key)
        if row:
            text = (f"{100 * row['free_inodes'] // row['total_inodes']} % inodes free" if row["reason"] == "inodes"
                    else f"{100 * (1 - row['free_b'] / max(row['total_b'], 1)):.0f} %")
            found.append(("warn" if row["level"] == "low" else row["level"], f"{name} {text}"))
    try:
        out["temp_mc"] = int(fs.read_text("/sys/class/thermal/thermal_zone0/temp", _MAX).strip())
    except ValueError:
        pass
    else:
        out["temp_level"] = _level(out["temp_mc"], _TEMP_WARN_MC, _TEMP_CRITICAL_MC)
        found.append((out["temp_level"], f"Temp {out['temp_mc'] / 1000:.0f} °C"))
    power = svc._power_stats(fs)
    if power is not None:
        out["power"] = power
        if power["undervolt_alarm"]:
            found.append(("critical", "Under-voltage"))
    for level in ("critical", "warn"):
        text = next((t for lv, t in found if lv == level), "")
        if text:
            out["health"] = {"level": level, "text": text}
            break
    return out


def folded(svc, pins: bool) -> dict:
    """`health` as in `system_stats`. With `pins` also its `time` and `wifi`, for the pills of the folded Managed line, and
    the values of the box's last line; `time` can run the one `chronyc` that `_time_state` keeps for a minute."""
    fs = svc._system.fs
    out = {k: v for k, v in health_stats(svc).items() if k == "health"}
    if not pins:
        return out
    out.update(time=svc._time_state(fs), info=svc._host_info(fs))
    wifi = _sys.parse_proc_wireless(fs.read_text("/proc/net/wireless", _MAX))
    if wifi:
        out["wifi"] = wifi
    cpu = _sys.parse_proc_stat(fs.read_text("/proc/stat", _MAX))
    if cpu is not None:
        out["cpu"] = {"cores": cpu["cores"]}
    uptime = _sys.parse_uptime(fs.read_text("/proc/uptime", _MAX))
    if uptime is not None:
        out["uptime_s"] = uptime
    return out


def gnss(svc) -> dict:
    """{state, label} for the GNSS pill of the folded Managed line: `gps_monitor` by its shorter read, which never opens a
    receiver. State "" where only the Monitor can tell: a direct receiver without a running feed, and a gpsd that sent
    no position in that time (one started without `-n` wakes its receiver first)."""
    got = svc.gps_monitor(state_only=True)
    if got["state"] == "gpsd-no-data":
        got.update(state="", label="")
    return {k: got[k] for k in ("state", "label")}
