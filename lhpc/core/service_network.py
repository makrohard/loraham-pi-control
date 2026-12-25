"""Console Wi-Fi client mode with AP fallback — the Network panel.

An AP-managed box (one whose `lhpc-ap` NetworkManager profile exists) joins an existing
WLAN from the console (scan, pick, password) while that managed AP profile stays the
automatic safety net: NM-native semantics give
"AP on reboot" (client profiles default to autoconnect=no) and "AP within seconds of link
loss" (autoconnect re-evaluation). A single PREFERRED network flips its profile to
autoconnect=yes/priority=10 — NM then picks it at boot when visible — and a retry
watchdog periodically re-attempts it while the box sits on the AP, because NM never
abandons an active connection for a better one and AP-mode scanning is unreliable on
brcmfmac.

Identity is the NM profile UUID everywhere (SSIDs/names are not unique); the SSID is
display-only. The PSK never appears in argv/logs/state/responses: profiles are created
WITHOUT the secret and activated via `nmcli connection up <uuid> passwd-file <file>`
(0600, unlinked AFTER nmcli returns — nmcli reads it during activation — and on every other
exit of the helper, or when an abandoned pending record is pruned); with
psk-flags=0 NM persists the supplied system secret into its own root-owned keyfile.

Serialization: one `controller-network-op` reslock + a durable pending record carrying a
random `op_id` resume token — the detached finalize helper is the only caller allowed
past its own fresh record; the helper's runtime is hard-bounded strictly below the
record TTL, it removes the record in `finally`, and the TTL only recovers crashes.

The panel shows the network devices of every box (net_devices.py). The actions above are capability-gated
(`network_supported()`: nmcli present AND the `lhpc-ap` profile exists → AP-managed box, whatever
the image). On any other box the panel makes an access point `lhpc-hotspot` (ap_switch.py), without these
home rules. Every action is authorization-gated via the cached-verdict pattern on
`nmcli general permissions` (file presence cannot work: polkit's rules.d is unreadable
to this process).
"""

from __future__ import annotations

import ipaddress
import json
import re
import secrets
import socket
import time
from typing import ClassVar

from . import ap_fallback, ap_network, ap_switch, net_devices, runtime_fs, wifi_profiles
from .paths import PathContainmentError
from .service_base import ActionResult
from .snapshot_memo import invalidates_snapshot


