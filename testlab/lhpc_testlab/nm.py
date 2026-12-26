"""Stateful nmcli simulator. Answers the exact terse formats service_network parses;
state lives in `state/testlab/nm.json` and is RESEEDED whenever a scenario is applied
(each apply, the same name again included: deterministic scenarios; operator joins/forgets
persist within one application). A read never writes the file: the seed lives in memory
until a verb changes it.
The real nmcli is never reached — the lab runner routes every `nmcli` argv here.
"""
from __future__ import annotations

import json
import uuid as _uuid
from pathlib import Path

from lhpc.core import runtime_fs
from lhpc.core.probes.backends import CommandResult

from . import scenarios

_NS = _uuid.UUID("6ba7b810-9dad-11d1-80b4-00c04fd430c8")   # uuid5 namespace (DNS)
AP_NAME = "lhpc-ap"
WIFI = "wlan0"
# The lab box's /sys/class/net, as lhpc.core.net_devices reads it: a cable port without a cable, and the Wi-Fi card.
SYSFS = "/sys/class/net"
_SYS_FILES = {"eth0": {"type": "1\n", "device": "", "carrier": "0\n"},
              WIFI: {"type": "1\n", "device": "", "phy80211": "", "carrier": "1\n"}}
_SCAN_LIST = (("LabNet", 87, "WPA2"), ("Home Net 2.4...", 64, "WPA2"), ("CoffeeShop", 41, "WPA1"))


def _uid(name: str) -> str:
    return str(_uuid.uuid5(_NS, f"lhpc-testlab-{name}"))


def _path(paths) -> Path:
    return paths.under("state", "testlab", "nm.json")


def _esc(value: str) -> str:
    return value.replace("\\", "\\\\").replace(":", "\\:")


def _seed(flags: dict) -> dict:
    profiles = [{"uuid": _uid(AP_NAME), "name": AP_NAME, "type": "802-11-wireless",
                 "ssid": "lhpc-lab", "autoconnect": "yes", "priority": "0",
                 "secured": False, "has_secret": True}]
    active = _uid(AP_NAME)
    if flags.get("wifi") == "connected":
        profiles.append({"uuid": _uid("LabNet"), "name": "LabNet",
                         "type": "802-11-wireless", "ssid": "LabNet",
                         "autoconnect": "no", "priority": "0",
                         "secured": True, "has_secret": True})
        active = _uid("LabNet")
    return {"profiles": profiles, "active_uuid": active}


def _load(paths) -> dict:
    flags = scenarios.effective_state(paths)
    stamp = f"{flags.get('_name')}@{scenarios.load(paths).get('applied_boottime')}"   # one scenario application
    try:
        st = json.loads(runtime_fs.read_text_regular(paths, _path(paths),
                                                     max_bytes=1 << 20) or "")
        if isinstance(st, dict) and st.get("seeded_for") == stamp \
                and isinstance(st.get("profiles"), list):
            return st
    except Exception:
        pass
    st = _seed(flags)
    st["seeded_for"] = stamp
    return st


def _save(paths, st: dict) -> None:
    runtime_fs.atomic_write(paths, _path(paths), json.dumps(st, indent=1), 0o600)


def simulate_iw(paths, argv: list[str]) -> CommandResult:
    """`iw dev <dev> station dump`: the simulated AP never has an associated station, so the
    minute watch may look for the box's networks, as on an idle real box."""
    if argv[1:2] == ["dev"] and argv[3:5] == ["station", "dump"]:
        return _ok("")
    return _err(1, "testlab: iw simulates only `dev <dev> station dump`")


def sys_file(path: str) -> str | None:
    """The text of one file below SYSFS, None when the lab box has none there."""
    dev, _, name = path.removeprefix(f"{SYSFS}/").partition("/")
    return _SYS_FILES.get(dev, {}).get(name)


def sys_devices() -> list[str]:
    return list(_SYS_FILES)


def simulate_ip(paths, argv: list[str]) -> CommandResult:
    """`ip -4 -o addr show`: the simulated Wi-Fi card's address."""
    if argv[1:] != ["-4", "-o", "addr", "show"]:
        return _err(1, "testlab: ip simulates only `-4 -o addr show`")
    addr = _address(_load(paths))
    return _ok("1: lo    inet 127.0.0.1/8 scope host lo\n"
               + (f"3: {WIFI}    inet {addr} scope global {WIFI}\n" if addr else ""))


def _address(st: dict) -> str:
    """The Wi-Fi card's address: the access point's own, or the joined network's."""
    act = _by_uuid(st, st.get("active_uuid", ""))
    if act is None:
        return ""
    return (act.get("held") or _property(act, "ipv4.addresses")) if act["name"] == AP_NAME else "192.168.87.42/24"


