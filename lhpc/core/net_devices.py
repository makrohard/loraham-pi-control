"""The box's network devices for the Network panel: cable, Wi-Fi cards, modem, USB network, VPN. Reads only, but for
`nmcli`, which runs what its caller gives.

/sys/class/net and `ip` answer on every box. NetworkManager adds, per Wi-Fi card, whether it manages the card, the
joined network and whether the card can be an access point."""

from __future__ import annotations

import time

_SYS = "/sys/class/net"
_USB_DRIVERS = ("rndis_host", "cdc_ether", "ipheth")            # a phone or stick that brings its network over USB
_UNMANAGED = ("", "0", "10")                                     # NetworkManager's states of a card it leaves alone
_NM_FIELDS = "GENERAL.DEVICE,GENERAL.STATE,GENERAL.CONNECTION,WIFI-PROPERTIES.AP"
NOT_TOLD = "NetworkManager does not say which Wi-Fi card it is on; try again"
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


def addresses(svc, timeout: float = 5.0) -> dict[str, str] | None:
    """The first IPv4 address of each device, as `ip` prints it; None when it does not answer. The detached helper asks once
    more, as in `nmcli`."""
    for _ in range(svc._nm_asks):
        r = svc._system.runner.run(["ip", "-4", "-o", "addr", "show"], min(timeout, 5.0))
        if r.returncode == 0:
            break
    else:
        return None
    out: dict[str, str] = {}
    for line in (r.stdout or "").splitlines():
        words = line.split()
        if len(words) > 3 and words[2] == "inet":
            out.setdefault(words[1], words[3])
    return out


def nmcli(svc, args: list, timeout: float, **stdin) -> tuple:
    """(rc, stdout, stderr) of nmcli. `stdin_text`: what it reads, for a password that no process list may show. The detached
    helper (`_nm_asks` is 2) asks a question, which starts with an option, once more when it got no answer: where the box ends
    rests on it. A command is given once."""
    for _ in range(svc._nm_asks if args[0].startswith("-") else 1):
        r = svc._system.runner.run(["nmcli", *args], timeout, **stdin)
        if getattr(r, "returncode", 1) == 0:
            break
    return getattr(r, "returncode", 1), getattr(r, "stdout", "") or "", getattr(r, "stderr", "") or ""


def connections(svc) -> list[dict] | None:
    """All NetworkManager profiles as {uuid, name, type, autoconnect, priority}; None when it does not list them."""
    rc, out, _err = svc._nmcli(["-t", "-f", "UUID,NAME,TYPE,AUTOCONNECT,AUTOCONNECT-PRIORITY", "connection", "show"])
    if rc != 0:
        return None
    rows = (parts for parts in map(svc._nm_split, out.splitlines()) if len(parts) >= 5)
    return [{"uuid": p[0], "name": p[1], "type": p[2], "autoconnect": p[3] == "yes", "priority": p[4]} for p in rows]


def ap_profile(svc, conns: list) -> dict:
    """The access point's profile among `conns`: the box's own `lhpc-ap`, else the panel's, else {}."""
    wifi = {c["name"]: c for c in conns if c["type"].startswith("802-11-wireless")}
    return wifi.get(svc.AP_PROFILE) or wifi.get(svc.HOTSPOT_PROFILE) or {}


def ap_known(svc) -> tuple:
    """(the name of that profile or "", when it was read, its uuid), also without nmcli. Kept both ways: the profile files are
    in a root-only directory, so the LIST (unprivileged) is the observable truth."""
    if not svc._nm_installed():
        return "", 0.0, ""
    now, known = time.monotonic(), getattr(svc, "_net_cap_cache", None)         # looked at once: another request can clear it
    if known is None or now - known[1] >= svc._NET_PROBE_TTL_S:
        ap = ap_profile(svc, svc._nm_connections())
        svc._net_cap_cache = known = (ap.get("name", ""), now, ap.get("uuid", ""))
    return known


def ap_starts(svc, conns: list) -> bool | None:
    """Whether NetworkManager starts the access point by itself: its switch is on, and the card its profile names is there.
    None when it does not say which card that is."""
    if not (ap := ap_profile(svc, conns)).get("autoconnect"):
        return False
    card = _profile_card(svc, ap["uuid"])
    return None if card is None else not card or card in cards(svc)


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


