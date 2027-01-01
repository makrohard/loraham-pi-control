"""The Network panel's device rows (net_devices.py): what counts as which kind, the Wi-Fi card LHPC uses, and what
stands in the way of an access point on it. /sys and the commands are fakes; the nmcli answers are recorded ones."""

from __future__ import annotations

import htmlq
import pytest

from lhpc.adapters.cli.main import _network_status
from lhpc.core import net_devices
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import CommandResult, FakeSystem
from lhpc.core.services import ControllerService

SHOW = ("nmcli", "-t", "-f", "GENERAL.DEVICE,GENERAL.STATE,GENERAL.CONNECTION,WIFI-PROPERTIES.AP", "device", "show")
RADIO = ("nmcli", "-t", "-f", "WIFI-HW,WIFI", "radio")
PROFILES = ("nmcli", "-t", "-f", "UUID,NAME,TYPE,AUTOCONNECT,AUTOCONNECT-PRIORITY", "connection", "show")
AP_CARD = ("nmcli", "-g", "connection.interface-name", "connection", "show", "U2")
WLAN = {"type": "1", "device": "", "phy80211": ""}
PORT = {"type": "1", "device": ""}


def _nm(*cards):
    """`nmcli device show` for (device, state, network, can be an access point)."""
    return "\n".join(f"GENERAL.DEVICE:{d}\nGENERAL.STATE:{s}\nGENERAL.CONNECTION:{n}\nWIFI-PROPERTIES.AP:{ap}\n"
                     for d, s, n, ap in cards)


def _reads(argv):
    """Whether this nmcli call only reads: options, then an object with `show`, or one of its two status words."""
    words = [w for i, w in enumerate(argv[1:]) if not w.startswith("-") and argv[i] not in ("-f", "-g")]
    return words[:2] in (["connection", "show"], ["device", "show"]) or words in (["radio"], ["general", "permissions"])


def _box(tmp_path, devices, addresses=(), nm=None, links=(), home=None, radio="enabled:enabled"):
    """A box with these /sys/class/net entries ({device: {file: text}}); `nm` None = no NetworkManager; `home` = the
    card its `lhpc-ap` profile names (None: no such profile)."""
    sys = "/sys/class/net"
    files = {f"{sys}/{d}/{f}": text for d, fs in devices.items() for f, text in fs.items()}
    lines = "".join(f"{i}: {d}    inet {a} scope global {d}\\       valid_lft forever\n" for i, (d, a) in enumerate(addresses, 1))
    commands = {("ip", "-4", "-o", "addr", "show"): CommandResult(0, lines, "")}
    if nm is not None:
        files["/usr/bin/nmcli"] = "x"
        rows = "U1:HomeNet:802-11-wireless:yes:0\n" + ("U2:lhpc-ap:802-11-wireless:yes:0\n" if home is not None else "")
        commands |= {SHOW: CommandResult(0, nm, ""), RADIO: CommandResult(0, radio + "\n", ""),
                     PROFILES: CommandResult(0, rows, ""), AP_CARD: CommandResult(0, f"{home or ''}\n", "")}
    fake = FakeSystem(files=files, dirs={sys: list(devices)}, links={f"{sys}/{k}": v for k, v in dict(links).items()},
                      commands=commands)
    (tmp_path / "config" / "stacks").mkdir(parents=True, exist_ok=True)
    return ControllerService(system=fake.system, paths=Paths(runtime_root=tmp_path)), fake


def test_each_kind_of_device_has_its_row_and_the_boxes_inner_ones_have_none(tmp_path):
    svc, _ = _box(tmp_path, {
        "lo": {"type": "772"}, "docker0": {"type": "1", "bridge": ""}, "veth12ab": {"type": "1"}, "hwsim0": {"type": "803"},
        "wg0": {"type": "65534"}, "wwan0": {**PORT, "carrier": "1"}, "usb0": {**PORT, "carrier": "0"}, "enx02": {**PORT, "carrier": "1"},
        "enp3s0": {**PORT, "carrier": "1"}, "wlp2s0": WLAN},
        addresses=[("lo", "127.0.0.1/8"), ("docker0", "172.17.0.1/16"), ("veth12ab", "169.254.3.4/16"),
                   ("wg0", "10.8.0.2/24"), ("enx02", "192.168.42.7/24"), ("enp3s0", "192.168.1.40/24"),
                   ("enp3s0", "192.168.1.41/24")],
        links={"enx02/device/driver": "../../../../bus/usb/drivers/rndis_host"})
    rows = net_devices.read(svc)["devices"]
    assert [(r["kind"], r["device"], r["address"]) for r in rows] == [
        ("cable", "enp3s0", "192.168.1.40/24"), ("wifi", "wlp2s0", ""), ("modem", "wwan0", ""),
        ("usb", "enx02", "192.168.42.7/24"), ("vpn", "wg0", "10.8.0.2/24")]