def _property(p: dict, name: str) -> str:
    """One property of a stored profile, by nmcli's own name."""
    ap = p["name"] == AP_NAME
    return {"802-11-wireless.ssid": p["ssid"], "connection.interface-name": WIFI,
            "ipv4.method": "shared" if ap else "auto",
            "ipv4.addresses": p.get("address", "10.42.0.1/24" if ap else ""), "connection.uuid": p["uuid"], "connection.timestamp": "0",
            "connection.permissions": "", "802-11-wireless.mode": "ap" if ap else "infrastructure", "802-11-wireless.mac-address": "",
            "802-11-wireless-security.key-mgmt": "wpa-psk" if ap or p.get("secured") else "",
            "802-11-wireless-security.psk-flags": "0"}[name]


def _ok(out: str = "") -> CommandResult:
    return CommandResult(0, out, "")


def _err(rc: int, msg: str) -> CommandResult:
    return CommandResult(rc, "", msg)


def _by_uuid(st: dict, uid: str) -> dict | None:
    return next((p for p in st["profiles"] if p["uuid"] == uid), None)


def _by_key(st: dict, key: str) -> dict | None:
    """The profile named by its uuid or its name, as nmcli takes either."""
    return _by_uuid(st, key) or next((p for p in st["profiles"] if p["name"] == key), None)


