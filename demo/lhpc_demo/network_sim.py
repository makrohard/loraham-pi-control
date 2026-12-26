"""A simulated NetworkManager for the demo's Network panel: the boxes a visitor can choose (`BOXES`), each with its network
devices, its stored profiles and the networks in range, and the answers of the `nmcli` and `ip` commands lhpc sends
(core/service_network.py, core/net_devices.py, core/ap_network.py, core/ap_switch.py, core/ap_fallback.py, core/wifi_profiles.py). The view and every button are the
real console's, on these answers. A command it does not know is an error, as nmcli's own usage error."""
from __future__ import annotations

import uuid as _uuid

from lhpc.core.probes.backends import CommandResult

_WIFI, _DEVICE = "802-11-wireless", "wlan0"
_KEY, _FLAGS = f"{_WIFI}-security.key-mgmt", f"{_WIFI}-security.psk-flags"
_AP = "lhpc-ap"
HOME, _CABLE_ADDRESS = "192.168.1.0/24", "192.168.1.23/24"
_ADDRESSES = {"demo-wifi": "192.168.1.50/24", "demo-workshop": "192.168.7.50/24", "demo-guest": "172.20.5.50/24"}
SYSFS = "/sys/class/net/"
# The boxes: `cable` = whether one is plugged in at eth0, `cards` = {Wi-Fi card: the network it is on}, `own_ap` = the
# headless image's own access point `lhpc-ap`, `allowed` = whether the authorization to change the network is installed.
# On a box without `lhpc-ap` demo-wifi connects automatically, as a desktop stores a network.
BOXES = {
    "pi": {"label": "Raspberry Pi, headless image", "cable": False, "cards": {_DEVICE: "demo-wifi"}, "own_ap": True},
    "pi-cable": {"label": "Raspberry Pi, headless image, with a cable", "cable": True, "cards": {_DEVICE: _AP}, "own_ap": True},
    "pi-new": {"label": "Raspberry Pi in a new network", "cable": True, "cards": {_DEVICE: "demo-workshop"}, "own_ap": True},
    "pc": {"label": "PC on Wi-Fi", "cable": False, "cards": {_DEVICE: "demo-wifi"}},
    "pc-cable": {"label": "PC without Wi-Fi", "cable": True, "cards": {}},
    "two": {"label": "Raspberry Pi desktop, two Wi-Fi cards", "cable": False, "cards": {_DEVICE: "", "wlan1": "demo-wifi"}},
    "not-allowed": {"label": "Raspberry Pi desktop, not authorized yet", "cable": True, "cards": {_DEVICE: "demo-wifi"},
                    "allowed": False},
}
FIRST_BOX = "pi"
_IN_RANGE = (("demo-wifi", 82, "WPA2"), ("demo-workshop", 61, "WPA2"), ("demo-guest", 44, ""))      # ssid, signal, security


