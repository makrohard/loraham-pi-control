# Wi-Fi: access point and client

With one Wi-Fi card the box is either its **own access point** (the box is `10.42.0.1`) or a **client** of your WLAN;
with [two](#two-wi-fi-cards) it can be both. The console's **Network** panel switches between them, with the access point
as the automatic way home. The AP's subnet is a setting (default `10.42.0.0/24`, the box on its first host): the Network
panel or [`lhpc network`](cli.md#network), which also shows the network devices and switches the access point on and off
in a terminal.

## Contents

- [The managed AP](#the-managed-ap)
- [The Network panel](#the-network-panel)
- [An access point on a PC or a Desktop box](#an-access-point-on-a-pc-or-a-desktop-box)
- [Two Wi-Fi cards](#two-wi-fi-cards)
- [Creating `lhpc-ap` by hand](#creating-lhpc-ap-by-hand)
- [Reaching the console over the AP](#reaching-the-console-over-the-ap)
- [Troubleshooting](#troubleshooting)

## The managed AP

On the Lite image, first boot creates `lhpc-ap`: `802-11-wireless.mode ap`, band `bg`,
`ipv4.method shared` (the box is `10.42.0.1/24` and runs DHCP + DNS for its clients), WPA2-PSK,
`autoconnect yes`. Its SSID defaults to the hostname's `lhpc-<suffix>`; the passphrase comes with
the image's first steps. It is the **recovery** network (*AP fallback* [below](#the-network-panel)), and never
deletable from the panel. Its rank in NetworkManager (`connection.autoconnect-priority`, kept by LHPC) is -999 while a
network that joins by itself needs its card, so the network wins, and 999 while none does.

By hand: `lhpc network --ap start` / `--ap off`. After a plain `nmcli connection down lhpc-ap` LHPC starts it again
within a few minutes, as its switch is still on, but at most once in ten minutes, and not when the box joins a network
with **Auto-join** first. Set the Wi-Fi country first (`sudo raspi-config` → *Localisation Options* → *WLAN Country*): an
AP does not start without one.

## The Network panel

The panel (Apps page, **Network**) shows the box's cable, Wi-Fi cards, modem, USB network and VPN with state and
address, on every box. The list below describes a box with a Wi-Fi profile `lhpc-ap`
([creating the profile](#creating-lhpc-ap-by-hand)); without one,
[a PC or a Desktop box](#an-access-point-on-a-pc-or-a-desktop-box) has the same actions with its own access point. The
actions need `nmcli` and the polkit rule `bootstrap-deps.sh` installs (opt-out
`--no-network-controls`); the panel shows the install command when it is missing. When **Scan for networks** says that
its list can be an old one, the box has an earlier rule: the command under *How to fix* in the
[CHANGELOG](../CHANGELOG.md) brings the current one.

- **Access point: On / Off.** **On** ends no connection: the AP starts by itself when no network with **Auto-join** can be
  joined. **Start it now** starts it at once and asks first. **Off** asks first while the AP runs.
- **Join** (SSID + password). With one Wi-Fi card, **Scan for networks** shows only while the box is not hosting its AP (the
  card cannot survey other channels then). A confirm page comes first, because a join on the access point's card
  ends your AP session; a detached helper then activates the profile, waits for the lease and records the outcome the
  panel shows. The password reaches NetworkManager through a 0600 file
  (never argv, logs or state); NM stores it root-owned. Profiles are identified by NM UUID.
- **This network hides its name** (a tick beside the typed name, off at first). A hidden network can be joined without it,
  and **Auto-join** finds it again at the same router. At a new router or a second access point **Auto-join** needs the
  tick (`802-11-wireless.hidden yes` in the new profile). The price: the box sends out the network's name when it looks
  for networks. For a stored network, press **Forget** and join it again with the tick; do that over a cable or the
  access point, as **Forget** ends the connection.
- **Also open LHPC and my opened stacks to this network** (a tick on the confirm page of each **Join**, off at first). It
  opens what was opened to a network before, not only to single devices, and the page names it. Ticked, the helper adds
  the joined subnet to those Allowed CIDRs, and the joined address and names to the server certificate (re-issued;
  [clock gate](webserver.md#the-clock-gate)), then applies. With the managed firewall's AP rules **off**, the new CIDR
  changes the ruleset: LHPC applies it itself, or the panel shows the sudo command that it needs; with the AP rules on no
  command is needed. With them off, the firewall does not count `0.0.0.0/0` beside another network in the Allowed CIDRs:
  put the joined network in its place. A ticked join is refused *before* the box leaves its network when an unverified
  firewall would block the console there, or while an install runs. When LHPC does not count as open there after the
  join, because the Apply fails, that command is still needed or LHPC cannot confirm that the firewall lets it in, the
  join ends like any failed one: LHPC tries to take the box back to what it was on, the Wi-Fi or its AP, and the panel
  says why and what came of it. When it cannot go back, or was on nothing, LHPC frees the card for its AP when that is
  switched on, else it leaves the box in the new network, or tries to join that once more. A box that was in that
  network before is left there or joined again in the same way, also with its AP switched on. **Start it now** with
  its tick goes back to the Wi-Fi like this, too; when that Wi-Fi is gone, LHPC leaves the AP on, or tries to start it
  once more. When another stored network has taken the box meanwhile, by its **Auto-join**, and gives it an IPv4
  address, it stays there. Do not pull out the Wi-Fi card while LHPC changes the network: the box can end on none.
- Without the tick LHPC does not open itself to that network. SSH and the other switched-on
  [open ports](firewall.md#open-ports) stay reachable as far as their From allows. The tick is greyed out while nothing was
  opened to a network yet, or while other webserver settings are saved and not applied.
- **Same addresses, same network.** LHPC tells networks apart by their addresses only. What you opened at home to
  192.168.1.0/24 is open in every other network with that range, also without the tick; the panel then says
  "Already open", or why the firewall can still keep that network out. Your client certificate stays the gate; what
  has access `no-auth` is open there too. While the box is in a network where everybody can open LHPC or a stack page
  without a login, Home names both in a red box, and also when only a range of that network's addresses can.
- **A new network.** When the box is in a network with private addresses that nothing opened lets in, by cable or
  Wi-Fi and also after a **Join** without the tick, Home asks whether to open to it, once for each such network; not
  before something was opened to a network, nor while other webserver settings wait for an Apply.
  **Open** does what the tick does, at once; **Not now** opens nothing. [`lhpc network --open`](cli.md#network)
  does it in a terminal, also in a network with public addresses. Home never asks about a network with public
  addresses, a VPN or a modem. Of a card with two addresses LHPC sees the first.
- **To close a network again**, take it out of the Allowed CIDRs on the Webserver page and on each stack page. Home
  asks about it at most once more.
- **Something open without a login.** When the console or a stack page has access `no-auth` (`http` always has), the
  tick stands in a red box that names what everybody in that Wi-Fi could open; Home names it in red above **Open**.
  Ticked or answered with **Open**, that network is added to all of it and applied as above, without the Webserver
  page's confirm phrase; an allow-list that would become public is refused. Else nothing is added, and what already lets
  that network in stays open. When something more would open now than the question named, or something more has lost its
  login since, nothing is changed: LHPC says so, and you answer again. A stack page that loses it while the box joins stays closed there, and the panel names it.
  Graywolf and openHop's dashboard still ask for their own password.
- **AP fallback.** After a restart the box is its AP again when no network with **Auto-join** is in range. While its
  switch is on, the box is back within about a minute after a lost WLAN, on such a network or as its AP. After a failed
  join (wrong password, network gone, no IPv4 address) LHPC first takes it back to what it was on, also to a WLAN without
  **Auto-join**. After **Off** the AP stays away until the next restart, or
  until **On**: with nothing to join, it is then back within a few minutes. When the box joins a WLAN by itself, for
  example after a restart, and gets no IPv4 address there, its AP is back within a few minutes too, if the box has no
  other connection. On a joined network, the console uses the configured scheme and port (default
  `https://<hostname>.local:8443`); on the AP, the same (default `https://10.42.0.1:8443`).
- **Auto-join** (per stored network): the box joins it by itself when it is in range, also after a restart
  (`connection.autoconnect yes`). A join that worked switches it on. Switching it off asks first when the box would have no
  way into a network then. A network of one desktop user, or with its password in that user's keyring, joins only while
  that user is logged in at the box; the warnings say so. With several in range, NetworkManager takes the highest `connection.autoconnect-priority`, then
  the one used last.
- **Look now.** While the AP runs on the Wi-Fi card that a network with **Auto-join** needs (the only card, or the one
  that network is bound to), the box cannot see that network. So every 10
  minutes, and the first time right after a restart, it switches the AP off, tries to join, and is the AP again after about
  half a minute when there is nothing to join; a network that gives no address costs a good minute. It does not look while
  the box is also on a cable, a modem, a USB network or another Wi-Fi card, while a device is on the AP, or in the 10
  minutes after that or after **Start it now**. Without the package `iw` (`sudo apt install -y iw`) it cannot tell
  whether a device is on the AP, and does not look by itself. The button asks, then looks at once, also while a device
  is on the AP or without `iw`.
- **Join**, **Change password** and **Forget** for stored networks; **Forget** asks first for the network in use, and
  for another one with **Auto-join** when the box would have no way into a network then. It says when the console lets none of the box's other
  networks in, and leaves its addresses in the Allowed CIDRs. A new password is stored for the whole box, also when the old
  one was in a desktop user's keyring; the box uses it at the next join. The stored password is never shown.
- **Change address range** stores the new AP subnet. If the console lets the old subnet in but not the new one, nothing
  is changed: first add the new one to its Allowed CIDRs, keep the old one and press **Apply**. The AP takes the new
  subnet at its next start once the firewall's rules for it are live. While the AP is on, **Restart the AP** moves the
  box's Wi-Fi to it at once. If that start fails, LHPC tries to go back to the old subnet. A red warning
  names another network of the box with addresses of that range, for example a second LHPC box's access point: while both
  run, the box may not be reachable from either.

## An access point on a PC or a Desktop box

On a box without `lhpc-ap`, the first **On** in the panel makes one (profile `lhpc-hotspot`). It asks for a name (up to
32 bytes; a letter with an accent takes two) and a password of 8 to 63 printable ASCII characters. From then on it starts
by itself, also after a restart, when no network with **Auto-join** can be joined. The box's own networks keep their
settings, and what is connected stays connected.

- It needs a Wi-Fi card that NetworkManager manages and that can be an access point, the package `dnsmasq-base` and the
  polkit rule. The panel says what is missing.
- When the card carries the box's only connection, **Start it now** cuts it; a red warning says so first. The box goes back
  to that network only if it has **Auto-join** on: at a [look](#the-network-panel) or after a restart. With a cable or
  another connection the box still leaves the Wi-Fi of that card: a red warning says so, and also when the console lets no
  other network in.
- **allow console from the access point** adds its network to the Allowed CIDRs of the console and of the stack pages that
  you opened to a network before, as after a **Join**. A console that you had set back to this box only opens to the
  access point alone: its older Allowed CIDRs go. Without the tick, the console may be reachable only at the box itself.
  When something has no login, a red box around the tick names it, as for a **Join**; here the tick is on at first. It is
  greyed out while other webserver settings are saved and not applied; while an install runs, **On** and **Start it now**
  with the tick are refused. On a box without a record of an Apply, the tick also opens what is only saved, to the
  networks saved for it; the question names both.
- Devices on the access point also reach the networks the box is in, for example over its cable: NetworkManager shares them
  (`ipv4.method shared`). The question before the first **On** and before **Start it now** says so.
- **Off** ends it, and the box joins its usual Wi-Fi if that connects automatically and is in range. It
  stays off until you switch it on again, and the firewall's AP rules for it go off too. While the AP waits, **Off** asks
  first when the box is only on a Wi-Fi without **Auto-join**.
  **Remove access point** also deletes its name and password, takes its network out of the Allowed CIDRs of the console
  and of the stack pages (a wider entry stays, and so does its own while another connection of the box is in that
  network), and switches the firewall's AP rules for it off. A page that let only this network in goes back to the box
  itself. An address range that the access point had before a change stays in the lists: take it out by hand.
- **Join** keeps a new network only when the join worked, and switches its **Auto-join** on. When it fails and the access
  point does not take over, LHPC tries to join the Wi-Fi again that the box was on, also one without **Auto-join**, and says
  when that failed, too.

**Off** is on a box with `lhpc-ap` too; there the access point comes back after a restart, unless
a network with **Auto-join** takes its Wi-Fi card, or that card is gone or cannot be an access point.

You can always switch the running AP off, or remove one that the panel made. A red warning comes first when you could lose
the box: without the AP, it has no cable, modem, USB network or second Wi-Fi card connected to a network the console lets
in. A VPN does not count. To get back in, use the box itself: over SSH on a network cable, or with a screen and keyboard.
After **Off**, `lhpc network --ap start` there starts the AP again. `lhpc network --ap off` and `--ap remove` show the same
warning and ask. When a cable is pulled while the question stands, it comes again with its new warning.

While NetworkManager does not say which Wi-Fi is on, **Start it now**, **Look now**, **Off**, **Remove access point**,
**Forget**, **Join**, **Change password** and switching **Auto-join** off do nothing and say so, instead of asking without
the warning: try again in a minute.

## Two Wi-Fi cards

With a second Wi-Fi card, for example a USB stick, the access point can run on one card and a joined network on the other.
Devices on the access point then use the internet of that network, if it has any. If they reach the box but not the
internet, switch the access point off and on again: NetworkManager can miss its forwarding rules at the first start after
a restart.

- The questions of the first **On**, of **Start it now** and of **Join** ask for the **Wi-Fi card** when more than one can be used.
  For the access point a free card stands first, for a join one without the access point. `lhpc-ap` runs on the card its
  profile names.
- A network joined in the panel stays on its card. To move it, **Forget** it and join it again on the other one.
- A network on the other card and the access point run at the same time, also after a restart. One that is bound to the
  access point's card waits for a [look](#the-network-panel).

## Creating `lhpc-ap` by hand

For a manual install or a Desktop box, create the compatible profile (choose your own SSID and
a passphrase of at least 8 characters):

```bash
sudo nmcli connection add type wifi ifname wlan0 con-name lhpc-ap autoconnect no ssid "<ssid>" \
     802-11-wireless.mode ap 802-11-wireless.band bg \
     ipv4.method shared ipv4.addresses 10.42.0.1/24 \
     wifi-sec.key-mgmt wpa-psk wifi-sec.proto rsn wifi-sec.pairwise ccmp wifi-sec.group ccmp \
     wifi-sec.pmf disable wifi-sec.psk "<passphrase>"
```

While the managed firewall is on, AP clients need its DHCP and DNS rules on that interface (the Lite image sets them
at first boot):

```bash
lhpc firewall --ap on --ap-interface wlan0 --ap-cidr 10.42.0.0/24
```

Then run the [managed firewall](firewall.md#the-managed-firewall-one-command)'s command, only if `lhpc firewall`
asks for it.

Start the AP last. That ends the card's Wi-Fi connection: do it at the box itself or over a cable, not in an SSH session
over that Wi-Fi. The second command lets it start by itself after a restart, as [the managed AP](#the-managed-ap) does:

```bash
sudo nmcli connection up lhpc-ap && sudo nmcli connection modify lhpc-ap connection.autoconnect yes
```

Keep it WPA2 only: with WPA1 or WPA3 offered too, a Pi Zero 2 W refuses every device.

`band bg` is 2.4 GHz, the only band of a Pi Zero 2 W. An AP on 5 GHz needs a Wi-Fi adapter and a
[Wi-Fi country](#the-managed-ap) that allow one on the chosen channel; this guide has no tested commands for it.

Remove the AP with `sudo nmcli connection delete lhpc-ap`; the panel then treats the box like
[a PC](#an-access-point-on-a-pc-or-a-desktop-box).

While the firewall is on, `lhpc doctor`, `lhpc firewall` and the Network panel say when the AP rules are not live. They
also name AP rules that are live but not saved (the next firewall apply would drop them), with the `lhpc firewall --ap
on …` that keeps them. When an unfinished firewall change or a partly installed firewall leaves open whether the rules
are live, they say so, even if the firewall was off before. Before the firewall is installed, and after a save that leaves
the rules off, or on for a Wi-Fi card that the box does not have or for another subnet, while the access point is on, the
Firewall page and `lhpc firewall` name that command too.

With the managed firewall installed, **On** and **Start it now** go on only with the AP rules live, also while
the firewall is off. If the matching rules are live but not saved, LHPC saves them before it changes the AP profile. While the
firewall is off, it also switches the AP rules for its subnet on and saves them, so that the AP's clients still get an
address and DNS when you switch the firewall on again. If a necessary save fails, the switch stops. It also stops while a
firewall change is unfinished or the firewall is only partly installed: try again in a minute, then run the commands
it names.
What the AP rules open: [firewall scenarios](firewall.md#scenarios).

## Reaching the console over the AP

The AP only puts the phone on the box's network. Certificate, SANs, allow-list and the
firewall's AP rules: the [remote exposure runbook](webserver.md#remote-exposure-runbook); then
browse to `https://10.42.0.1:8443` and present the certificate.

## Troubleshooting

- **AP does not start / no network appears**: the Wi-Fi country is unset (see above).
- **Passphrase rejected**: WPA2 needs 8 or more characters.
- **Phone joins but the page does not load**: the console is not exposed to the AP subnet, or
  the managed firewall lacks the AP rules.
- **Phone joins, but neither the page nor SSH answers**: without a cable the box may have no internet, and the phone may
  then use its mobile data instead of the Wi-Fi. Switch on flight mode, then only Wi-Fi, and stay connected when the phone
  says that there is no internet.
- **Lost the SSH session while joining or switching**: expected; reconnect on the new network,
  or use Ethernet.