def _able(svc, card: dict | None) -> str:
    """What stands in the way of an access point on this Wi-Fi card: none (no card) | unmanaged | blocked | no-ap, or
    "ok"."""
    if card is None:
        return "none"
    if card["state"] in _UNMANAGED:
        return "unmanaged"
    if card["state"] == "20" and "disabled" in svc._nmcli(["-t", "-f", "WIFI-HW,WIFI", "radio"])[1]:
        return "blocked"
    return "ok" if card["can_ap"] else "no-ap"


def _profile_card(svc, key: str) -> str | None:
    """The card a stored profile (its name or uuid) is bound to, "" for one that takes any card, None when NetworkManager
    does not say."""
    rc, out, _err = svc._nmcli(["-g", "connection.interface-name", "connection", "show", key])
    return out.strip() if rc == 0 else None


def _ap_card(svc, rows: list) -> str:
    """The card of the box's access point: `lhpc-ap` names its own (when it names none, the one it runs on, else the first; ""
    when NetworkManager does not say and the box has more than one). The panel's takes the best one there is: a card that
    can be one and carries no network, then the one its profile names."""
    name, _read, uuid = ap_known(svc)
    own = _profile_card(svc, uuid) if name else ""
    if name == svc.AP_PROFILE:
        if own is None:
            return "" if len(cards(svc)) > 1 else first_card(svc)
        return own or ((act := svc._nm_active()).get("name") == name and act["device"]) or first_card(svc)
    best = min(rows, default=None, key=lambda r: (r["state"] in _UNMANAGED, not r["can_ap"],
                                                   r["network"] not in ("", name), r["device"] != own))
    return best["device"] if best else ""


def connects(row: dict) -> bool:
    """Whether this device connects the box to a network. A VPN and Bluetooth do not count: a VPN runs over one of the
    others."""
    return bool(row["address"]) and row["kind"] in ("cable", "wifi", "modem", "usb")


def has_ap(view: dict, row: dict) -> bool:
    """Whether this device of a `network_view` carries the access point; a cable connection can have its name, too."""
    return row["kind"] == "wifi" and row["network"] == (view["ap"] or None)


def only_connection(devices: list, card: str, joins: set) -> dict:
    """{network, joins: whether it comes back by itself} when `card` carries the box's only connection, else {}.
    `joins`: the networks that connect automatically."""
    row = next((r for r in devices if r["device"] == card and r["address"]), None)
    if row is None or any(connects(r) and r["device"] != card for r in devices):
        return {}
    return {"network": row["network"] or row["device"], "joins": row["network"] in joins}


def read(svc, card: str = "") -> dict:
    """{read: whether NetworkManager answered, devices: rows for the panel, card: the access point's Wi-Fi card or the
    asked one, can: `_able` of that card, uplink: the first row with an address besides Wi-Fi, or None; a VPN runs over
    one of the others}. A row = {kind, label, device, address, link, network, can_ap, state, joining}; `link` is "1" with a
    cable plugged in, "0" without, "" while the device is off; `state` is NetworkManager's number, "" without it;
    `joining`: it is still trying to connect to `network`, which can fail."""
    fs, known, nm = svc._system.fs, addresses(svc) or {}, _nm_devices(svc)
    rows = []
    for dev in fs.listdir(_SYS, 256):
        if not (kind := _kind(fs, dev)):
            continue
        link = fs.read_text(f"{_SYS}/{dev}/carrier", 8).strip()
        # A device inside a bridge or bond has its address there, also while its own cable is out.
        # The kernel keeps the fixed address of a port whose cable is out or that is off: nobody reaches the box there.
        address = "" if kind in ("cable", "usb") and link != "1" else known.get(dev, "") or (
            known.get(fs.readlink(f"{_SYS}/{dev}/master").rpartition("/")[2], "") if link == "1" else "")
        if kind not in ("cable", "wifi") and not address and not (kind in ("modem", "usb") and link == "1"):
            continue
        got = (nm or {}).get(dev, {})
        state = got.get("GENERAL.STATE", "").split(" ")[0]                      # "30 (disconnected)", "100 (connected)"
        rows.append({"kind": kind, "label": _LABELS[kind], "device": dev, "address": address,
                     "link": link, "network": got.get("GENERAL.CONNECTION", ""),
                     "can_ap": got.get("WIFI-PROPERTIES.AP") == "yes",
                     "state": state, "joining": state.isdigit() and 40 <= int(state) < 100})      # "prepare" to "secondaries"
    order = list(_LABELS)
    rows.sort(key=lambda r: (order.index(r["kind"]), r["device"]))
    cards = [r for r in rows if r["kind"] == "wifi"]
    name = card or _ap_card(svc, cards)
    uplink = next((r for r in rows if r["address"] and r["kind"] not in ("wifi", "vpn")), None)
    row = next((r for r in cards if r["device"] == name), None)
    return {"read": nm is not None, "devices": rows, "card": name, "can": _able(svc, row), "uplink": uplink}