def _profile(name: str, ssid: str = "", autoconnect: str = "no", card: str = "", **more) -> dict:
    """One stored Wi-Fi profile by nmcli's own property names; its uuid is fixed by its name."""
    return {"connection.uuid": str(_uuid.uuid5(_uuid.NAMESPACE_DNS, f"{name}.demo.invalid")), "connection.id": name,
            "connection.type": _WIFI, "connection.autoconnect": autoconnect, "connection.autoconnect-priority": "0",
            "connection.timestamp": "0", "connection.permissions": "", "connection.interface-name": card, "802-11-wireless.ssid": ssid or name,
            "802-11-wireless.mode": "infrastructure", "802-11-wireless.mac-address": "", "ipv4.method": "auto",
            "ipv4.addresses": "", _KEY: "", _FLAGS: "0", **more}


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

    def reset(self, box: str = FIRST_BOX) -> None:
        """The chosen box as a visitor first sees it, with two stored networks where it has Wi-Fi."""
        self.box, spec = box, BOXES[box]
        own_ap = spec.get("own_ap", False)
        self._cable, self._allowed = spec["cable"], spec.get("allowed", True)
        self._profiles = [_profile(_AP, self._hostname, "yes", _DEVICE, **{"802-11-wireless.mode": "ap", "ipv4.method": "shared",
                                   "ipv4.addresses": "10.42.0.1/24", "connection.autoconnect-priority": "999"})] if own_ap else []
        if spec["cards"]:
            self._profiles += [_profile(name, autoconnect="yes" if name == "demo-wifi" and not own_ap else "no",
                                        **{_KEY: "wpa-psk"}) for name in ("demo-wifi", "demo-workshop")]
        self._on = {card: self.find(name)["connection.uuid"] if name else "" for card, name in spec["cards"].items()}
        self._held = {}                                      # the address that a running profile keeps after a change of it

    def sys_file(self, path: str) -> str | None:
        """The text of one file below /sys/class/net, as net_devices.py reads it; None when there is none."""
        dev, _, name = path.removeprefix(SYSFS).partition("/")
        files = {"type": "1\n", "device": ""}
        if dev == "eth0":
            files["carrier"] = "1\n" if self._cable else "0\n"
        elif dev in self._on:
            files |= {"phy80211": "", "carrier": "1\n"}
        else:
            files = {}
        return files.get(name)

    def sys_devices(self) -> list[str]:
        return ["eth0", *self._on]

    def _address(self, card: str) -> str:
        """A Wi-Fi card's address: the access point's own, or the joined network's."""
        p = self.find(self._on.get(card, ""))
        return self._held.get(p["connection.uuid"]) or p["ipv4.addresses"] or _ADDRESSES.get(
            p["802-11-wireless.ssid"], "192.168.9.50/24") if p else ""

    def find(self, key: str) -> dict | None:
        """The profile named by its uuid or its name, as nmcli takes either."""
        return next((p for p in self._profiles if key in (p["connection.uuid"], p["connection.id"])), None)

    def add(self, name: str, ssid: str, card: str, settings: dict) -> dict:
        """The new profile of `nmcli connection add`; one that is stored already under this name is its profile."""
        if (p := next((p for p in self._profiles if p["connection.id"] == name), None)) is None:
            self._profiles.append(p := {**_profile(name, ssid, card=card), **settings})
        return p

    def up(self, profile: dict, card: str = _DEVICE) -> None:
        uuid = profile["connection.uuid"]
        self._held.pop(uuid, None)
        self._on = {c: uuid if c == card else "" if u == uuid else u for c, u in self._on.items()}
        self._settle()

    def _settle(self, ended: str = "") -> None:
        """A free card joins a stored network that connects automatically, the highest rank first; not the one that was
        just switched off (`ended`). One that ended takes its profile's address when it starts again."""
        self._held = {uuid: a for uuid, a in self._held.items() if uuid in self._on.values()}
        for card in [c for c, uuid in self._on.items() if not uuid]:
            free = [p for p in self._profiles if p["connection.autoconnect"] == "yes" and p["connection.interface-name"] in ("", card)
                    and p["connection.uuid"] not in (ended, *self._on.values())]
            if free:
                self._on[card] = max(free, key=lambda p: int(p["connection.autoconnect-priority"]))["connection.uuid"]

    def run(self, argv, timeout, cwd=None, env=None, stdin_text=None):
        if list(argv) == ["ip", "-4", "-o", "addr", "show"]:
            here = {"eth0": _CABLE_ADDRESS if self._cable else "", **{c: self._address(c) for c in self._on}}
            return CommandResult(returncode=0, stderr="", stdout="1: lo    inet 127.0.0.1/8 scope host lo\n" + "".join(
                f"{i}: {d}    inet {a} scope global {d}\n" for i, (d, a) in enumerate(here.items(), 2) if a))
        if argv[:1] != ["nmcli"]:
            return self._inner.run(argv, timeout, cwd=cwd, env=env)
        rc, out = self._answer(list(argv[1:]), stdin_text or "")
        return CommandResult(returncode=rc, stdout=out, stderr="" if rc == 0 else "Error: simulated nmcli: no such connection"
                             if rc == 10 else "Error: not simulated in the demo")

    def _answer(self, args: list, typed: str) -> tuple[int, str]:
        match args:
            case ["-t", "-f", fields, "connection", "show", *active] if active in ([], ["--active"]):
                where = {uuid: card for card, uuid in self._on.items() if uuid}
                rows = [{**{c: p[k] for c, k in _COLUMNS.items()}, "DEVICE": where.get(p["connection.uuid"], "")}
                        for p in self._profiles if not active or p["connection.uuid"] in where]
                return 0, "".join(_terse(r[f] for f in fields.split(",")) + "\n" for r in rows)
            case ["-t", "-f", fields, "connection", "show", *uuids]:
                found = [self.find(uuid) for uuid in uuids]
                known = found[:found.index(None)] if None in found else found        # nmcli stops at one that is gone
                return 10 if None in found else 0, "\n".join(
                    "".join(_terse((f, p[f])) + "\n" for f in fields.split(",")) for p in known)
            case ["-g", fields, "connection", "show", key]:
                p = self.find(key)
                return (0, "".join(p[f] + "\n" for f in fields.split(","))) if p else (10, "")
            case ["-g", "IP4.ADDRESS", "device", "show", card]:
                return 0, f"{self._address(card)}\n"
            case ["-t", "-f", "GENERAL.DEVICE,GENERAL.STATE,GENERAL.CONNECTION,WIFI-PROPERTIES.AP", "device", "show"]:
                cards = [(c, self.find(uuid)) for c, uuid in self._on.items()]
                return 0, "\n".join("".join(_terse(row) + "\n" for row in (
                    ("GENERAL.DEVICE", c), ("GENERAL.STATE", "100 (connected)" if p else "30 (disconnected)"),
                    ("GENERAL.CONNECTION", p["connection.id"] if p else ""), ("WIFI-PROPERTIES.AP", "yes"))) for c, p in cards)
            case ["-t", "-f", "PERMISSION,VALUE", "general", "permissions"]:
                return 0, "".join(f"{a}:{'yes' if self._allowed else 'auth'}\n" for a in self._permissions)
            case ["-t", "-f", "SSID,SIGNAL,SECURITY", "device", "wifi", "list", *on, "--rescan", "yes"]:
                cards = on[1:] or list(self._on)                             # a card with the access point sees only that
                hosting = [p for c in cards if (p := self.find(self._on[c])) and p["ipv4.method"] == "shared"]
                rows = [(p["802-11-wireless.ssid"], 100, "WPA2") for p in hosting] if len(hosting) == len(cards) else _IN_RANGE
                return 0, "".join(_terse(r) + "\n" for r in rows)
            case ["connection", "modify", "--temporary", *change]:                     # the demo's box never restarts
                return self._answer(["connection", "modify", *change], typed)
            case ["connection", "modify", key, *pairs] if len(pairs) % 2 == 0:
                if (p := self.find(key)) is None:
                    return 10, ""
                change = dict(zip(pairs[::2], pairs[1::2], strict=True))
                if "ipv4.addresses" in change and p["connection.uuid"] in self._on.values():
                    self._held.setdefault(p["connection.uuid"], p["ipv4.addresses"])
                p.update(change)
                if change.get("connection.autoconnect") == "yes":
                    self._settle()
                return 0, ""
            case ["connection", "edit", key] if typed:        # a new password: the demo keeps none
                if (p := self.find(key)) is None:
                    return 10, ""
                return 0, f"Connection '{p['connection.id']}' ({p['connection.uuid']}) successfully updated.\n"
            case ["connection", "down" | "delete" as verb, key]:
                p = self.find(key)
                if p is None or (verb == "down" and p["connection.uuid"] not in self._on.values()):
                    return 10, ""
                if verb == "delete":
                    self._profiles.remove(p)
                self._on = {c: "" if u == p["connection.uuid"] else u for c, u in self._on.items()}
                self._settle(ended=p["connection.uuid"])
                return 0, ""
            case ["connection", "add", "type", "wifi", "ifname", card, "con-name", name, "ssid", ssid, *pairs]:
                p = self.add(name, ssid, card, dict(zip(pairs[::2], pairs[1::2], strict=True)))
                return 0, f"Connection '{name}' ({p['connection.uuid']}) successfully added.\n"
            case ["connection", "up", key, "ifname", card, *_password]:
                if (p := self.find(key)) is None or card not in self._on:
                    return 10, ""
                self.up(p, card)
                return 0, ""
        return 2, ""