@pytest.mark.parametrize("state, joining", [
    ("30 (disconnected)", False), ("40 (connecting (prepare))", True), ("50 (connecting (configuring))", True),
    ("90 (connecting (starting secondary connections))", True), ("100 (connected)", False), ("110 (deactivating)", False), ("", False)])
def test_a_card_that_is_still_connecting_is_told_from_one_that_is_connected(tmp_path, capsys, state, joining):
    svc, _ = _box(tmp_path, {"wlan0": WLAN}, nm=_nm(("wlan0", state, "HomeNet", "yes")))
    [row] = net_devices.read(svc)["devices"]
    assert (row["network"], row["joining"]) == ("HomeNet", joining)
    assert _network_status(svc) == 0                                                    # `lhpc network`
    assert ("joining HomeNet" in (out := capsys.readouterr().out)) is joining and "HomeNet" in out
    # the two card pickers of the Network panel: Join's, and the one in the question before the access point starts
    view = {**net_devices.read(svc), "mode": "client", "active": {}, "card": "wlan0"}
    assert [c["label"] for ap in (False, True) for c in net_devices.choice(view, for_ap=ap)] == [
        "joining HomeNet" if joining else "connected to HomeNet"] * (2 if state else 0)      # no state: not NetworkManager's


def test_a_cable_port_inside_a_bridge_shows_the_bridges_address(tmp_path):
    svc, _ = _box(tmp_path, {"eth0": {**PORT, "carrier": "1"}, "br0": {"type": "1", "bridge": ""}},
                  addresses=[("br0", "192.168.1.9/24")], links={"eth0/master": "../br0"})
    got = net_devices.read(svc)
    assert [(r["device"], r["address"]) for r in got["devices"]] == [("eth0", "192.168.1.9/24")]
    assert got["uplink"] == got["devices"][0]


def test_an_unplugged_port_inside_a_bridge_does_not_carry_the_bridges_address(tmp_path):
    svc, _ = _box(tmp_path, {"eth0": {**PORT, "carrier": "0"}, "eth1": {**PORT, "carrier": "1"}, "br0": {"type": "1", "bridge": ""}},
                  addresses=[("br0", "192.168.1.9/24")], links={"eth0/master": "../br0", "eth1/master": "../br0"})
    got = net_devices.read(svc)
    assert [(r["device"], r["address"]) for r in got["devices"]] == [("eth0", ""), ("eth1", "192.168.1.9/24")]
    assert got["uplink"]["device"] == "eth1"


@pytest.mark.parametrize("dev, rows_without_cable", [("eth0", [("eth0", "")]), ("usb0", [])], ids=["a port", "the box's USB port"])
@pytest.mark.parametrize("carrier", ["0", "", "1"], ids=["cable out", "switched off", "cable in"])
def test_a_port_that_keeps_its_address_without_its_cable_is_no_connection(tmp_path, dev, rows_without_cable, carrier):
    plugged = carrier == "1"
    svc, _ = _box(tmp_path, {dev: {**PORT, "carrier": carrier}}, addresses=[(dev, "192.168.1.9/24")])
    got = net_devices.read(svc)
    assert [(r["device"], r["address"]) for r in got["devices"]] == ([(dev, "192.168.1.9/24")] if plugged else rows_without_cable)
    assert (got["uplink"] is not None) == any(map(net_devices.connects, got["devices"])) == plugged


@pytest.mark.parametrize("devices, addresses, uplink", [
    ({"eth0": PORT, "wwan0": PORT, "tun0": {"type": "65534"}}, [("wwan0", "10.64.3.7/30"), ("tun0", "10.8.0.2/24")], "wwan0"),
    ({"eth0": PORT, "tun0": {"type": "65534"}, "wlan0": WLAN}, [("tun0", "10.8.0.2/24"), ("wlan0", "192.168.1.5/24")], None),
    ({"eth0": PORT, "bnep0": {"type": "1"}}, [("bnep0", "10.9.0.2/24")], "bnep0"),
], ids=["modem", "a VPN and Wi-Fi do not count", "Bluetooth"])
def test_the_uplink_is_the_connection_besides_wifi(tmp_path, devices, addresses, uplink):
    got = net_devices.read(_box(tmp_path, devices, addresses)[0])["uplink"]
    assert (got and got["device"]) == uplink


