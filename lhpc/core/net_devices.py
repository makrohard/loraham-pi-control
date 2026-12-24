"""The box's network devices for the Network panel: cable, Wi-Fi cards, modem, USB network, VPN. Reads only.

/sys/class/net and `ip` answer on every box. NetworkManager adds, per Wi-Fi card, whether it manages the card, the
joined network and whether the card can be an access point."""

from __future__ import annotations

_SYS = "/sys/class/net"
_USB_DRIVERS = ("rndis_host", "cdc_ether", "ipheth")            # a phone or stick that brings its network over USB
_NM_FIELDS = "GENERAL.DEVICE,GENERAL.STATE,GENERAL.CONNECTION,WIFI-PROPERTIES.AP"
_LABELS = {"cable": "Cable", "wifi": "Wi-Fi", "modem": "Mobile modem", "usb": "USB network",      # in the panel's order
           "bluetooth": "Bluetooth", "vpn": "VPN", "other": "Other"}


def _kind(fs, dev: str) -> str:
    """The kind of one device, "" for one the panel leaves out: loopback, a bridge, a container's end of a cable."""
    here = f"{_SYS}/{dev}"
    if dev == "lo" or dev.startswith("veth") or fs.exists(f"{here}/bridge"):
        return ""
    if fs.exists(f"{here}/phy80211") or fs.exists(f"{here}/wireless"):
        return "wifi"
    if dev.startswith("ww"):
        return "modem"
    if dev.startswith("bnep"):
        return "bluetooth"
    if dev.startswith("usb") or fs.readlink(f"{here}/device/driver").rpartition("/")[2] in _USB_DRIVERS:
        return "usb"
    hw_type = fs.read_text(f"{here}/type", 16).strip()
    if hw_type == "65534":                                      # no link layer: wg, tun, tailscale
        return "vpn"
    return "cable" if hw_type == "1" and fs.exists(f"{here}/device") else "other"


def _addresses(svc) -> dict[str, str]:
    """The first IPv4 address of each device, as `ip` prints it."""
    r = svc._system.runner.run(["ip", "-4", "-o", "addr", "show"], 5.0)
    out: dict[str, str] = {}
    for line in (r.stdout or "").splitlines() if r.returncode == 0 else ():
        words = line.split()
        if len(words) > 3 and words[2] == "inet":
            out.setdefault(words[1], words[3])
    return out


def _nm_devices(svc) -> dict[str, dict] | None:
    """{device: its NetworkManager fields}; None when NetworkManager is missing or does not run."""
    rc, text, _err = svc._nmcli(["-t", "-f", _NM_FIELDS, "device", "show"])
    if rc != 0:
        return None
    out: dict[str, dict] = {}
    for block in text.split("\n\n"):
        got = {}
        for line in block.splitlines():
            name, *value = svc._nm_split(line)
            got[name] = ":".join(value)
        out[got.get("GENERAL.DEVICE", "")] = got
    return out


def _able(svc, card: dict | None, nm: dict | None) -> str:
    """What stands in the way of an access point on this Wi-Fi card: none (no card) | unmanaged | blocked | no-ap, or
    "ok"."""
    if card is None:
        return "none"
    got = (nm or {}).get(card["device"], {})
    state = got.get("GENERAL.STATE", "").split(" ")[0]          # "30 (disconnected)"
    if state in ("", "0", "10"):
        return "unmanaged"
    if state == "20" and "disabled" in svc._nmcli(["-t", "-f", "WIFI-HW,WIFI", "radio"])[1]:
        return "blocked"
    return "ok" if card["can_ap"] else "no-ap"


def _home_card(svc) -> str:
    """The card of the box's access point profile ("wlan0" when the profile names none); "" without a profile."""
    if not (name := svc._ap_profile()):
        return ""
    rc, out, _err = svc._nmcli(["-g", "connection.interface-name", "connection", "show", name])
    return (out.strip() if rc == 0 else "") or "wlan0"


def connects(row: dict) -> bool:
    """Whether this device connects the box to a network. A VPN and Bluetooth do not count: a VPN runs over one of the
    others."""
    return bool(row["address"]) and row["kind"] in ("cable", "wifi", "modem", "usb")


def only_connection(devices: list, card: str, joins: set) -> dict:
    """{network, joins: whether it comes back by itself} when `card` carries the box's only connection, else {}.
    `joins`: the networks that connect automatically."""
    row = next((r for r in devices if r["device"] == card and r["address"]), None)
    if row is None or any(connects(r) and r["device"] != card for r in devices):
        return {}
    return {"network": row["network"] or row["device"], "joins": row["network"] in joins}


def read(svc) -> dict:
    """{devices: rows for the panel, card: the Wi-Fi card LHPC uses, can: `_able` of that card, uplink: the first row
    besides Wi-Fi that connects the box, or None; a VPN runs over one of the others}. A row = {kind, label, device,
    address, link, network, can_ap}; `link` is "1" with a cable plugged in, "0" without, "" while the device is off."""
    fs, addresses, nm = svc._system.fs, _addresses(svc), _nm_devices(svc)
    rows = []
    for dev in fs.listdir(_SYS, 256):
        if not (kind := _kind(fs, dev)):
            continue
        # A device inside a bridge or bond has its address there.
        address = addresses.get(dev) or addresses.get(fs.readlink(f"{_SYS}/{dev}/master").rpartition("/")[2], "")
        link = fs.read_text(f"{_SYS}/{dev}/carrier", 8).strip()
        if kind not in ("cable", "wifi") and not address and not (kind in ("modem", "usb") and link == "1"):
            continue
        got = (nm or {}).get(dev, {})
        rows.append({"kind": kind, "label": _LABELS[kind], "device": dev, "address": address,
                     "link": link, "network": got.get("GENERAL.CONNECTION", ""),
                     "can_ap": got.get("WIFI-PROPERTIES.AP") == "yes"})
    order = list(_LABELS)
    rows.sort(key=lambda r: (order.index(r["kind"]), r["device"]))
    cards = [r for r in rows if r["kind"] == "wifi"]
    first = next((r for r in cards if r["can_ap"]), cards[0] if cards else None)
    name = _home_card(svc) or (first["device"] if first else "")
    uplink = next((r for r in rows if connects(r) and r["kind"] != "wifi"), None)
    card = next((r for r in cards if r["device"] == name), None)
    return {"devices": rows, "card": name, "can": _able(svc, card, nm), "uplink": uplink}


def wifi_card(svc) -> str:
    """The Wi-Fi card every NetworkManager call of the Network panel names."""
    return _home_card(svc) or read(svc)["card"]
