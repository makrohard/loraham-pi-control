"""A simulated NetworkManager for the demo's Network panel: the profiles and the networks in range of a box joined to a
home network, its devices, and the answers of the `nmcli` and `ip` commands lhpc sends (core/service_network.py,
core/net_devices.py, core/ap_network.py). The view,
Scan, Prefer, Forget, Retry and the AP subnet are the real console's, on these answers. A command it does not know is
an error, as nmcli's own usage error."""
from __future__ import annotations

import uuid as _uuid

from lhpc.core.probes.backends import CommandResult

_WIFI, _DEVICE = "802-11-wireless", "wlan0"
_AP = "lhpc-ap"
_CLIENT_ADDRESS = "192.168.1.50/24"
# The box's /sys/class/net, as net_devices.py reads it: a cable port without a cable, and the Wi-Fi card.
SYSFS = "/sys/class/net/"
_DEVICE_FILES = {"eth0": {"type": "1\n", "device": "", "carrier": "0\n"},
                 _DEVICE: {"type": "1\n", "device": "", "phy80211": "", "carrier": "1\n"}}
_IN_RANGE = (("demo-wifi", 82, "WPA2"), ("demo-workshop", 61, "WPA2"), ("demo-guest", 44, ""))      # ssid, signal, security


def _profile(name: str, ssid: str = "", autoconnect: str = "no", **more) -> dict:
    """One stored Wi-Fi profile by nmcli's own property names; its uuid is fixed by its name."""
    return {"connection.uuid": str(_uuid.uuid5(_uuid.NAMESPACE_DNS, f"{name}.demo.invalid")), "connection.id": name,
            "connection.type": _WIFI, "connection.autoconnect": autoconnect, "connection.autoconnect-priority": "0",
            "connection.interface-name": _DEVICE, "802-11-wireless.ssid": ssid or name, "ipv4.method": "auto",
            "ipv4.addresses": "", **more}


# The columns of `nmcli -f … connection show` that lhpc asks for, by property.
_COLUMNS = {"UUID": "connection.uuid", "NAME": "connection.id", "TYPE": "connection.type",
            "AUTOCONNECT": "connection.autoconnect", "AUTOCONNECT-PRIORITY": "connection.autoconnect-priority"}


def _terse(values) -> str:
    """One `nmcli -t` line: a colon inside a value is escaped."""
    return ":".join(str(v).replace("\\", "\\\\").replace(":", "\\:") for v in values)