@pytest.mark.parametrize("dev, address, wifi, pill, text", [
    ("eth0", "192.168.7.2/24", True, "Eth", "Wired connection 1 (192.168.7.2/24)"), ("eth0", "", True, "Wi-Fi", "HomeNet (192.168.1.5/24)"),
    ("enx02", "192.168.42.7/24", True, "Wi-Fi", "HomeNet (192.168.1.5/24)"),
    ("enx02", "192.168.42.7/24", False, "USB", "Wired connection 1 (192.168.42.7/24)"),
], ids=["cable", "a cable without an address", "a phone on USB beside the Wi-Fi", "a phone on USB alone"])
def test_home_shows_the_connection_in_use(tmp_path, web, dev, address, wifi, pill, text):
    """NetworkManager calls a cable without an address active, and a phone's USB network wired."""
    svc, fake = _box(tmp_path, {dev: {**PORT, "carrier": "1"}, "wlan0": WLAN}, links={"enx02/device/driver": "../rndis_host"},
                     addresses=[(dev, address)] * bool(address) + [("wlan0", "192.168.1.5/24")] * wifi,
                     nm=_nm((dev, "100 (connected)", "Wired connection 1", "no"), ("wlan0", "100 (connected)", "HomeNet" * wifi, "yes")))
    active = f"U9:Wired connection 1:802-3-ethernet:{dev}\n" + "U1:HomeNet:802-11-wireless:wlan0\n" * wifi
    fake.commands[("nmcli", *svc._NM_ACTIVE)] = CommandResult(0, active, "")
    doc = htmlq.parse(web(service_factory=lambda: svc).get("/").get_data(as_text=True))
    row = doc.within(doc.by_id("sys-link-row"))
    assert [p.text for p in row.find("span", class_="pill")] == [pill] and doc.by_id("sys-link-val").text == text


FREE = "30 (disconnected)"


@pytest.mark.parametrize("devices, nm, radio, can, network", [
    ({"eth0": PORT}, "", "enabled:enabled", "none", ""),
    ({"wlan0": WLAN}, None, "", "unmanaged", ""),
    ({"wlan0": WLAN}, _nm(("wlan0", "10 (unmanaged)", "", "yes")), "enabled:enabled", "unmanaged", ""),
    ({"wlan0": WLAN}, _nm(("wlan0", "20 (unavailable)", "", "yes")), "enabled:disabled", "blocked", ""),
    ({"wlan0": WLAN}, _nm(("wlan0", "20 (unavailable)", "", "yes")), "disabled:enabled", "blocked", ""),
    ({"wlan0": WLAN}, _nm(("wlan0", "20 (unavailable)", "", "yes")), "enabled:enabled", "ok", ""),
    ({"wlan0": WLAN}, _nm(("wlan0", FREE, "", "no")), "enabled:enabled", "no-ap", ""),
    ({"wlan0": WLAN}, _nm(("wlan0", "100 (connected)", "Home\\:Net", "yes")), "enabled:enabled", "ok", "Home:Net"),
], ids=["no card", "no NetworkManager", "not managed", "switched off", "switched off by a key", "not ready", "cannot", "can"])
def test_what_stands_in_the_way_of_an_access_point(tmp_path, devices, nm, radio, can, network):
    got = net_devices.read(_box(tmp_path, devices, nm=nm, radio=radio)[0])
    assert (got["can"], got["devices"][0]["network"]) == (can, network)


@pytest.mark.parametrize("home, card", [(None, "wlx7"), ("wlp2s0", "wlp2s0"), ("", "wlan1")],
                         ids=["the first that can be an access point", "the one its access point names", "it names none"])
def test_the_wifi_card_lhpc_uses(tmp_path, home, card):
    svc, _ = _box(tmp_path, {"wlp2s0": WLAN, "wlx7": WLAN, "wlan1": WLAN}, home=home,
                  nm=_nm(("wlp2s0", FREE, "", "no"), ("wlx7", FREE, "", "yes"), ("wlan1", FREE, "", "no")))
    assert net_devices.wifi_card(svc) == net_devices.read(svc)["card"] == card


def test_a_card_networkmanager_manages_goes_before_one_it_leaves_alone(tmp_path):
    svc, _ = _box(tmp_path, {"wlan0": WLAN, "wlan1": WLAN},
                  nm=_nm(("wlan0", "10 (unmanaged)", "", "yes"), ("wlan1", FREE, "", "yes")))
    got = net_devices.read(svc)
    assert (got["card"], got["can"]) == ("wlan1", "ok")


@pytest.mark.parametrize("home", [None, "wlan0"], ids=["PC", "box with its own access point"])
def test_opening_the_panel_changes_nothing_in_networkmanager(tmp_path, home):
    svc, fake = _box(tmp_path, {"wlan0": WLAN, "eth0": PORT}, nm=_nm(("wlan0", FREE, "", "yes")), home=home)
    view = svc.network_view()
    assert (view["home"], view["can"], view["card"]) == (home is not None, "ok", "wlan0")
    asked = {tuple(c) for c in fake.calls if c[0] == "nmcli"}
    assert SHOW in asked and not {c for c in asked if not _reads(c)}