def simulate(paths, argv: list, stdin_text: str = "") -> CommandResult:
    args = [str(a) for a in argv[1:]]
    joined = " ".join(args)
    flags = scenarios.effective_state(paths)
    st = _load(paths)

    if "general permissions" in joined:
        # A properly-provisioned box: the lhpc polkit rule grants join/save AND the
        # wifi.share.* actions needed to re-activate the shared AP (the way home).
        return _ok("org.freedesktop.NetworkManager.network-control:yes\n"
                   "org.freedesktop.NetworkManager.settings.modify.system:yes\n"
                   "org.freedesktop.NetworkManager.wifi.share.open:yes\n"
                   "org.freedesktop.NetworkManager.wifi.share.protected:yes\n"
                   "org.freedesktop.NetworkManager.wifi.scan:yes\n")

    if "connection show --active" in joined:
        act = _by_uuid(st, st.get("active_uuid", ""))
        if act is None:
            return _ok("")
        return _ok(f"{act['uuid']}:{_esc(act['name'])}:802-11-wireless:wlan0\n")

    if "connection show" in joined and "-f" in args and "AUTOCONNECT" in joined:
        rows = [f"{p['uuid']}:{_esc(p['name'])}:{p['type']}:{p['autoconnect']}:"
                f"{p['priority']}" for p in st["profiles"]]
        return _ok("".join(r + "\n" for r in rows))

    if args[:2] == ["-t", "-f"] and args[3:5] == ["connection", "show"] and args[5:]:       # some fields of these profiles
        asked = [_by_uuid(st, u) for u in args[5:]]
        found = asked[:asked.index(None)] if None in asked else asked                       # nmcli stops at an unknown one
        return CommandResult(0 if found == asked else 10, "\n".join(
            "".join(f"{f}:{_esc(_property(p, f))}\n" for f in args[2].split(",")) for p in found),
            "" if found == asked else "Error: unknown connection.")

    if args[:1] == ["-g"] and args[2:4] == ["connection", "show"]:
        p = _by_key(st, args[-1])
        return (_ok("".join(_property(p, f) + "\n" for f in args[1].split(","))) if p
                else _err(10, "Error: unknown connection."))

    if "WIFI-PROPERTIES.AP device show" in joined:
        act = _by_uuid(st, st.get("active_uuid", ""))
        return _ok(f"GENERAL.DEVICE:{WIFI}\nGENERAL.STATE:{'100 (connected)' if act else '30 (disconnected)'}\n"
                   f"GENERAL.CONNECTION:{_esc(act['name']) if act else ''}\nWIFI-PROPERTIES.AP:yes\n")

    if "IP4.ADDRESS device show" in joined:
        addr = _address(st)
        return _ok(f"{addr}\n" if addr else "")

    if "DHCP4.OPTION device show" in joined:
        act = _by_uuid(st, st.get("active_uuid", ""))
        if act is None or act["name"] == AP_NAME:
            return _ok("")
        return _ok("domain_name = lab.lan | requested_domain_name = 1\n")

    if "device wifi list" in joined:
        act = _by_uuid(st, st.get("active_uuid", ""))
        if act is not None and act["name"] == AP_NAME:
            # Hosting the AP blinds the radio — production truth: the scan sees only
            # the box's own SSID.
            return _ok(f"{_esc(act['ssid'])}:100:WPA2\n")
        rows = [f"{_esc(s)}:{sig}:{sec}" for s, sig, sec in _SCAN_LIST]
        return _ok("".join(r + "\n" for r in rows))

    if args[:2] == ["connection", "add"]:
        kv = dict(zip(args[2::2], args[3::2], strict=False))
        name = kv.get("con-name") or kv.get("ssid") or "wifi"
        ssid = kv.get("ssid") or name
        uid = _uid(f"joined-{name}")
        if _by_uuid(st, uid) is None:
            st["profiles"].append({
                "uuid": uid, "name": name, "type": "802-11-wireless", "ssid": ssid,
                "autoconnect": kv.get("connection.autoconnect", "no"),
                "priority": kv.get("connection.autoconnect-priority", "0"),
                "secured": "802-11-wireless-security.key-mgmt" in kv,
                "has_secret": False})
            _save(paths, st)
        return _ok(f"Connection '{name}' ({uid}) successfully added.\n")

    if args[:2] == ["connection", "up"]:
        uid = args[2] if len(args) > 2 else ""
        p = _by_uuid(st, uid)
        if p is None:
            return _err(10, "Error: unknown connection.")
        pwfile = ""
        if "passwd-file" in args:
            pwfile = args[args.index("passwd-file") + 1]
        if p["name"] != AP_NAME:
            if flags.get("join_result") == "wrong-password" and p.get("secured"):
                return _err(4, "Error: Connection activation failed: Secrets were "
                               "required, but not provided.")
            if p.get("secured") and not p.get("has_secret"):
                # NM reads the secret DURING activation — the file must exist here.
                if not (pwfile and Path(pwfile).exists()):
                    return _err(4, "Error: Connection activation failed: Secrets were "
                                   "required, but not provided.")
                p["has_secret"] = True          # NM persists the activation secret
            if flags.get("wifi") != "connected":
                return _err(4, "Error: Connection activation failed: No suitable "
                               "access point found.")
        st["active_uuid"] = uid
        for q in st["profiles"]:                             # what starts, or ended, takes its profile's address next
            q.pop("held", None)
        _save(paths, st)
        scenarios.log_event(paths, f"nm: up {p['name']}")
        return _ok("Connection successfully activated (D-Bus active path: "
                   "/org/freedesktop/NetworkManager/ActiveConnection/7)\n")

    if args[:2] == ["connection", "down"]:
        uid = args[2] if len(args) > 2 else ""
        if st.get("active_uuid") == uid:
            _by_uuid(st, uid).pop("held", None)
            # NetworkManager starts the AP by itself after a client is gone, not after the AP was switched off
            st["active_uuid"] = "" if uid == _uid(AP_NAME) else _uid(AP_NAME)
            _save(paths, st)
        return _ok("Connection successfully deactivated.\n")

    if args[:2] == ["connection", "delete"]:
        uid = args[2] if len(args) > 2 else ""
        p = _by_uuid(st, uid)
        if p is None:
            return _err(10, "Error: unknown connection.")
        st["profiles"] = [q for q in st["profiles"] if q["uuid"] != uid]
        if st.get("active_uuid") == uid:
            st["active_uuid"] = _uid(AP_NAME)
        _save(paths, st)
        return _ok(f"Connection '{p['name']}' ({uid}) successfully deleted.\n")

    if args[:2] == ["connection", "edit"] and stdin_text:        # a new password: the lab keeps none
        p = _by_uuid(st, args[2] if len(args) > 2 else "")
        return (_ok(f"Connection '{p['name']}' ({p['uuid']}) successfully updated.\n") if p
                else _err(10, "Error: unknown connection."))

    if args[:2] == ["connection", "modify"]:
        # A temporary change outlives the lab's reboot here; the minute watch switches `lhpc-ap` on again then.
        args = [a for a in args if a != "--temporary"]
        p = _by_key(st, args[2] if len(args) > 2 else "")
        if p is None:
            return _err(10, "Error: unknown connection.")
        kv = dict(zip(args[3::2], args[4::2], strict=False))
        if "ipv4.addresses" in kv:
            if p["uuid"] == st.get("active_uuid"):           # one that runs keeps its own until it is started again
                p.setdefault("held", _property(p, "ipv4.addresses"))
            p["address"] = kv["ipv4.addresses"]
        if "connection.autoconnect" in kv:
            p["autoconnect"] = kv["connection.autoconnect"]
        if "connection.autoconnect-priority" in kv:
            p["priority"] = kv["connection.autoconnect-priority"]
        _save(paths, st)
        return _ok("")

    return _err(2, f"testlab nm: unhandled nmcli invocation: {joined[:120]}")