def state(svc, card: str) -> str:
    """NetworkManager's number for what the card does, "" when it does not tell."""
    return next((r["state"] for r in read(svc, card)["devices"] if r["device"] == card), "")


def wifi_card(svc) -> str:
    """The Wi-Fi card of the box's access point; with one card every NetworkManager call names it."""
    return _ap_card(svc, []) if svc.network_supported() else read(svc)["card"]


def cards(svc) -> list[str]:
    """The names of the box's Wi-Fi cards, without asking NetworkManager."""
    return sorted(dev for dev in svc._system.fs.listdir(_SYS, 256) if _kind(svc._system.fs, dev) == "wifi")


def old_list(svc) -> str:
    """After a scan: what to say when NetworkManager does not let LHPC scan, else "". nmcli ends ok then, too, and prints
    what NetworkManager saw earlier."""
    right, out = "org.freedesktop.NetworkManager.wifi.scan:", svc._nmcli(["-t", "-f", "PERMISSION,VALUE", "general", "permissions"])[1]
    if all(line == f"{right}yes" for line in out.splitlines() if line.startswith(right)):
        return ""
    return ("this list can be an old one: NetworkManager does not let LHPC look for networks. "
            'The command under "How to fix" in the CHANGELOG allows it')


def first_card(svc) -> str:
    """The card for an `lhpc-ap` that names none and does not run; "wlan0" on a box without one."""
    return (*cards(svc), "wlan0")[0]


def choice(view: dict, *, for_ap: bool) -> list[dict]:
    """The Wi-Fi cards to pick from as {device, label}, the best first: for an access point one that can be one and
    carries no network, for a join one that does not carry the access point."""
    ap_on = view["active"].get("device") if view["mode"] == "ap" else ""
    rows = [r for r in view["devices"] if r["kind"] == "wifi" and r["state"] not in _UNMANAGED and (r["can_ap"] or not for_ap)]
    rows.sort(key=lambda r: (r["device"] == ap_on, for_ap and r["device"] != view["card"], bool(r["network"])))
    return [{"device": r["device"], "label": "has the access point" if r["device"] == ap_on else
             f"{'joining' if r['joining'] else 'connected to'} {r['network']}" if r["network"] else "free"} for r in rows]


def join_card(svc, asked: str, uuid: str, confirmed: bool) -> tuple[str, str]:
    """(the Wi-Fi card for a join, "") or ("", why not). A stored network (`uuid`) stays on the card it is bound to;
    else the asked card, else the first of `choice`. With one card and none asked for it is "": the access point's.
    `confirmed`: the operator was told what a join on the asked card ends, so it is that one or none."""
    if not asked and len(cards(svc)) < 2:
        return "", ""
    bound, view = _profile_card(svc, uuid) if uuid else "", svc.network_view()
    if bound is None or (view["home"] and not view["card"]):
        return "", NOT_TOLD
    if confirmed and asked and bound not in ("", asked):
        return "", f"it is on the Wi-Fi card {bound} now, not on {asked}; press Join again"
    names = [c["device"] for c in choice(view, for_ap=False)]
    card = bound or asked or (names[0] if names else "")
    return (card, "") if card in names else ("", f"NetworkManager has no Wi-Fi card {card} on this box")


def other_cards(svc, card: str) -> list[str]:
    """The Wi-Fi cards besides `card` that NetworkManager manages."""
    return [] if len(cards(svc)) < 2 else [r["device"] for r in read(svc, card)["devices"] if r["kind"] == "wifi"
                                           and r["device"] != card and r["state"] not in _UNMANAGED]