class NetworkSim:
    """The box's System runner: `nmcli` and `ip` are answered here, every other command by `inner`."""

    def __init__(self, inner, hostname: str, permissions):
        self._inner, self._hostname, self._permissions = inner, hostname, permissions
        self.reset()

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def reset(self) -> None:
        """The box as a visitor first sees it: joined to demo-wifi, a second network stored."""
        self._profiles = [_profile(_AP, self._hostname, "yes", **{"ipv4.method": "shared", "ipv4.addresses": "10.42.0.1/24"}),
                          _profile("demo-wifi"), _profile("demo-workshop")]
        self._active = self._profiles[1]["connection.uuid"]

    @staticmethod
    def sys_file(path: str) -> str | None:
        """The text of one file below /sys/class/net, None when there is none."""
        dev, _, name = path.removeprefix(SYSFS).partition("/")
        return _DEVICE_FILES.get(dev, {}).get(name)

    @staticmethod
    def sys_devices() -> list[str]:
        return list(_DEVICE_FILES)

    def _address(self) -> str:
        """The Wi-Fi card's address: the access point's own, or the joined network's."""
        p = self.find(self._active)
        return (p["ipv4.addresses"] or _CLIENT_ADDRESS) if p else ""

    def find(self, key: str) -> dict | None:
        """The profile named by its uuid or its name, as nmcli takes either."""
        return next((p for p in self._profiles if key in (p["connection.uuid"], p["connection.id"])), None)

    def add(self, ssid: str) -> dict:
        """The stored profile of network `ssid`, created on the first join."""
        if (p := next((p for p in self._profiles if p["802-11-wireless.ssid"] == ssid), None)) is None:
            self._profiles.append(p := _profile(ssid))
        return p

    def up(self, profile: dict) -> None:
        self._active = profile["connection.uuid"]

    def run(self, argv, timeout, cwd=None, env=None):
        if list(argv) == ["ip", "-4", "-o", "addr", "show"]:
            return CommandResult(returncode=0, stderr="", stdout="1: lo    inet 127.0.0.1/8 scope host lo\n"
                                 + (f"3: {_DEVICE}    inet {a} scope global {_DEVICE}\n" if (a := self._address()) else ""))
        if argv[:1] != ["nmcli"]:
            return self._inner.run(argv, timeout, cwd=cwd, env=env)
        rc, out = self._answer(list(argv[1:]))
        return CommandResult(returncode=rc, stdout=out, stderr="" if rc == 0 else "Error: simulated nmcli: no such connection"
                             if rc == 10 else "Error: not simulated in the demo")

    def _answer(self, args: list) -> tuple[int, str]:
        match args:
            case ["-t", "-f", fields, "connection", "show", *active] if active in ([], ["--active"]):
                rows = [{**{c: p[k] for c, k in _COLUMNS.items()}, "DEVICE": _DEVICE} for p in self._profiles
                        if not active or p["connection.uuid"] == self._active]
                return 0, "".join(_terse(r[f] for f in fields.split(",")) + "\n" for r in rows)
            case ["-g", fields, "connection", "show", key]:
                p = self.find(key)
                return (0, "".join(p[f] + "\n" for f in fields.split(","))) if p else (10, "")
            case ["-g", "IP4.ADDRESS", "device", "show", _]:
                return 0, f"{self._address()}\n"
            case ["-t", "-f", "GENERAL.DEVICE,GENERAL.STATE,GENERAL.CONNECTION,WIFI-PROPERTIES.AP", "device", "show"]:
                p = self.find(self._active)
                card = (("GENERAL.DEVICE", _DEVICE), ("GENERAL.STATE", "100 (connected)" if p else "30 (disconnected)"),
                        ("GENERAL.CONNECTION", p["connection.id"] if p else ""), ("WIFI-PROPERTIES.AP", "yes"))
                return 0, "".join(_terse(row) + "\n" for row in card)
            case ["-t", "-f", "PERMISSION,VALUE", "general", "permissions"]:
                return 0, "".join(f"{a}:yes\n" for a in self._permissions)
            case ["-t", "-f", "SSID,SIGNAL,SECURITY", "device", "wifi", "list", "--rescan", "yes"]:
                hosting = self._active == self.find(_AP)["connection.uuid"]      # a radio hosting the AP sees only itself
                rows = [(self._hostname, 100, "WPA2")] if hosting else _IN_RANGE
                return 0, "".join(_terse(r) + "\n" for r in rows)
            case ["connection", "modify", key, *pairs] if len(pairs) % 2 == 0:
                if (p := self.find(key)) is None:
                    return 10, ""
                p.update(zip(pairs[::2], pairs[1::2], strict=True))
                return 0, ""
            case ["connection", "down", key]:
                if (p := self.find(key)) is None or p["connection.uuid"] != self._active:
                    return 10, ""
                self._active = ""
                return 0, ""
            case ["connection", "delete", key]:
                if (p := self.find(key)) is None:
                    return 10, ""
                self._profiles.remove(p)
                if p["connection.uuid"] == self._active:         # a forgotten network is left: the box is back on its AP
                    self.up(self.find(_AP))
                return 0, ""
            case ["connection", "add", "type", "wifi", "ifname", _, "con-name", _, "ssid", ssid, *_more]:
                p = self.add(ssid)
                return 0, f"Connection '{ssid}' ({p['connection.uuid']}) successfully added.\n"
            case ["connection", "up", key, "ifname", _, *_password]:
                if (p := self.find(key)) is None:
                    return 10, ""
                self.up(p)
                return 0, ""
        return 2, ""