class NetworkOpsMixin:
    AP_PROFILE: ClassVar[str] = "lhpc-ap"               # the box's own access point, with the home rules above
    HOTSPOT_PROFILE: ClassVar[str] = "lhpc-hotspot"     # the one the panel makes (ap_switch.py), without them
    AP_CIDR_CONFIRM: ClassVar[str] = ap_network.AP_CIDR_CONFIRM
    NETWORK_OP_KEY: ClassVar[str] = "controller-network-op"
    # Pending record TTL recovers ABANDONED/CRASHED helpers only (the helper removes the
    # record in `finally` on every completion path); the helper's own budget stays
    # strictly below it so the record can never expire under a live helper. One exception: its last step, an Apply, may
    # wait for earlier nginx restarts (`webserver_restart.pause_s`); the network lock, held throughout, keeps others out
    # then.
    NET_PENDING_TTL_S: ClassVar[float] = 240.0
    NET_HELPER_BUDGET_S: ClassVar[float] = 120.0        # a join's; an AP start has its own limits (ap_network.py)
    # Preferred-network retry cadence: each attempt costs a bounded AP outage while the
    # WLAN is away, so this is deliberately generous. The panel offers "Retry now".
    NET_RETRY_INTERVAL_S: ClassVar[float] = 600.0
    # Grace after the AP was last seen NOT provably idle. A phone that locks its screen, or that
    # leaves an SSID with no internet (which an AP-mode box by definition has), ends the
    # association while the operator is still sitting in front of the box; a retry would then tear the
    # AP down seconds later. Sized from measurement: the longest observed flap was
    # 63 s and the shortest genuine departure 1172 s, an empty band 1109 s wide between them.
    # The watchdog samples once a minute, so the effective protection is 120-180 s after the real
    # disassociation, not a literal 180 s — still ~2x the longest flap at its worst. One line to
    # move if a longer flap is ever observed.
    AP_CLIENT_GRACE_S: ClassVar[float] = 180.0
    # Capability/authorization verdicts re-probe at most this often — both ways.
    _NET_PROBE_TTL_S: ClassVar[float] = 60.0
    _NET_VIEW_TTL_S: ClassVar[float] = 10.0
    _NM_ACTIVE: ClassVar[tuple] = ("-t", "-f", "UUID,NAME,TYPE,DEVICE", "connection", "show", "--active")
    # NetworkManager actions the Network panel needs (scan/list are already unprivileged):
    # join/save a client profile, plus re-activate the box's own shared AP (wifi.share.*) —
    # without the latter the "Switch access point on" way home is denied and the box strands.
    _NET_ACTIONS: ClassVar[tuple] = ("org.freedesktop.NetworkManager.network-control",
                                     "org.freedesktop.NetworkManager.settings.modify.system",
                                     "org.freedesktop.NetworkManager.wifi.share.open",
                                     "org.freedesktop.NetworkManager.wifi.share.protected")

    # ---- nmcli plumbing --------------------------------------------------------------

    @staticmethod
    def _nm_split(line: str) -> list[str]:
        """Split one `nmcli -t` line on UNESCAPED colons and unescape the fields — NM
        escapes literal colons in values as `\\:` (a plain split(":") would break every
        profile name / SSID containing a colon)."""
        fields: list[str] = []
        cur: list[str] = []
        esc = False
        for ch in line:
            if esc:
                cur.append(ch)
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == ":":
                fields.append("".join(cur))
                cur = []
            else:
                cur.append(ch)
        fields.append("".join(cur))
        return fields

    @staticmethod
    def _nm_values(out: str) -> list[str]:
        """The values of one `nmcli -g` field: nmcli joins them with " | " on one line."""
        return [v.strip() for ln in out.splitlines() for v in ln.split(" | ")] or [""]

    def _nmcli(self, args: list, timeout: float = 15.0, **stdin):
        """(rc, stdout, stderr) of nmcli. `stdin_text`: what it reads, for a password that no process list may show."""
        r = self._system.runner.run(["nmcli", *args], timeout, **stdin)
        return (getattr(r, "returncode", 1), (getattr(r, "stdout", "") or ""),
                (getattr(r, "stderr", "") or ""))

    def _nm_connections(self) -> list[dict]:
        """All NM profiles (`net_devices.connections`); [] also when NetworkManager does not list them."""
        return net_devices.connections(self) or []

    def _nm_active(self, listed=None, timeout: float = 15.0, only: str = "") -> dict:
        """The active wifi connection as {uuid, name} plus the device address, or {}: with two cards the access point
        when it is on, or the one with the uuid or on the card `only`. `listed`: the caller's (rc, out) of `_NM_ACTIVE`,
        so the Wi-Fi and the wired row come from one answer. {} and an empty address can also mean that NetworkManager
        gave no answer: `ap_network.active` tells the two apart."""
        rc, out = listed or self._nmcli(self._NM_ACTIVE, timeout=timeout)[:2]
        rows = [p for p in map(self._nm_split, out.splitlines() if rc == 0 else ())
                if len(p) >= 4 and p[2].startswith("802-11-wireless") and only in ("", p[0], p[3])]
        rows.sort(key=lambda p: (p[1] != self.AP_PROFILE, p[1] != self.HOTSPOT_PROFILE))
        act = {"uuid": rows[0][0], "name": rows[0][1], "device": rows[0][3]} if rows else {}
        if act:
            rc, out, _err = self._nmcli(["-g", "IP4.ADDRESS", "device", "show", act["device"]], timeout=timeout)
            act["address"] = self._nm_values(out)[0] if rc == 0 else ""
            act["address_read"] = rc == 0
        return act

    def _nm_ethernet(self, listed=None) -> dict:
        """The active wired connection as {name, device, address}, or {} (the dashboard's
        Network row: a wired uplink is shown in preference to Wi-Fi). `listed`: as `_nm_active`."""
        rc, out = listed or self._nmcli(self._NM_ACTIVE)[:2]
        eth: dict = {}
        if rc == 0:
            for line in out.splitlines():
                parts = self._nm_split(line)
                if len(parts) >= 4 and parts[2] == "802-3-ethernet":
                    eth = {"name": parts[1], "device": parts[3]}
                    break
        if eth:
            rc, out, _err = self._nmcli(["-g", "IP4.ADDRESS", "device", "show", eth["device"]])
            eth["address"] = self._nm_values(out)[0] if rc == 0 else ""
        return eth

    # ---- gates -----------------------------------------------------------------------

    def _nm_installed(self) -> bool:
        return any(self._system.fs.exists(p) for p in ("/usr/bin/nmcli", "/bin/nmcli"))

    def network_supported(self) -> bool:
        """The home rules' gate: this is an AP-managed box (the `lhpc-ap` NM profile exists)."""
        return self._ap_profile() == self.AP_PROFILE

    def _ap_profile(self) -> str:
        """The name of the box's access point profile: `lhpc-ap`, else `lhpc-hotspot`, else "" (also without nmcli).
        Cached both ways — the profile files themselves live in a
        root-only directory, so the LIST (unprivileged) is the observable truth."""
        if not self._nm_installed():
            return ""
        now = time.monotonic()
        cached = getattr(self, "_net_cap_cache", None)
        if cached is not None and now - cached[1] < self._NET_PROBE_TTL_S:
            return cached[0]
        name = net_devices.ap_profile(self, self._nm_connections()).get("name", "")
        self._net_cap_cache = (name, now)
        return name

    def ap_firewall_gap(self) -> dict | None:
        """NM serves the AP profile (`ipv4.method shared`: DHCP + DNS on the box), but the managed firewall drops both:
        an AP nobody can join. None without a managed firewall or with a complete one that is off, without a shared
        lhpc-ap profile, or with AP rules for its interface and the `firewall_subnet` saved and live, unless the AP still
        runs on another subnet (`restart_gap`). Else {interface, cidr, saved, live, line, commands}; what the profile does
        not name stays "". What proves nothing is a gap too: a firewall only partly installed or with an unfinished change, a
        profile whose details cannot be read. The panel's own `lhpc-hotspot` counts only while its switch is on."""
        state = self._fw_integration_state()
        if state == "absent" or not (name := self._ap_profile()):
            return None
        if name != self.AP_PROFILE and self._nm_active().get("name") != name and not net_devices.ap_profile(
                self, self._nm_connections()).get("autoconnect"):
            return None
        if state == "present" and (self._fw_applied_candidate() or {}).get("off"):
            return None                             # switched off: nothing is dropped
        rc, out, _err = self._nmcli(["-g", "connection.interface-name,ipv4.method,ipv4.addresses",
                                     "connection", "show", name])
        if rc == 10:                                # nmcli: no such connection — the profile is gone
            return None
        if rc != 0:
            return {"interface": "", "cidr": "", "saved": False, "live": False, "commands": [],
                    "line": f"AP profile {name} present but its settings could not be "
                            f"read (nmcli rc {rc}): the firewall's AP rules cannot be checked"}
        iface, method, addrs = [*out.splitlines(), "", "", ""][:3]
        if method.strip() != "shared":
            return None
        if state == "partial":
            return ap_network.partial_gap(self)
        try:
            first = addrs.replace("\\", "").split(",")[0].strip()
            cidr = ap_network.firewall_subnet(self, str(ipaddress.ip_interface(first or ap_network.NM_ADDRESS).network))
        except ValueError:
            cidr = ""
        iface = iface.strip()
        fw = self.config().firewall
        saved = bool(fw.ap_enabled and iface and cidr and fw.ap_interface == iface
                     and fw.ap_cidr == cidr)
        live = bool(iface and cidr) and self._fw_ap_live(iface, cidr)
        if saved and live:
            return ap_network.restart_gap(self, iface, cidr)
        if not iface or not cidr:
            line = (f"AP profile {name} names no interface or subnet the firewall can "
                    "allow: AP clients get no DHCP/DNS (set connection.interface-name)")
            cmds: list = []
        elif live:
            line = (f"AP profile {name}: the firewall's AP rules are live but not saved "
                    f"({iface}, {cidr}): the next firewall apply drops them")
            cmds = [f"lhpc firewall --ap on --ap-interface {iface} --ap-cidr {cidr}"]
        else:
            line = (f"AP profile {name} present but the firewall's AP rules are "
                    f"{'saved, not applied' if saved else 'off'} ({iface}, {cidr}): AP clients "
                    "get no DHCP/DNS")
            cmds = ([] if saved else
                    [f"lhpc firewall --ap on --ap-interface {iface} --ap-cidr {cidr}"])
            cmds += self._fw_apply_lines()
        return {"interface": iface, "cidr": cidr, "saved": saved, "live": live, "line": line,
                "commands": cmds}

    def _fw_ap_live(self, iface: str, cidr: str) -> bool:      # the receipt's AP rules for (iface, cidr), ap_network
        return ap_network.fw_ap_live(self, iface, cidr)

    def _network_authorized(self) -> bool:
        """Cached logind-style verdict on `nmcli general permissions`: both required NM
        actions report `yes` for this process's user. Bounded TTL both ways."""
        now = time.monotonic()
        cached = getattr(self, "_net_auth_cache", None)
        if cached is not None and now - cached[1] < self._NET_PROBE_TTL_S:
            return cached[0]
        rc, out, _err = self._nmcli(["-t", "-f", "PERMISSION,VALUE", "general",
                                     "permissions"])
        got = {}
        if rc == 0:
            for line in out.splitlines():
                perm, _, val = line.partition(":")
                got[perm.strip()] = val.strip()
        ok = all(got.get(a) == "yes" for a in self._NET_ACTIONS)
        self._net_auth_cache = (ok, now)
        return ok

    # ---- pending record (op_id resume token; TTL recovers crashes only) --------------

    def _net_pending_path(self):
        return self._paths.under("state", "network-pending.json")

    def _net_outcome_path(self):
        return self._paths.under("state", "network-outcome.json")

    def _net_retry_path(self):
        return self._paths.under("state", "network-retry.json")

    def _net_pending_blocked(self, token: str = "") -> tuple[str, str] | None:
        """(reason, tag) while a network operation is pending THIS boot and younger than
        the TTL — unless `token` matches the record's op_id (the detached helper resuming
        its OWN operation). Mirrors the power-pending validation: malformed refuses and is
        kept; valid stale/other-boot records are pruned; an unreadable boot id refuses."""
        import math as _math
        p = self._net_pending_path()
        try:
            if not p.exists():
                return None
        except OSError:
            return ("the network-pending marker could not be checked — refusing",
                    "network-pending")
        try:
            rec = json.loads(runtime_fs.read_text_regular(self._paths, p, max_bytes=4096)
                             or "")
            bid = rec["boot_id"]
            up0 = rec["requested_uptime"]
            op_id = rec["op_id"]
            if (not isinstance(bid, str) or not bid
                    or not isinstance(op_id, str) or not op_id
                    or isinstance(up0, bool) or not isinstance(up0, (int, float))
                    or not _math.isfinite(up0) or up0 < 0):
                raise ValueError("malformed network-pending marker")
            up0 = float(up0)
        except Exception:
            return (f"a network-pending marker is unreadable ({p}) — refusing network "
                    "actions; inspect it and delete it if it is stale", "network-pending")
        from .lifecycle import current_boot_id
        cur = current_boot_id()
        if not cur:
            return ("a network operation may be pending and this boot's identity cannot "
                    "be read — refusing", "network-pending")
        if bid != cur:
            self._safe_unlink(p)
            self._net_drop_secret(op_id)
            return None
        try:
            now_up = float((self._system.fs.read_text("/proc/uptime", 128) or "")
                           .split()[0])
        except (OSError, ValueError, IndexError):
            return ("a network operation is pending and its age cannot be determined — "
                    "refusing", "network-pending")
        if now_up - up0 >= self.NET_PENDING_TTL_S:
            self._safe_unlink(p)              # abandoned/crashed helper — TTL recovery
            self._net_drop_secret(op_id)
            return None
        if token and token == op_id:
            return None                       # the operation's OWN helper resumes
        return ("a network operation is in progress (connect/finalize) — retry in a "
                "moment", "network-pending")

    def _net_op_lock(self, op: str, target: str = "", token: str = ""):
        """ExitStack holding the network-op reslock, with the pending gate checked UNDER
        the lock. Returns (stack, err): err is a typed refusal string or None."""
        import contextlib

        from . import reslock
        stack = contextlib.ExitStack()
        try:
            stack.enter_context(reslock.operation_lock(self._paths, self.NETWORK_OP_KEY,
                                                       op, target))
        except reslock.ResourceBusy as busy:
            stack.close()
            return None, f"another network operation is running ({busy})"
        except OSError as exc:                      # a full disk
            stack.close()
            return None, f"the lock of the network operations cannot be written ({exc})"
        blocked = self._net_pending_blocked(token=token)
        if blocked is not None:
            stack.close()
            return None, blocked[0]
        return stack, None

    # ---- views -----------------------------------------------------------------------

    def network_view(self) -> dict:
        """Cached panel/dashboard state (GET-safe beyond the bounded cache refresh). `home`: the box has its own
        `lhpc-ap` profile; `ap`: the name of the one it has; `cuts`: the only connection an access point on `card`
        would cut; `devices`, `card`, `can`: see `net_devices.read`."""
        now = time.monotonic()
        cached = getattr(self, "_net_view_cache", None)
        if cached is not None and now - cached[1] < self._NET_VIEW_TTL_S:
            return cached[0]
        self._net_cap_cache = None          # a failed start removes the profile it made in another process
        view: dict = {"home": self.network_supported(), "ap": (name := self._ap_profile()), **net_devices.read(self)}
        view["authorized"] = self._network_authorized()
        if not view["authorized"]:
            import getpass

            from . import deps as deps_mod
            view["install"] = deps_mod.network_rule_install_cmd(getpass.getuser())
        act = self._nm_active(listed := self._nmcli(self._NM_ACTIVE)[:2])   # one answer, both rows
        view["mode"] = ("ap" if name and act.get("name") == name
                        else ("client" if act else "off"))
        view["ap_firewall"] = self.ap_firewall_gap()        # an AP nobody can join
        view["ap_cidr"] = ap_network.effective(self)        # the Network panel's AP subnet field
        view["ap_cidr_confirm"] = ap_network.AP_CIDR_CONFIRM
        view["without_login"] = ap_network.without_login(self)      # the question asks for the tick then
        view["ap_restart"] = ap_network.restart_due(self, act)      # the AP still runs on another subnet
        view["active"] = act
        view["ethernet"] = self._nm_ethernet(listed)
        view["ap_ssid"] = ""
        if name:
            rc, out, _err = self._nmcli(["-g", "802-11-wireless.ssid", "connection", "show", name])
            view["ap_ssid"] = self._nm_split(out.strip())[0] if rc == 0 else ""       # nmcli escapes ":"
        conns = self._nm_connections()
        view["ap_auto"] = bool(net_devices.ap_profile(self, conns).get("autoconnect"))      # it starts by itself
        stored = [c for c in conns if c["type"].startswith("802-11-wireless")
                  and c["name"] not in (self.AP_PROFILE, self.HOTSPOT_PROFILE)]
        view["cuts"] = ({} if view["mode"] == "ap" else
                        net_devices.only_connection(view["devices"], view["card"], {c["name"] for c in stored if c["autoconnect"]}))
        pref = self._net_preferred()
        in_use = {line.partition(":")[0] for line in listed[1].splitlines()} if listed[0] == 0 else set()
        for c in stored:
            c["preferred"], c["active"] = c["uuid"] == pref.get("uuid"), c["uuid"] in in_use
        view["join_cards"] = net_devices.choice(view, for_ap=False)
        view["stored"] = stored
        view["preferred"] = pref
        view["hostname"] = socket.gethostname()
        view["outcome"] = self._net_outcome()
        view["off_refused"] = ap_switch.off_refusal(self, view) if view["mode"] == "ap" else ""
        view["scan"] = list(getattr(self, "_net_scan_cache", ((), 0.0))[0]) \
            if now - getattr(self, "_net_scan_cache", ((), 0.0))[1] < 120.0 else []
        view["pending"] = self._net_pending_blocked() is not None
        self._net_view_cache = (view, now)
        return view

    def _net_outcome(self) -> dict:
        """What the detached helper wrote last, {} without a record."""
        try:
            rec = json.loads(runtime_fs.read_text_regular(self._paths, self._net_outcome_path(), max_bytes=8192) or "")
            return rec if isinstance(rec, dict) else {}
        except Exception:
            return {}

    def _net_watched(self) -> bool:
        """Whether the minute watch has work on this box: its access point, or a joined network's console step that waits."""
        return bool(self._ap_profile()) or self._net_outcome().get("console") == "pending"

    def _console_url(self, host: str) -> str:
        """The console's address on `host`, from the saved webserver listener (scheme + port)."""
        ws = self.config().webserver
        return f"{ws.scheme}://{host}:{ws.port}"

    def _net_view_invalidate(self) -> None:
        self._net_view_cache = None

    @invalidates_snapshot
    def network_scan(self) -> ActionResult:
        """POST-triggered rescan. Results land in a short-lived cache the panel renders."""
        if not ("scan" in ap_switch.actions(self) and self._network_authorized()):
            return ActionResult(False, "network controls are not available on this box")
        ap = self._ap_profile() or self.AP_PROFILE
        view = self.network_view() if len(net_devices.cards(self)) > 1 else {}
        card = next((c["device"] for c in view["join_cards"] if c["device"] != view["active"]["device"]), "") \
            if view.get("mode") == "ap" else ""
        rc, out, err = self._nmcli(["-t", "-f", "SSID,SIGNAL,SECURITY", "device", "wifi", "list",
                                    *(["ifname", card] if card else []), "--rescan", "yes"], timeout=30.0)
        if rc != 0:
            return ActionResult(False, f"Wi-Fi scan failed: {err.strip()[:200]}")
        best: dict = {}
        # The box's own broadcast SSID comes from the AP PROFILE (hostname is only the
        # image convention — not a reliable filter): ask NM, fall back to the hostname.
        own = ap_network.ssid(self)
        for line in out.splitlines():
            parts = self._nm_split(line)
            if len(parts) < 3:
                continue
            ssid, sig, sec = parts[0], parts[1], parts[2]
            if not ssid or ssid == own:
                continue
            try:
                sigv = int(sig)
            except ValueError:
                sigv = 0
            if ssid not in best or sigv > best[ssid]["signal"]:
                best[ssid] = {"ssid": ssid, "signal": sigv, "security": sec or "open"}
        rows = sorted(best.values(), key=lambda r: -r["signal"])
        self._net_scan_cache = (rows, time.monotonic())
        self._net_view_invalidate()
        if not rows and not card and self._nm_active().get("name") == ap:
            # While the card HOSTS the AP the radio cannot survey other channels —
            # the scan sees only itself (fresh and cached alike). Manual entry is the
            # commissioning path; say so instead of a bare "found 0".
            return ActionResult(True, "found 0 networks — scanning is limited while this "
                                      "box runs its own AP; enter the network name below")
        return ActionResult(True, f"found {len(rows)} network(s)")

    # ---- preferred-network setting ---------------------------------------------------

    def _net_preferred_path(self):
        return self._paths.under("state", "network-preferred.json")

    def _net_preferred(self) -> dict:
        try:
            rec = json.loads(runtime_fs.read_text_regular(
                self._paths, self._net_preferred_path(), max_bytes=1024) or "")
            return rec if isinstance(rec, dict) and rec.get("uuid") else {}
        except Exception:
            return {}

    # ---- connect ---------------------------------------------------------------------

    @invalidates_snapshot
    def network_connect(self, *, ssid: str = "", uuid: str = "", psk: str = "",
                        allow_console: bool = True, without_login: bool = False, apply: bool = False,
                        card: str = "") -> ActionResult:
        """Join a WLAN: new (ssid [+psk]) or a stored profile (uuid), on the Wi-Fi card `card` ("" = the best one).
        Respond-first: the detached finalize helper performs the activation and writes the outcome the panel shows.
        `without_login`: the question named what has no login (its `data`), and `allow_console` was ticked under that."""
        host = socket.gethostname()
        card, no_card = net_devices.join_card(self, card, uuid, apply)
        label, home = ssid or uuid, self.network_supported() and card in ("", net_devices.wifi_card(self))
        if no_card:
            return ActionResult(False, f"Cannot join '{label}': {no_card}")
        if not apply:
            named = ap_network.without_login(self) if allow_console else []
            details = [
                f"  [warn] this box's AP goes DOWN the moment it joins '{label}' — your "
                "session ends",
                f"  [your device] your phone/PC STAYS on the dead AP until YOU switch its "
                f"Wi-Fi back to '{label}' (or your normal network) — do that first, THEN "
                "look for the box",
                f"  [find] PC/iPhone: {self._console_url(host + '.local')}. Android phones: the box "
                "asks your router for its local DNS name during the join (works on most "
                "home routers, whatever their domain) — the exact phone address appears "
                "in the join outcome on this panel, with the plain IP as the fallback",
                *([] if named else ["  [console] allowed from the joined network automatically — the nginx allowlist and "
                                    "your client certificate stay the gate"] if allow_console else
                  ["  [console] NOT allowed from the joined network (checkbox off) — SSH port 22 stays reachable; the AP "
                   "returns if the join fails"]),
                "  [self-heal] wrong password / network gone -> the box is back as its "
                "own AP within about a minute",
            ]
            if not home:
                details = ap_switch.join_details(self, label, bool(ssid), details[2], allow_console, named, card)
            return ActionResult(True, f"Join Wi-Fi network '{label}'{f' on the Wi-Fi card {card}' if card else ''}?",
                                data={"own_ap": home, "card": card, "without_login": named}, details=details)
        if "connect" not in ap_switch.actions(self):
            return ActionResult(False, "network controls are not available on this box")
        if not self._network_authorized():
            import getpass

            from . import deps as deps_mod
            fix = deps_mod.network_rule_install_cmd(getpass.getuser())
            return ActionResult(False, "this box does not authorize the operator for "
                                       "NetworkManager control.",
                                details=["  install the authorization, then retry:",
                                         *(f"    {ln}" for ln in fix.splitlines())])
        # Joining drops the AP: if the firewall is not live-verified for the current console
        # intent, the console would be unreachable on the new network. Refuse BEFORE dropping the AP;
        # the gate names the exact command. Checkbox-off joins skip this (an SSH-only box, accepted).
        if allow_console:
            allowed, gate_msg, gate_cmds = self._net_console_gate()
            if not allowed:
                return ActionResult(False,
                                    "Cannot join yet: this box's firewall is not verified "
                                    "for the current console rules, which would block the "
                                    "console on the new network. Apply the firewall (over "
                                    "SSH or from this AP session), then join.",
                                    details=[f"  {gate_msg}"],
                                    next_commands=gate_cmds)
        stack, err = self._net_op_lock("network-connect", label)
        if err:
            return ActionResult(False, f"Cannot join '{label}': {err}")
        with stack:
            created = False
            if not uuid:
                if not ssid:
                    return ActionResult(False, "Cannot join: no network given")
                args = ["connection", "add", "type", "wifi", "ifname", card or net_devices.wifi_card(self),
                        "con-name", ssid, "ssid", ssid,
                        "connection.autoconnect", "no",
                        "connection.autoconnect-priority", "0"]
                if psk:
                    args += ["802-11-wireless-security.key-mgmt", "wpa-psk"]
                rc, out, cerr = self._nmcli(args)
                m = re.search(r"\(([0-9a-f-]{36})\)", out or "")
                if rc != 0 or not m:
                    return ActionResult(False, f"Cannot create the Wi-Fi profile: "
                                               f"{(cerr or out).strip()[:200]}")
                uuid = m.group(1)
                created = True
            else:
                if not any(c["uuid"] == uuid for c in self._nm_connections()):
                    return ActionResult(False, "Cannot join: no stored network with that "
                                               "id — rescan and pick again")

            why = self._net_hand_over({"op": "connect", "uuid": uuid, "ssid": ssid, "allow_console": bool(allow_console),
                                       "without_login": bool(allow_console and without_login), "made": created, "card": card}, psk)
            if why:     # A profile THIS call created goes again. A profile the operator had stored stays.
                return ActionResult(False, f"Cannot join: {why} — nothing was changed{self._net_drop_made(uuid) if created else ''}")
            self._net_view_invalidate()
            return ActionResult(True,
                                f"Joining '{label}' — " + ("this box's AP goes down NOW; " if home else "") + "find "
                                f"the console at {self._console_url(host + '.local')} on that "
                                "network (outcome appears on the Network panel).",
                                details=[f"  [log] {self._paths.under('logs', 'network-connect.log')}"])

    def _net_drop_made(self, uuid: str) -> str:
        """Remove the profile a failed join created: no stray stored network behind it. "" or what to add to its message."""
        return "" if self._nmcli(["connection", "delete", uuid])[0] == 0 else (
            " — but the Wi-Fi profile it created could not be removed: forget it on the Network panel")

    def _net_hand_over(self, rec: dict, psk: str) -> str:
        """Leave a join or an AP start to the detached finalize helper: the password file, the pending record, the spawn.
        "" or why not, with nothing of it left. The caller holds the network-op lock."""
        import sys

        from .lifecycle import current_boot_id
        if not (boot_id := current_boot_id()):
            return "the boot id cannot be read"
        try:
            up0 = float((self._system.fs.read_text("/proc/uptime", 128) or "").split()[0])
        except (OSError, ValueError, IndexError):
            return "/proc/uptime is unreadable"
        op_id, marker = secrets.token_hex(16), self._net_pending_path()
        # passwd-file format: `setting.property:secret`. Written 0600; the HELPER
        # unlinks it AFTER nmcli returns (nmcli reads it during activation).
        pwfile = self._paths.under("state", f"network-psk-{op_id}")
        # pwfile and allow_console come only from the pending record, never
        # from the command line — no secrets-adjacent path in a command line.
        rec = {**rec, "boot_id": boot_id, "requested_uptime": up0, "op_id": op_id, "pwfile": str(pwfile) if psk else ""}
        what = "the Wi-Fi password could not be written"
        try:
            if psk:
                runtime_fs.atomic_write(self._paths, pwfile, f"802-11-wireless-security.psk:{psk}\n", 0o600)
            what = "could not record the pending operation"
            runtime_fs.atomic_write(self._paths, marker, json.dumps(rec), 0o600)
            what = "the helper could not be spawned"
            if self._lifecycle()._spawn([sys.executable, "-m", "lhpc", "_network-finalize", "--uuid", rec["uuid"],
                                         "--op-id", op_id, "--delay", "1.5"],
                                        self._paths.under("logs", "network-connect.log")) is not None:
                self._net_view_invalidate()
                return ""
            why = "no pid"
        except (OSError, PathContainmentError) as exc:
            why = str(exc)
        self._safe_unlink(marker)
        self._safe_unlink(pwfile)
        return f"{what} ({why})"

    # ---- the detached finalize helper (CLI plumbing `lhpc _network-finalize`) --------

    def _net_drop_secret(self, op_id) -> None:
        """Best-effort removal of the canonical passphrase file of `op_id` (idempotent). Only a
        plain token names a file: nothing else under `state/` is reachable through it."""
        if isinstance(op_id, str) and re.fullmatch(r"[A-Za-z0-9]+", op_id):
            self._safe_unlink(self._paths.under("state", f"network-psk-{op_id}"))

    @invalidates_snapshot
    def network_finalize(self, *, uuid: str, op_id: str, delay: float = 1.5) -> int:
        """Runs DETACHED after the connect response: activation + lease + console CIDR.
        Hard-bounded strictly below NET_PENDING_TTL_S (one exception: see there); removes the
        pending record in `finally` (the TTL recovers crashes only). Exit code is for the log. Whatever the
        exit — a refusal before the activation included — the passphrase file of this op_id
        is gone afterwards."""
        try:
            return self._network_finalize(uuid=uuid, op_id=op_id, delay=delay)
        finally:
            self._net_drop_secret(op_id)

    def _network_finalize(self, *, uuid: str, op_id: str, delay: float) -> int:
        time.sleep(max(0.0, delay))
        deadline = time.monotonic() + self.NET_HELPER_BUDGET_S
        marker = self._net_pending_path()
        # The gate must REQUIRE a record that this helper OWNS (op_id AND uuid match), FRESH and of the
        # CURRENT BOOT, checked HERE: _net_pending_blocked PRUNES stale records and passes. Every option,
        # including the secrets-file path, comes from the record, never from argv. Else it touches NOTHING.
        try:
            rec = json.loads(runtime_fs.read_text_regular(self._paths, marker,
                                                          max_bytes=4096) or "")
        except Exception:
            rec = None
        if (not isinstance(rec, dict) or rec.get("op_id") != op_id
                or rec.get("uuid") != uuid):
            return 1
        from .lifecycle import current_boot_id
        cur_boot = current_boot_id()
        try:
            now_up = float((self._system.fs.read_text("/proc/uptime", 128) or "")
                           .split()[0])
        except (OSError, ValueError, IndexError):
            return 1
        up0 = rec.get("requested_uptime")
        if (not cur_boot or rec.get("boot_id") != cur_boot
                or isinstance(up0, bool) or not isinstance(up0, (int, float))
                or not (0.0 <= now_up - float(up0) < self.NET_PENDING_TTL_S)):
            return 1                          # stale / other-boot / malformed: never act
        # Its shape is validated strictly: no coercion (bool("false") is True), no secrets path but the per-op
        # one this service writes (it gets unlinked). No `without_login` (an older record) = no.
        op, own = rec.get("op"), rec.get("ssid") == self.HOTSPOT_PROFILE
        allow_console, without_login = rec.get("allow_console"), rec.get("without_login", False)
        pwfile = rec.get("pwfile", "")
        canonical_pw = str(self._paths.under("state", f"network-psk-{op_id}"))
        if (op not in ("connect", "ap", "console", "off", "remove") or not isinstance(allow_console, bool)
                or not isinstance(without_login, bool) or (without_login and not allow_console)
                or not isinstance(card := rec.get("card", ""), str) or not isinstance(pwfile, str) or pwfile not in ("", canonical_pw)
                or (op in ("off", "remove") and (allow_console or pwfile)) or (op == "console" and (pwfile or not allow_console)) or (op == "remove" and not own)
                or (op == "ap" and not own and (allow_console or pwfile))):
            return 1                                    # malformed record: never act
        # Hold the network-op lock for the WHOLE finalize (others are already refused by
        # the fresh record; the lock additionally excludes a duplicate helper).
        import contextlib as _ctx

        from . import reslock as _reslock
        _lockstack = _ctx.ExitStack()
        try:
            _lockstack.enter_context(_reslock.operation_lock(
                self._paths, self.NETWORK_OP_KEY, "network-finalize", uuid))
        except _reslock.ResourceBusy:
            _lockstack.close()
            return 1
        outcome: dict = {"ok": False, "op": op, "uuid": uuid, "console": "off"}
        try:
            if op == "ap":
                rc = ap_network.start(self, uuid, rec.get("cidr"), outcome, pwfile,
                                      made=own and rec.get("made") is True, was=card if own else "",
                                      armed=rec.get("armed") is True)
                if rc == 0 and allow_console:
                    self._net_open_console(outcome, without_login)
                return rc
            if op == "console":                    # to an access point that was switched on without a start
                outcome.update(ok=True, address=ap_network.set_address(self), cidr=ap_network.effective(self))
                self._net_open_console(outcome, without_login)
                return 0
            if op in ("off", "remove"):
                return ap_switch.finish_off(self, uuid, op == "remove", outcome)
            home = self.network_supported()
            made = rec.get("made") is True and not home
            own_card = net_devices.wifi_card(self) if home or not card else ""
            card = card or own_card
            back = ("the box returns as its own AP" if home and card == own_card else
                    "the box's own access point was not touched" if home else "the box goes back to a Wi-Fi it knows, if one is in range")
            # Activation. The passwd-file is read BY nmcli during `up`, so it is
            # unlinked AFTER the call returns — success and failure alike.
            args = ["connection", "up", uuid, "ifname", card]
            if pwfile:
                args += ["passwd-file", pwfile]
            try:
                rc, _out, err = self._nmcli(args, timeout=45.0)
            finally:
                if pwfile:
                    from pathlib import Path as _P
                    self._safe_unlink(_P(pwfile))
            if rc != 0:
                outcome["error"] = f"activation failed: {err.strip()[:300]} — {back}{self._net_drop_made(uuid) if made else ''}"
                return 1
            # Lease: poll until the active connection is OUR uuid with an address.
            addr = ""
            while time.monotonic() < deadline:
                if address := self._nm_active(only=uuid).get("address"):
                    addr = address
                    break
                time.sleep(2.0)
            if not addr:
                outcome["error"] = f"no IP address received in time{self._net_drop_made(uuid) if made else ''}"
                return 1
            # only now: a new profile that connects automatically starts at once, without its password
            if made and self._nmcli(["connection", "modify", uuid, "connection.autoconnect", "yes"])[0] != 0:
                outcome["note"] = "forget this network and join it again, else the box does not join it by itself: that could not be stored"
            outcome["ok"] = True
            outcome["address"] = addr
            outcome["ssid"] = next((c["name"] for c in self._nm_connections()
                                    if c["uuid"] == uuid), "")
            cidr = str(ipaddress.ip_interface(addr).network)
            outcome["cidr"] = cidr
            # Router-DNS name: most home routers register the DHCP hostname in their local
            # DNS (fritz.box, .lan, …) — the ONE name phones can use (Android browsers do
            # not resolve .local, and raw IPs are undiscoverable without router access).
            host = socket.gethostname()
            _rcD, dom_out, _eD = self._nmcli(["-g", "DHCP4.OPTION", "device", "show", card])
            opts = dict(o.partition(" = ")[::2] for o in self._nm_values(dom_out)) if _rcD == 0 else {}
            domain = opts.get("domain_name", "")
            if domain:
                outcome["fqdn"] = f"{host}.{domain}"
            # The join often brings the box its FIRST NTP sync — heal a CRL the clock jump
            # just expired before the operator's cert is refused (the watchdog re-checks).
            try:
                self.crl_refresh_if_expired()
            except Exception:
                pass
            if allow_console:
                self._net_open_console(outcome, without_login)
            return 0
        except Exception as exc:  # a detached helper must never die silently
            outcome["error"] = f"finalize failed: {exc}"
            return 1
        finally:
            try:
                up = float((self._system.fs.read_text("/proc/uptime", 128) or "0 0")
                           .split()[0])
            except (OSError, ValueError, IndexError):
                up = 0.0
            outcome["finished_uptime"] = up
            try:
                runtime_fs.atomic_write(self._paths, self._net_outcome_path(),
                                        json.dumps(outcome), 0o600)
            except (OSError, PathContainmentError):
                pass
            self._safe_unlink(marker)         # completion cleanup — TTL is for crashes
            _lockstack.close()

    def _net_open_console(self, outcome: dict, without_login: bool) -> None:
        """Open the console to the network `outcome` names, and say there what came of it."""
        host = socket.gethostname()
        names = [host, f"{host}.local", *([outcome["fqdn"]] if outcome.get("fqdn") else [])]
        state, pending_cmd, msg = self._network_extend_console(outcome["cidr"], ip=outcome["address"].split("/")[0],
                                                               extra_dns=names, without_login=without_login)
        outcome["without_login"] = ap_network.without_login(self, outcome["cidr"])      # as saved now
        outcome["console"] = state               # applied | pending | refused | error
        outcome["console_detail"] = msg
        if state == "pending" and pending_cmd:
            outcome["firewall_cmd"] = pending_cmd

    def _net_exposure(self, cfg, cidr: str, without_login: bool = False) -> tuple[list, list]:
        """(the console's allowed networks with `cidr` added, what forbids opening the console `cfg` to them). One that is
        open to every network already stays as it is. `without_login`: the red question was answered with yes, which
        stands for the strong phrase here, except for a public range."""
        from . import webserver as _ws
        from .config import WebserverConfig
        if cfg.remote_exposed and _ws.cidr_set_is_public(cfg.allowed_cidrs):
            return list(cfg.allowed_cidrs), []
        union = list(dict.fromkeys([*cfg.allowed_cidrs, cidr]))
        plan = _ws.plan_exposure(WebserverConfig(bind="0.0.0.0", port=cfg.port, scheme=cfg.scheme, remote_exposed=True,
                                                 access_mode=cfg.access_mode, allowed_cidrs=tuple(union)))
        return union, self._exposure_missing(plan, confirm=True, confirm_public=without_login and not plan["public"],
                                             cidr_flag="(console checkbox)")

    def _net_console_gate(self) -> tuple[bool, str, list]:
        """The firewall's (allowed, message, commands) for the console on a network the box is about to be reached from."""
        try:
            return self.firewall_gate_activation(self._prospective_nginx_ports())
        except Exception as exc:
            # An unverifiable firewall fails CLOSED — changing the network on an unknown
            # ruleset is exactly the lockout this gate exists to prevent.
            return False, f"firewall state unverifiable ({exc})", []

    def _network_extend_console(self, cidr: str, ip: str = "",
                                extra_dns=(), without_login: bool = False) -> tuple[bool, str, str]:
        """(applied, pending_sudo_cmd, message). Phase 1 under the RAW config lock: fresh load -> union
        (CIDRs, and the joined address/names as certificate SANs, so that a phone finds the name it used)
        -> exposure gate -> save with `hold_lock=False` (a re-acquiring save would self-contend). Between
        phases: reissue the server certificate (fail-soft). Phase 2 OUTSIDE any lock: `webserver_apply()`,
        which fails closed at the firewall gate while the firewall is not verified for the current intent.
        A `no-auth` listener gets the network only with `without_login` (`_net_exposure`)."""
        from . import config as _config
        try:
            with _config.config_lock(self._paths):
                cfg = _config.load_config(self._paths).webserver
                union, missing = self._net_exposure(cfg, cidr, without_login)
                ip_sans = list(dict.fromkeys([*cfg.ip_sans, *( [ip] if ip else [] )]))
                dns_sans = list(dict.fromkeys([*cfg.dns_sans,
                                               *(d for d in extra_dns if d)]))
                if missing:
                    # A POLICY refusal is "refused", never "pending" — nothing was
                    # saved, so there is nothing a later retry could legitimately apply.
                    return ("refused", "", "console not extended — unmet requirement(s): "
                            + "; ".join(missing))
                _config.save_webserver_config(self._paths, bind="0.0.0.0",
                                              remote_exposed=True,
                                              allowed_cidrs=union, ip_sans=ip_sans,
                                              dns_sans=dns_sans, hold_lock=False)
                # The STACK PROXIES carry their OWN allowlists: without the joined CIDR each would
                # answer 403 there. Under the same held lock.
                full = _config.load_config(self._paths)
                for sid, swc in (full.stackweb or {}).items():
                    if (swc.enabled and swc.remote and (without_login or swc.access_mode != "no-auth")
                            and cidr not in swc.allowed_cidrs):
                        _config.save_stackweb_config(
                            self._paths, sid,
                            allowed_cidrs=list(dict.fromkeys([*swc.allowed_cidrs, cidr])),
                            hold_lock=False)
        except Exception as exc:
            return ("error", "", f"console extension failed: {exc}")
        self._invalidate_config()
        # Reissue the server cert for the new SANs BEFORE the apply serves it. Fail-soft
        # (same contract as _expose_add_san_and_reissue): a missing CA must not undo the
        # console extension — the operator just keeps the by-name cert warning. It never
        # fails silently: `cert_note` goes into the outcome's message.
        cert_note = ""
        try:
            from . import config as _cfgmod
            from . import pki as _pki
            from .service_system import clock_verified
            from .service_webserver import CERT_UNREADABLE, KEY_UNREADABLE
            # Same rule as every other issuing path: an unverified clock may not date a
            # certificate -- unless the clock is unverified AND the PKI is still PROVISIONAL, in
            # which case the reissue uses the fixed provisional window (no clock involved) and the
            # marker stays for the watchdog to normalise. A verified clock dates it, as `init`
            # does. Fail-soft like the rest of this block -- the console extension itself stands,
            # and the operator keeps the by-name cert warning until the clock is fixed.
            with self._pki_lock("wlan-join-reissue"):
                # Decide INSIDE the lock, immediately before issuing. Joining a WLAN is exactly
                # what brings the first NTP sync, so the watchdog may normalise and clear the
                # marker while this call waits for the lock -- a decision taken earlier would
                # then mint a provisional leaf with the marker gone, which nothing normalises.
                # The replacement is decided here too: no name missing from the INSTALLED
                # certificate -> nothing issued; a new name -> an automatic keep-key reissue
                # (no prompt in a detached helper) that names old and new.
                self._invalidate_config()            # FRESH from disk under the lock, not the memo
                fresh = self.config().webserver
                dns, ips = self._exposure_target(fresh, ip)
                state, rep, why = self._replacement_for(ip, dns, ips, any_name=True)
                if state == "unreadable":
                    cert_note = f"{CERT_UNREADABLE} ({why})"
                elif state == "covered":
                    cert_note = "the installed certificate already names this network"
                elif (key := _pki.server_key_state(self._paths)[0]) == "unreadable":
                    cert_note = KEY_UNREADABLE
                else:
                    validity = None
                    if _pki.provisional_pending(self._paths) and not clock_verified()[0]:
                        validity = _pki.PROVISIONAL_VALIDITY
                    else:
                        ok, _why = clock_verified()
                        if not ok:
                            raise RuntimeError("clock unverified")
                    if (tuple(fresh.dns_sans), tuple(fresh.ip_sans)) != (dns, ips):
                        _cfgmod.save_webserver_config(self._paths, dns_sans=list(dns),
                                                      ip_sans=list(ips))
                        self._invalidate_config()
                    _pki.issue_server_cert(self._paths, dns_sans=list(dns), ip_sans=list(ips),
                                           days=fresh.server_cert_days, validity=validity,
                                           keep_key=(key == "present"))
                    if state == "due":
                        new = _pki.server_cert_names(self._paths)
                        new_fp = new[1][2] if new[0] == "names" else "?"
                        kept = "the key kept" if key == "present" else "a new key"
                        cert_note = (f"server certificate REPLACED ({kept}): {rep.sentence()} "
                                     f"(fp {new_fp[:16]}…)")
        except Exception as exc:
            cert_note = f"server certificate NOT reissued ({exc})"
        if cert_note:        # the detached helper's stdout is logs/network-connect.log
            print(f"network-connect: {cert_note}", flush=True)
        note = f"; {cert_note}" if cert_note else ""
        res = self.webserver_apply()
        if res.ok:
            return ("applied", "", f"console allowed from {cidr}{note}")
        # Config IS saved here — "pending" means exactly "saved, apply gate-blocked": the
        # watchdog may legitimately retry the apply. No fabricated fallback command: only
        # the gate's real rendered command, or nothing.
        cmd = next((c for c in (res.next_commands or []) if "firewall-apply" in c), "")
        return (("pending", cmd, res.summary + note) if cmd
                else ("error", "", res.summary + note))

    def ap_cidr(self) -> str:                                         # the setting, else the default
        return ap_network.effective(self)

    @invalidates_snapshot
    def network_set_ap_cidr(self, value: str, confirm: str) -> ActionResult:    # the one apply (ap_network)
        return ap_network.set_ap_cidr(self, value, confirm)

    @invalidates_snapshot
    def network_ap_now(self, apply: bool = False, *, ssid: str = "", psk: str = "", allow_console: bool = True,
                       without_login: bool = False, card: str = "") -> ActionResult:
        """Switch the access point on (operator ruling: client mode needs a way home), or restart the running one on the set
        subnet. A switch to `lhpc-ap` clears a preferred network of its card first, else the watchdog would join it again
        within the retry interval. The other arguments are for the panel's own access point. Respond-first, as a join."""
        return ap_switch.switch_on(self, ssid, psk, allow_console, card, without_login) if apply else ap_switch.question(self)

    @invalidates_snapshot
    def network_ap_on(self, apply: bool = False, *, ssid: str = "", psk: str = "", allow_console: bool = False,
                      without_login: bool = False, card: str = "") -> ActionResult:
        """Switch the access point on: it starts when no network can be joined, and what is connected stays connected."""
        return ap_switch.switch_on(self, ssid, psk, allow_console, card, without_login, now=False) if apply else ap_switch.on_question(self)

    @invalidates_snapshot
    def network_ap_off(self, *, remove: bool = False, apply: bool = False, at_box: bool = False) -> ActionResult:
        """Switch the access point off, or remove the one the panel made. `at_box`: asked at the box itself."""
        return ap_switch.switch_off(self, remove=remove, apply=apply, at_box=at_box)

    # ---- prefer / forget / retry -----------------------------------------------------

    @invalidates_snapshot
    def network_prefer(self, uuid: str, on: bool) -> ActionResult:
        if not (self.network_supported() and self._network_authorized()):
            return ActionResult(False, "network controls are not available on this box")
        conns = self._nm_connections()
        target = next((c for c in conns if c["uuid"] == uuid
                       and c["type"].startswith("802-11-wireless")
                       and c["name"] != self.AP_PROFILE), None)
        if target is None:
            return ActionResult(False, "no stored Wi-Fi network with that id")
        stack, err = self._net_op_lock("network-prefer", target["name"])
        if err:
            return ActionResult(False, f"Cannot change preference: {err}")
        with stack:
            # Intent FIRST (the watchdog reconciles NM to it after partial failures).
            try:
                if on:
                    runtime_fs.atomic_write(self._paths, self._net_preferred_path(),
                                            json.dumps({"uuid": uuid,
                                                        "ssid": target["name"]}), 0o600)
                else:
                    self._safe_unlink(self._net_preferred_path())
            except (OSError, PathContainmentError) as exc:
                return ActionResult(False, f"could not persist the preference ({exc})")
            problems = self._net_apply_preference(conns, uuid if on else "")
            self._net_view_invalidate()
            if problems:
                return ActionResult(False, "preference saved but NM profiles only partly "
                                           "updated — the watchdog will reconcile: "
                                           + "; ".join(problems))
            verb = "preferred" if on else "no longer preferred"
            return ActionResult(True, f"'{target['name']}' is {verb}. "
                                + ("The box will return to it whenever it is reachable "
                                   f"({'the AP stays on' if net_devices.other_card(self, uuid) else 'AP only while it is not'})." if on else
                                   "The AP stays up after reboots and link loss."))

    def _net_apply_preference(self, conns: list, preferred_uuid: str) -> list:
        """Drive NM to the one-preferred invariant; returns human-readable problems. A home rule: without the `lhpc-ap`
        profile no network of the box is changed."""
        problems = []
        for c in conns if any(c["name"] == self.AP_PROFILE for c in conns) else ():
            if not c["type"].startswith("802-11-wireless") or c["name"] == self.AP_PROFILE:
                continue
            want_on = bool(preferred_uuid) and c["uuid"] == preferred_uuid
            in_shape = (c["autoconnect"] and c.get("priority") == "10") if want_on \
                else not c["autoconnect"]
            if in_shape:
                continue
            rc, _out, err = self._nmcli(
                ["connection", "modify", c["uuid"],
                 "connection.autoconnect", "yes" if want_on else "no",
                 "connection.autoconnect-priority", "10" if want_on else "0"])
            if rc != 0:
                problems.append(f"{c['name']}: {err.strip()[:120]}")
        return problems

    @invalidates_snapshot
    def network_forget(self, uuid: str, ask: bool = False) -> ActionResult:
        """Delete a stored network. `ask`: for the one in use return the question instead (`data["ask"]`)."""
        if not ("forget" in ap_switch.actions(self) and self._network_authorized()):
            return ActionResult(False, "network controls are not available on this box")
        conns = self._nm_connections()
        target = next((c for c in conns if c["uuid"] == uuid), None)
        if target is None or target["name"] in (self.AP_PROFILE, self.HOTSPOT_PROFILE) \
                or not target["type"].startswith("802-11-wireless"):
            return ActionResult(False, "no forgettable Wi-Fi network with that id "
                                       "(the AP profile is never removable)")
        if ask and (act := self._nm_active(only=uuid)):
            then = ("the box is back as its own AP then" if self.network_supported()
                    and act["device"] == net_devices.wifi_card(self) else "it is the box's only connection"
                    if net_devices.only_connection(self.network_view()["devices"], act["device"], set()) else "")
            return ActionResult(True, f"Forget '{target['name']}'?", data={"ask": True}, details=[
                "  [warn] the box uses this network now: the connection ends, and its password is deleted",
                *([f"  [warn] {then}"] if then else [])])
        stack, err = self._net_op_lock("network-forget", target["name"])
        if err:
            return ActionResult(False, f"Cannot forget: {err}")
        with stack:
            rc, _out, cerr = self._nmcli(["connection", "delete", uuid])
            if rc != 0:
                return ActionResult(False, f"forget failed: {cerr.strip()[:200]}")
            if self._net_preferred().get("uuid") == uuid:
                self._safe_unlink(self._net_preferred_path())
            self._net_view_invalidate()
            return ActionResult(True, f"forgot '{target['name']}'")

    @invalidates_snapshot
    def network_autojoin(self, uuid: str, on: bool, ask: bool = False) -> ActionResult:
        return wifi_profiles.set_autojoin(self, uuid, on, ask)

    @invalidates_snapshot
    def network_password(self, uuid: str, psk: str) -> ActionResult:
        return wifi_profiles.set_password(self, uuid, psk)

    def _ap_idle(self, device: str) -> bool:
        """True ONLY when the AP provably has no associated station: `iw dev <dev> station
        dump` succeeded and printed nothing. Any station, a missing `iw`, or any failure is
        False — the automatic retry then stays deferred rather than tearing the AP down under
        a connected client (fail-safe by design)."""
        import shutil
        # PATH first, then the sbin locations: a shell-started `lhpc web` can have a PATH
        # without /usr/sbin (the ssh user's PATH lacks it, the user unit's has it).
        exe = shutil.which("iw") or "/usr/sbin/iw"
        try:
            r = self._system.runner.run([exe, "dev", device, "station", "dump"], 10.0)
        except Exception:
            return False
        return (getattr(r, "returncode", 1) == 0
                and not (getattr(r, "stdout", "") or "").strip())

    def _net_grace_remaining(self, rec: dict, cur_boot: str, now_up: float):
        """Seconds of AP_CLIENT_GRACE_S still to run since the AP was last NOT provably idle, or
        None when the grace does not apply.

        Bound to boot_id ONLY, deliberately NOT to the preferred network's uuid. The attempt stamp
        beside it IS uuid-bound, because an attempt belongs to the network it targeted; a station
        does not — a client is associated to the AP whatever the console currently prefers. Binding
        this to the uuid would silently drop the grace the moment the operator changed preference.

        Same two guards the attempt stamp uses: an empty boot id never matches (not even another
        empty one), and a stamp in the future is stale or corrupt — honouring it would defer the
        automatic retry for far longer than the window."""
        if not cur_boot or rec.get("boot_id") != cur_boot:
            return None
        try:
            seen = float(rec["last_nonidle_uptime"])
        except (KeyError, TypeError, ValueError):
            return None
        if seen > now_up:
            return None                      # future stamp: stale/corrupt, do not honour it
        left = self.AP_CLIENT_GRACE_S - (now_up - seen)
        return left if left > 0 else None

    def _net_stamp_nonidle(self, rec: dict, cur_boot: str, now_up: float) -> None:
        """Record that the AP was not provably idle just now, in the EXISTING retry record.

        A record from a previous boot is normalized first: its attempt_uptime is meaningless under
        this boot, and carrying it across while stamping the current boot_id would make a stale
        attempt look current and defer a needed retry for up to the previous boot's uptime. On the
        same boot the attempt's own fields are preserved untouched — in particular its uuid is NOT
        rewritten just because the preferred network has since changed."""
        out: dict = {"boot_id": cur_boot, "last_nonidle_uptime": now_up}
        if rec.get("boot_id") == cur_boot and cur_boot:
            if "attempt_uptime" in rec:
                out["attempt_uptime"] = rec["attempt_uptime"]
            if "uuid" in rec:
                out["uuid"] = rec["uuid"]
        try:
            runtime_fs.atomic_write(self._paths, self._net_retry_path(),
                                    json.dumps(out), 0o600)
        except (OSError, PathContainmentError):
            pass

    @invalidates_snapshot
    def network_retry_now(self) -> ActionResult:
        ok, msg = self._network_watch_tick(force=True)
        return ActionResult(ok, msg or "nothing to retry")

    # ---- watchdog tick (ONE worker thread calls this; started from run_server) -------

    def _network_watch_tick(self, force: bool = False) -> tuple[bool, str]:
        """One pass: prime caches, reconcile the one-preferred invariant, complete a
        pending console apply once the firewall is ok, and re-attempt the preferred
        network while the box sits on the AP. Every mutation under the network-op lock;
        a busy lock or fresh pending record just skips the tick (never an error)."""
        try:
            if not self._net_watched():
                return (False, "no access point on this box")
            view = None
            try:
                self._net_view_invalidate()
                view = self.network_view()          # primes capability + state caches
            except Exception:
                pass
            # Clock-jump heal: NTP arriving with a joined WLAN can expire the CRL and lock
            # every client cert out — rebuild it the moment that is observed (unprivileged).
            try:
                self.crl_refresh_if_expired()
            except Exception:
                pass
            if not self._network_authorized():
                return (False, "operator not authorized for NetworkManager")
            pref = self._net_preferred()
            # complete a console apply that waited for the operator's firewall step
            try:
                outcome = (view or {}).get("outcome") or {}
                if outcome.get("console") == "pending" and not self._fw_nginx_decision():
                    # "Retry now" is a web request: it waits for no restart, and the console stays "pending" for the
                    # watchdog's own pass.
                    res = self.webserver_apply(automatic=True, wait=not force)
                    waits = res.data.get("reason") == "waits"       # stays "pending": the pass after that Apply ends it
                    if res.ok or (waits and "firewall_cmd" in outcome):
                        outcome["console"] = "applied" if res.ok else "pending"
                        outcome["console_detail"] = "completed by the watchdog" if res.ok else res.summary
                        outcome.pop("firewall_cmd", None)
                        runtime_fs.atomic_write(self._paths,
                                                self._net_outcome_path(),
                                                json.dumps(outcome), 0o600)
                        self._net_view_invalidate()
            except Exception:
                pass
            stack, err = self._net_op_lock("network-watchdog", pref.get("ssid", ""))
            if err:
                return (False, f"skipped: {err}")
            with stack:
                if (conns := net_devices.connections(self)) is None:     # not known, so no profile counts as gone
                    return (not force, "NetworkManager does not list the stored networks; try again")
                if pref.get("uuid") and not any(c["uuid"] == pref["uuid"] for c in conns):
                    self._safe_unlink(self._net_preferred_path())   # profile vanished
                    pref = {}
                problems = self._net_apply_preference(conns, pref.get("uuid", ""))
                problems += filter(None, [ap_fallback.follow(self, self._nm_connections())])
                if not force and problems:
                    # An unarmed AP must never be torn down by a retry: without the way home
                    # a failed attempt strands the box.
                    return (True, "network profile reconciliation failed — retry deferred")
                if not pref.get("uuid"):
                    return (True, "no preferred network")
                act = self._nm_active()
                if act.get("name") != self.AP_PROFILE:
                    return (True, "not on the AP — nothing to retry")
                other = net_devices.other_card(self, pref["uuid"])
                if not (card := net_devices.wifi_card(self) if other == "" else other):
                    return (not force, f"cannot join '{pref.get('ssid', '')}': {net_devices.NOT_TOLD}")
                if other and not force:
                    return (True, f"NetworkManager joins '{pref.get('ssid', '')}' by itself on {other} — the AP stays up")
                try:
                    now_up = float((self._system.fs.read_text("/proc/uptime", 128)
                                    or "0 0").split()[0])
                except (OSError, ValueError, IndexError):
                    now_up = 0.0
                # No recorded attempt (fresh boot / first preference) means ATTEMPT NOW —
                # comparing against 0.0 would silently defer the first retry by up to the
                # whole interval. The stamp is uptime-based, so it is
                # bound to boot_id AND the preferred uuid — a stale stamp from a previous
                # boot (or another network), or a NEGATIVE delta, would otherwise postpone
                # reconnection for up to the previous boot's whole uptime.
                from .lifecycle import current_boot_id
                cur_boot = current_boot_id()
                last = None
                rec: dict = {}          # always bound: the grace code below reads it
                try:
                    rec = json.loads(runtime_fs.read_text_regular(
                        self._paths, self._net_retry_path(), max_bytes=512) or "")
                    if (isinstance(rec, dict) and "attempt_uptime" in rec
                            and rec.get("boot_id") == cur_boot and cur_boot
                            and rec.get("uuid") == pref.get("uuid")):
                        last = float(rec["attempt_uptime"])
                        if last > now_up:
                            last = None      # negative delta: stale, attempt now
                except Exception:
                    last = None
                    rec = {}
                if not isinstance(rec, dict):
                    rec = {}
                # Sample before the interval check so a client observed during the
                # interval gets the full departure grace.
                # ONE sample per automatic pass, reused by the decision below: `iw` must not run
                # twice on an interval-due pass.
                #
                # `_ap_idle` is two-valued on purpose: False means a station is associated OR the
                # probe failed (no `iw`, bad rc, an exception). It cannot tell those apart, and no
                # tri-state probe is wanted just for this, so the stamp records "not provably
                # idle" and is named for that. Both branches want the same fail-safe outcome.
                ap_idle = None
                if not force:
                    ap_idle = self._ap_idle(act.get("device") or card)
                    if not ap_idle:
                        self._net_stamp_nonidle(rec, cur_boot, now_up)
                    else:
                        grace = self._net_grace_remaining(rec, cur_boot, now_up)
                        if grace is not None:
                            # NOT "a client was connected": the stamp is written for a failed probe
                            # too, and this cannot tell the two apart. Say what is actually known.
                            return (True, f"the AP was not provably idle within the last "
                                          f"{int(self.AP_CLIENT_GRACE_S)}s — retry deferred")
                if not force and last is not None \
                        and now_up - last < self.NET_RETRY_INTERVAL_S:
                    return (True, "retry interval not elapsed")
                # Single radio: the attempt takes the AP down. Never do that under a connected
                # client, and never on a guess — the stamp stays untouched, so the next minute
                # re-checks and the retry runs as soon as the AP is provably idle.
                if not force and not ap_idle:
                    return (True, "a client is connected to the AP (or its station table "
                                  "is unreadable) — retry deferred")
                try:
                    runtime_fs.atomic_write(self._paths, self._net_retry_path(),
                                            json.dumps({"attempt_uptime": now_up,
                                                        "boot_id": cur_boot,
                                                        "uuid": pref.get("uuid", "")}),
                                            0o600)
                except (OSError, PathContainmentError):
                    pass
                rc, _out, err2 = self._nmcli(["connection", "up", pref["uuid"], "ifname", card], timeout=45.0)
                self._net_view_invalidate()
                if rc == 0:
                    return (True, f"reconnected to '{pref.get('ssid', '')}'")
                return (True, f"'{pref.get('ssid', '')}' still unreachable — AP stays up "
                              f"({err2.strip()[:120]})")
        except Exception as exc:
            return (False, f"watchdog tick failed: {exc}")
