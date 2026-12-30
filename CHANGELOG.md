# Changelog

## Unreleased

Breaking release!

- Reticulum's `PREAMBLE` follows SF and BW, also when you set them live, so it hears RNodes again after a change of them;
  before, *Save Reticulum* kept the old one
- MeshChat works out stamps much faster, now that it has LXMF 1.3.2; a message that needs a stamp with a cost above 26,
  or 20 with an older LXMF, fails
- Reticulum: `internet_announces = contacted` holds back announces of unknown internet stations nobody here asked for,
  so MeshChat no longer writes them to the SD card; the default, `all`, changes nothing
- Every box has the **Network** panel (Apps) and `lhpc network`: its network devices, known Wi-Fi networks and an access
  point, off on a PC or a Desktop box until you switch it on (`--ap on`); while it runs, `--look` looks for known networks
- The access point is the fallback: it starts when no network with **Auto-join** can be joined. A network you join gets
  **Auto-join**, so a headless Pi joins it again after a restart; before, it started its access point
- While its access point runs, a box looks for its networks right after a restart, then every 10 minutes, but not while a
  cable is in; before, it went back to the one set to **Prefer** also then. **Look now** looks at once, cable or not
- **Scan for networks** really looks for networks; before, it showed an old list, after some minutes on a Wi-Fi only that
  one. A box from before this release needs the command under *How to fix* for it, and Scan says so
- A Wi-Fi that hides its name: a tick beside the typed name lets **Auto-join** find it at a new router or a second access
  point too
- **Join** takes a Wi-Fi password with a backslash, or with a space at an end, as you typed it; before, the box tried
  another one, and the join failed
- A join with a wrong Wi-Fi password says in most cases that the network did not let the box in, and what the reason can
  be; before, the message named none, or had only the words of `nmcli`
- **Join** now gives a Wi-Fi that has let the box in, but is still getting its address, about 30 more seconds to finish
  connecting; before, LHPC called that join failed
- A known Wi-Fi that gives the box no IPv4 address no longer keeps it there, out of reach, while its access point is
  switched on: the box is back as after any failed join, and within a few minutes also after a restart
- After a failed join LHPC tries to take the box back to what it was on: its access point, or the Wi-Fi, also one without
  **Auto-join** and while an access point waits; before, that box ended on its access point. When that fails, the message says so
- A quick join from the box's running access point no longer takes the access point's address (10.42.0.1) for the one in
  the new network; before, the panel then showed that one, and LHPC was not opened to the new network
- A Wi-Fi called `lhpc-ap` or `lhpc-hotspot` can be joined; before, the box took it for its own access point
- Several Applies within a minute: a page that was set to local no longer stays open to the network, and the console
  shows the settings that nginx really runs
- Two Applies at the same moment: each has its own settings checked and puts them in place, no longer those that the
  other one wrote meanwhile
- Joining a Wi-Fi no longer opens LHPC to it by itself: tick it, answer Home, which asks once, or `lhpc network --open`.
  Only what you had opened before opens; what has no certificate login (`no-auth`) is named first
- When LHPC cannot be opened to a network you join with that tick, or to the access point you start with it, that fails, and
  LHPC tries to take the box back in the same way, if it was on a network; before, it stayed where nobody can open LHPC
- Home says in red when others in a network the box is in can open LHPC or a stack page without a login, also in a
  foreign network with the same addresses as yours
- LHPC names what stays open or opens again: after **Forget**, **Remove access point** and `lhpc webserver
  disable-remote`, at Enable of a radio whose page has no login, and when you save a stack page
- **Start it now**, **Off**, **Remove access point**, **Forget**, **Join**, **Change password** and Reboot warn when the
  box could lose its connection, now or after a restart; the first four and Reboot also when you could lose the console
- An old Webserver, stack or Firewall page saves nothing, and says so, when its settings changed meanwhile, in another
  window, in the terminal or by a join; before, it put the old ones back, and could close LHPC to the network just joined
- An address typed with `http://` leads to `https://` instead of an nginx error page
- Meshtastic's web page behind LHPC's web server opens again after a reload and, on https and in a browser that can store
  them, keeps your messages and drafts; before, a reload ended on an error page, and both were gone
- Graywolf's **Terminal** connects behind LHPC's web server; before, its connection was refused there
- A stack's web page behind LHPC's web server takes uploads of more than 1 MB: a MeshChat message with a photo or a file
  is sent instead of refused
- A browser that opened the console by the box's name no longer refuses plain-http pages of other programs on the box:
  LHPC stops sending the HSTS rule and clears a kept one on the next `https://` visit; `http://` still leads there
- Apply refuses a web port that another program on the box uses and offers the next free one with a button, instead of
  saying "applied" while nginx kept its old settings, or taking nginx and the console down
- Webserver, **Apply**: when the certificate for a new address of the box cannot be made, nothing is applied and the
  message says so; before, the console opened to the network with the old certificate
- Webserver, *Reset to defaults*, changes nothing when nginx is installed and has no certificate, or when the defaults cannot
  be saved (a full disk), and says why; it no longer says that remote access ended while nginx still has an old port open
- New certificate authorities made in the console (*recreate*): it says that the old certificates open LHPC until nginx
  loads the new authorities (with an **Apply**, for example), and that you save your new one before that
- The console's port: one that needs root rights, such as 443, is refused with the reason; before, it was saved, nginx
  could not open it, and with LHPC's firewall installed the console could be gone after a restart of the box
- Login tokens in web addresses (openHop's dashboard) are cut from the web server's access log, and its `[error]` lines
  that quoted them are left out
- A new Wi-Fi whose join fails, for example with a wrong password, leaves no entry behind on a headless Pi either;
  before, each try added one to its list of known networks
- Home's network row shows the Wi-Fi in use beside a cable without an address or a phone on USB, instead of
  "Wired connection 1 ()"; a phone alone shows as USB, not Eth
- A PC whose hardware clock keeps local time can issue certificates again once its time is synchronised
- Changing the AP subnet is refused while the console would not answer on the new one. While the box's own Wi-Fi is on,
  the Network panel restarts it there, and tries to go back to the old one if that fails
- Meshtastic on the daemon takes a `POWER` of 1 to 17 dBm; a start with another one, saved before or set on the radio,
  names it and the limit, instead of a bridge that ends at once
- Meshtastic on the daemon sends again once you take back a LoRa setting that its bridge refuses, such as another region;
  before, it sent nothing until its bridge was started again
- MeshCom's start sees a node with the firmware v4.41a.12.24 as booted too: it knows the new form of its console line
- MeshCom's page says under its lane lists that **Development** and **Latest stable** move the emulator and the bridge,
  while the firmware is built at LHPC's pin
- A radio daemon started again while a stack still runs on its radio gets the settings of that stack; before, it got its
  own, which could move the stack off its frequency
- With daemon 1.5.0 or later, a `MODE` set live leaves the radio on its `POWER` and `FREQ`, the same `MODE` again on all
  values it reports, or is not sent; before, it put the radio on the daemon's start values, `POWER` 10
- Daemon radio parameters: while MeshCom, Reticulum or Meshtastic runs, the page says that the stack puts its own `POWER`
  back when it connects to the radio again (the last two after a USB replug), and how to keep yours
- MeshCore no longer puts the radio values of its start back when it connects to the radio again: those set live, `POWER`
  too, stay. A daemon started anew gets the last ones it read while the radio was READY
- MeshCore can drive an SX1262 radio itself, a HAT or a USB stick, with its new backend `spi`; `daemon` stays the default.
  It sends with 22 dBm until you lower `spi_txpower`, and is not yet proven on hardware
- MeshCore apps show the radio's noise floor; before, they read 0
- MeshCore runs a newer openHop: a policy rule can hold a regular expression and be tried on stored packets, and an app
  waits for a message's receipt as long as the radio values need, no longer always 10 s
- openHop's adaptive advert limit now uses the thresholds saved on its page; with it and the advert rate limit on, both
  off by default, more adverts can be dropped
- openHop keeps its settings that are not LHPC's over a start (GPS precision, database retention, web server limits, a
  separate password file); a start in mode `repeater` drops the chat node's own
- "Open it logged in" on openHop's Web Proxies panel opens the dashboard without the password
- A MeshCore restart is refused, and the node keeps running, when a secret that the selected mode needs is unusable, for
  example readable by others: the chat node's key or the repeater's login-signing secret
- Starting a MeshCore repeater that already runs says so; before, it said ERR. Its first advert after a start waits for
  the link to the daemon, up to 5 s by default; before, it could be lost for its whole interval, 10 hours by default
- A Reticulum restart is refused, and the node keeps running, when LHPC cannot use `config/secrets.toml`
- With two radios on one band, a live value and a start, restart or stop of a stack on the same radio no longer run at
  once: the second waits or is refused as busy, as with one radio; before, the stack could end up with that value
- When the hardware list, edited by hand, no longer has a radio on the band, stopping its daemon or a stack on it ends
  the same as with the radio listed; a stop of Reticulum's node also ends a joined radio's daemon nothing else needs
- Reticulum's long-term airtime limit: its text gives the legal value (German and EU rules) by frequency; when a packet is
  dropped after 120 s, the node's log names the last airtime limit seen while it waited
- Daemon radio parameters, the hint that the installed program is older: it names `lhpc update <stack>` alone, no longer
  also a build, which LHPC refuses for a prebuilt stack
- A full or read-only disk: the forms of the web server, its certificates, the web proxies, the firewall, the hardware
  list and the daemon's values say so, and a backup's download too, instead of an internal error on the page
- A stack's opened row on Apps says when the radio daemon it needs is offline, as Home does
- Boot restore names each stack it skipped, with the reason, in its log and in `lhpc autostart`; before, only how many
- **Global RF Logging** saves faster: a save looks at the running programs only, no longer at the whole box
- On a Pi, a new prebuilt MeshCom or Meshtastic binary is offered only after the test lab passed it; before, as soon as
  it was built
- Web server switched from `https` to `http`: the console's buttons work without restarting the console, where every one
  answered "Bad Request" before
- The firewall command run from a shell with a strict umask (027, 077) no longer leaves LHPC unable to read what it
  installed ("partially installed"); on a box where that happened, run the command once more
- An allowed-networks list that names everyone (`0.0.0.0/0`) and one more network: the firewall no longer lets only
  that network in
- Firewall, an open port from `0.0.0.0/0`: it gets the same red **open to anywhere** warning as one from `anywhere`
- **Use recommended settings** (firewall) no longer cuts devices off from the box's own access point: its rules stay on
- Firewall: before its first install, and after a save of access point rules that are off or do not fit the access point,
  LHPC names the command for the right ones; before, a device that joined got no address, without a warning
- The warning buttons, such as those that reboot the box, restore a backup or join a Wi-Fi, are yellow on every page; on
  most they looked like any other button
- The Network panel's **This page** names the address that answers now, also while a new port waits for its Apply
- Every field for a password has an eye that shows what you typed; a new access point's password is hidden until then. The
  stored stack passwords have the same eye, and their copy button is always called "copy"
- The hint in the password field before joining a Wi-Fi is no longer cut off
- meshcore-cli 1.6.19, which ends with an exit code other than 0 when it reaches no node, and newer Python libraries for
  MeshCore's web page
- Sideband gets newer libraries, Pillow 13 and urllib3 2.8.1, and Reticulum's page says "Rebuild available" for it. A
  stack's page now says so also for parts built from source that do not start with the stack

What breaks

- Reticulum: a `PREAMBLE` saved by hand no longer counts, and none can be saved; Reticulum calculates it.
- MeshChat needs Reticulum 1.6.2 or newer; a contact with LXMF 1.3.0 and Reticulum 1.6.1 may drop its messages. Its own
  propagation node asks for 22.5, not 16
- MeshCore repeater: a policy rule of openHop with an empty `all` list, or with both `all` and `any`, matches no packet;
  before, the first matched every one, the second by its `all` list alone

How to fix

Upgrading from 0.17.6 or older:

From 0.17.4 or older: also do the steps under 0.17.5 below.

Meshtastic's web page: once LHPC itself is updated, run `lhpc update meshtastic-web --yes` once. It fetches the missing
files; until then messages are still lost at a reload.

If you use Meshtastic on the daemon: once LHPC itself is updated, stop Meshtastic, run this once, then start it:

```bash
lhpc update meshtastic --yes
```

If you use Reticulum: once LHPC itself is updated, run this once, with the radio you started it on. It builds MeshChat
and Sideband too; if you use MeshChat, do its step below first. Until then Reticulum keeps the old `PREAMBLE`, its log
names no airtime limit when it drops a packet, and Sideband keeps its older libraries:

```bash
lhpc stack stop reticulum@<radio> --yes
lhpc update reticulum --yes
lhpc build reticulum --yes
lhpc stack start reticulum@<radio> --yes
```

The stop also ends what you started by name, such as Sideband or `lxmd`: start that again. It takes joined radios off:
connect each again, and then restart MeshChat, if you use it; it lists them only after that
([Clients](docs/stacks/reticulum.md#clients)):

```bash
lhpc stack start reticulum@<joined radio> --join --yes
lhpc stack restart meshchat@<radio> --yes
```

If you use MeshChat: once LHPC itself is updated, stop MeshChat, run this once, then start it. It copies MeshChat's
data to `~/meshchat-before`, then builds MeshChat. If `~/meshchat-before` is there from an earlier upgrade, rename it
first. With LHPC in another folder than `~/loraham-pi-control`, change that path here and below. Until the build,
MeshChat keeps the LXMF it has, and a message that needs a stamp with a cost above 20 fails (a propagation node with
LXMF 1.3.2 asks for 22.5 by default):

```bash
mkdir -m 700 ~/meshchat-before &&
cp -a ~/loraham-pi-control/state/meshchat ~/meshchat-before/part && sync &&
mv -T ~/meshchat-before/part ~/meshchat-before/meshchat &&
lhpc build meshchat --yes
```

If it breaks off and there is no `~/meshchat-before/meshchat`, the copy is not complete: remove `~/meshchat-before` and
run all of it again (on a full disk, make room first). If it is there, the copy is good: run only the last line again.
After a power cut or restart of the box, stop MeshChat again first, here and below: the box can start it by itself.

Back on an older LHPC, stop MeshChat, run this there, then start it; without it, its settings do not load:

```bash
lhpc build meshchat --yes
```

The older LXMF does not see what the newer one stored: tickets, lists of received messages, most stamp costs, and most
messages that MeshChat's own propagation node took in. Until a contact announces again, a message to it can read
"delivered" though the contact dropped it.

The copy is for the case that MeshChat does not work with its data there. Then stop MeshChat, run this once, then start
it. Messages and contacts that came after the copy are not in it; what MeshChat had until then stays in
`~/meshchat-after`:

```bash
ls -d ~/meshchat-before/meshchat &&
mv -T ~/loraham-pi-control/state/meshchat ~/meshchat-after &&
mv -T ~/meshchat-before/meshchat ~/loraham-pi-control/state/meshchat
```

If `~/loraham-pi-control/state/meshchat` is not there, run only the last line. Else, if `~/meshchat-after` is there
already, rename it and run this again.

For radio values set live to stay with MeshCore, and for its newer parts, backend `spi`, noise floor, kept openHop
settings, login link and repaired first advert: once LHPC itself is updated, stop any running MeshCore, run this once,
then start those again:

```bash
lhpc update meshcore --yes &&
lhpc build meshcore --yes
```

So that **Scan for networks** finds networks that are new, and when the Network panel says "Not authorized" (a Desktop or
PC image made before this release): run this once, in a terminal on the box, as the user LHPC runs as (`$USER` puts its
name in):

```bash
sudo apt install -y polkitd
sudo install -D -m 0644 /dev/stdin /etc/polkit-1/rules.d/49-lhpc-network.rules <<NETWORKRULE
// Installed by LoRaHAM Pi Control — lets the operator user join Wi-Fi networks from the console and switch the box back to its own AP.
polkit.addRule(function(action, subject) {
    if (subject.user == "$USER" &&
        (action.id == "org.freedesktop.NetworkManager.network-control" ||
         action.id == "org.freedesktop.NetworkManager.settings.modify.system" ||
         action.id == "org.freedesktop.NetworkManager.wifi.share.protected" ||
         action.id == "org.freedesktop.NetworkManager.wifi.scan")) {
        return polkit.Result.YES;
    }
});
NETWORKRULE
```

Only if a headless Pi shall join a Wi-Fi after a restart that you joined before this release: Apps, **Network**, **Known
networks**, switch its **Auto-join** on. The one that was set to **Prefer** has it on already.

## 0.17.6

How to fix

Upgrading from 0.17.4 or older: do the steps under 0.17.5 below.

Main features

- While `config/local.toml` cannot be read, LHPC starts, saves and installs nothing and names the file; stop, backup,
  restore, Wi-Fi and its own update go on. Before, it took the defaults, which could open SSH to every address
- When LHPC finds nothing listening for a console or page for this box only, as with nginx stopped, `lhpc webserver status`
  and the Webserver panels say so; before, they said *listening on loopback only*

## 0.17.5

How to fix

Upgrading from 0.17.4 or older:

- The pages of MeshCore, Graywolf and Meshtastic can say *Rebuild available*; they still start as built.
- Only if you want MeshCore's new limit of 512 kept messages: `lhpc build meshcore --yes`, then restart MeshCore if it runs.

Upgrading from 0.17.3 or older: do the steps under 0.17.4 below.

Updating from 0.13.x, with the steps under 0.14.0: before their first start, and with them stopped, move the data of
Meshtastic, MeshCore and Graywolf into the folder of the radio each one runs on; without that they start with empty
data. The example has Meshtastic and MeshCore on radio r2 and Graywolf on r1: put in your own radios and leave out the
lines of stacks you do not have.

```bash
S=~/loraham-pi-control/state      # or `state` in the folder you installed LHPC into
ls -d "$S" && mkdir -p "$S/r1" "$S/r2"
mv -T "$S/meshtasticd" "$S/r2/meshtasticd"            # Meshtastic
mv -T "$S/meshcore" "$S/r2/meshcore"                  # MeshCore, and the next two
mv -T "$S/meshcore-webui" "$S/r2/meshcore-webui"
mv -T "$S/openhop" "$S/r2/openhop"                    # only there if you ran a repeater mode
mv -T "$S/graywolf" "$S/r1/graywolf"                  # Graywolf
```

If a line says "Directory not empty", the stack was started already: stop it, look into both folders and keep a copy
of each before you decide. Never copy one over the other.

Main features

- **Manual**: install any commit of an app's repositories: enter it as **Manual Pin** under Repositories and choose the lane
  **Manual**; an empty field is Known working. In the terminal: `lhpc pin`, then `--source manual`, for an app or one part
- **Manual** also takes a version number, for Graywolf, Meshtastic's web client and command line tool, and Sideband's
  program. It is looked up before it is saved
- **Install** and **Update** have their lane list beside the button, for an app and its parts (a firmware and Meshtastic's
  command line tool go with their app); the page after it shows the plan of that lane only
- **Update** takes your own repository address also for an app that is installed already; before, it refused
- The console's **Update** starts on the lane that is installed; before, Confirm with nothing chosen moved a stack built
  from source to Binary or, without one, to Known working, or refused when that was older
- The console's **Update** to a version type older than the installed one (Development to Known working) shows its
  warning, then moves on Confirm; before, it refused with "the checkout changed after the warning you confirmed"
- `lhpc update` without a name updates only installed apps, and leaves an app installed from its binary on it; before, it
  also downloaded the sources of the others
- `lhpc update graywolf --source stable --yes` installs the newest release that the check found; before, it showed its
  plan and did nothing
- An install or update tries a source download again when it breaks off or no data comes for a while; a build does so
  for Graywolf and the Meshtastic web page
- An update from source cut off while it deletes the old version: the next install, update or build finishes that,
  instead of refusing for every stack until you delete two things by hand
- The installer says when the web console did not start, and what to do, instead of calling it running
- `install.sh` over an earlier installation checks the `state` folder also when the disk fails to answer once; a failed
  install could then delete a folder of yours in it
- `bootstrap-deps.sh` waits up to 5 minutes for another package installation, such as Ubuntu's automatic updates,
  instead of stopping with "Could not get lock"
- A USB or SPI group that was just granted: the USB setup, `lhpc doctor`, the Hardware page and the bootstrap now say
  "reboot the box"; logging out and in does not bring it to the running console
- A full or read-only disk: Start, Restart, Install, Build, Update and the other jobs say that the disk refuses the task
  lock, instead of an internal error on the page
- Ctrl-C during `lhpc self-update --apply` while it installs the Python packages is taken when they are in: the web
  console no longer starts on packages that are still being replaced, and the command says how to finish the update
- A dropped SSH session ends the running `lhpc` command as Ctrl-C does, its build step included (in tmux or under nohup it
  goes on)
- A change of the clock, as on a Pi without a clock chip after a boot, no longer makes the maintenance record *stale*
- A MeshCore CLI port that is out of range on its radio (65500 on the second one) is refused when you save it; one saved
  earlier no longer makes Home and the stack page fail with an error 500
- A Reticulum Connect that is declined or fails no longer removes a radio that was a member already; Remove takes it off
- The RF log of Meshtastic also decodes a second channel that has no key of its own: the node uses the first channel's
- The MeshCore chat node keeps 512 messages for an app that is away, as openHop does: the oldest channel messages go
  first; before, it kept all of them
- An own address for the MeshCom firmware is the one that a build from source fetches; before, the build took LHPC's
- Home, the Hardware pages and an opened stack need about a quarter less computing time to show
- All stacks stay at the versions of 0.17.4

## 0.17.4

How to fix

Upgrading from 0.17.3 or older:

- Only if you joined a Wi-Fi with "allow console from that network" and have a stack page with access mode `no-auth`:
  the join put that network into the page's **Allowed CIDRs**, and an update leaves it there.
- To take it out: Apps, the stack, **Web Proxies**, the page's **Settings**: remove it from **Allowed CIDRs**, type
  `enable-remote-danger` into **Confirm** and press **Apply**.
- Only if a stack's **Settings** have an empty number, port or frequency (`rx_freq: invalid frequency ''`, or Meshtastic
  with the other radio's pins): press **Save configuration** there once; the default is back.

Main features

- Joining a Wi-Fi: when the console or a stack page has no certificate login (access mode `no-auth`), a red box names it
  before the join, and the join opens it to that network only when you tick "allow console from that network" there
- Settings you typed stay in the form when a save or an apply fails, and after a reload: marked as not saved, with
  **Discard changes** beside them. Passwords, keys, the fixed position and **Allow direct access** are never put back
- The firewall's **Policy** and **Configure** list the ports by stack and radio, in the groups Always, Running and
  Stopped; what is open without a password shows in red also on a closed group
- Home's **Webserver** box groups the stacks into Running and Stopped, by radio; its **System** box folds in four
  sections, and a closed **Health** still shows a problem
- Ctrl-C or a dropped SSH connection: an install is rolled back, and an uninstall that removes files finishes. Ctrl-C
  during a build, update or test also ends the step that runs
- A power cut right after a build or the install of a binary no longer leaves empty program files, and one right after a
  settings save no longer undoes it
- On a full or read-only disk a stop still works or says why it cannot, and **Save configuration** says that it failed
- A stack's Settings saved while no radio could run it were gone once the radio was there; the save is now refused, with
  the link to Add Hardware
- An emptied number, port or frequency in a stack's Settings means its default again; before, it was saved empty, and
  the next start could fail on it
- After saving the +20 dBm permission the page stays on the radio you saved it for, also on a box with two radios
- Backup: a second press on Restore, Cancel after it, or an upload in another tab no longer disturbs the running restore
- Reticulum's airtime limits take only a number above 0 up to 100; the node did not start with `1,0` or `5 %`
- A network gpsd whose box lost its power is noticed after about a minute, and the position comes back with it
- The RF logs of Meshtastic and MeshCore decode more: the default channel with any modem preset, a node with a damaged
  settings file, and return paths with 2- or 3-byte hashes
- The MeshCore chat node writes to the SD card only what changed, no longer everything every 30 s
- All stacks stay at the versions of 0.17.3

## 0.17.3

- The online demo shows a box that is set up: Network, Firewall, Webserver, Doctor, update checks and Install Stacks
  answer there too
- A repeater-only radio's page shows the MeshCore CLI's command again when the CLI is set to the port of another node on
  the same box, and that node's Web UI makes room for the CLI
- `lhpc update meshtastic-web --yes` installs the Meshtastic web page; it printed "Nothing to do."
- A self-update and `lhpc source-check` also name Graywolf and the Meshtastic web page when LHPC brings a newer version
- A build, update or start blocked by a terminal still open in a replaced source folder names that process and the way
  out, instead of a repair by hand
- `lhpc doctor` no longer prints the long clock set-up script; Install › Dependencies has it to copy
- A PC with a hardware clock is no longer offered the Pi's time set-up, unless LHPC's chrony file is already there
- All stacks stay at the versions of 0.17.2

## 0.17.2

- MeshCom-Firmware: 9d3736e34 -> 2d81b305d (v4.41a.12.20.P-10-g2d81b305), used by meshcom-firmware

- The "No hardware list" banner links to Add Hardware
- A confirmed action's button reads just "Stopping…" (or "Updating…", "Building…") while it works
- A Webserver Apply that restarts nginx or moves the console shows the "Restarting" page instead of a connection error;
  its button shows the result
- Home's Webserver box names each page or port that is not fine, with a link to the setting that helps; the Webserver
  and page panels use the same colours and words
- A web page that only this box can reach is green, also with plain http; one that isn't running no longer colours the box
- While the listeners can't be read, the Webserver panel and `lhpc webserver status` no longer say "loopback only"
- MeshChat follows upstream's latest commit (v2.4.0-8-g3f259bb): its Interfaces page and network view no longer fail
  once another Reticulum node is connected
- Reticulum: with the internet link and transport on, path requests from the internet for unknown stations no longer go
  out over the radio (they still do with `lora_announce_relay = gateway`)
- The first start of a new MeshCom node no longer repeats its last check for many minutes. Run
  `lhpc update meshcom --yes`.
- "Reset to defaults" on the Webserver page no longer reports remote access as ended while the console's old port or a
  page's port is still open to the network, or while the listeners can't be read
- Headless Pi images: the box's own Wi-Fi is WPA2 only, so devices can join it on a Pi Zero 2 W too, and the first start
  finishes with a network cable plugged in. Write a fresh card to get this

## 0.17.1

- MeshCom-Firmware: 9890d4c05 -> 9d3736e34 (v4.41a.12.20.P-8-g9d3736e3), used by meshcom-firmware
- openhop-core: 9475888ee -> 5956f5248 (v1.1.4-74-g5956f52), used by meshcore-node
- openhop-repeater: 8f99be8f6 -> c618d1f8e (1.1.5-208-gc618d1f), used by openhop-repeater-src
- extra.meshtastic-web: 2.8.2 -> 2.8.3 (2.8.3)

Breaking release!

What breaks

- `lhpc webserver configure` refuses a change that newly opens the console to the network without client certificates
  (`no-auth`), unless you add `--confirm-phrase enable-remote-danger`.

How to fix

Upgrading from 0.17.0:

- Only if Reticulum's web page was saved on more than one radio: LHPC now uses one entry, an enabled one first, then the
  lowest radio's. Check the port and access of Reticulum's web proxy before you press Apply.
- Only if a web page is saved for a radio that was disabled at the last Apply: press Apply on the Webserver page once.
  Until then a radio change in the console that affects nginx's configuration asks for it.
- Only if a script of yours opens the console to the network without client certificates: add
  `--confirm-phrase enable-remote-danger` to its `lhpc webserver configure`.

Main features

- Webserver box: a page's colour follows the addresses it allows, not its mode's name. A stopped web UI or instance
  and a radio that is disabled, removed or on another band read grey.
- Console: a button that applies web, radio, clock or firewall settings shows at once that it works.
- `lhpc webserver configure`, `init`, `disable-remote` and `tls-renew` name `lhpc webserver apply` as a next step.
- Home: a new radio's card comes first in the first row, also when this browser keeps its own card layout.
- An accepted Start, Restart or Connect shows in the task banner instead of a message of its own, now also on an app's
  own pages. A finished start can be closed.
- Home: a radio's card no longer keeps an old state when an app comes up while the page loads.
- Time page: shows "synchronising…" for up to a minute while chrony waits for its first sync, and updates itself when a
  source has the clock.
- Home's RX-TX Monitor and `lhpc daemon <rid>` show the last received packet's RSSI and SNR (from the radio's RF log)
  and the count of receive errors.
- Web pages: in the console, switching a radio on or off or removing it needs no Apply when no other webserver
  settings await one. Reticulum's page stays when its node moves to another radio.
- Webserver: after a start with an unverified firewall the console opens to the network again by itself once the
  firewall is verified, when no other webserver settings await an Apply.
- Webserver: renewing the server certificate in the console asks nginx to reload.
- Console: Firewall › Apply & commands has an Apply button where LHPC can apply firewall changes itself. A web proxy
  switched off with port 0 stays off when you press Apply in its Settings without a change.
- Home: the firewall line no longer keeps an old state, such as "Transition cleanup pending", until you reload.
- Console: Firewall › Apply & commands also has an Apply web server button, below its command. Home's firewall apply
  instructions link there when its Apply button is available.
- Home: NomadNet (while the Reticulum node runs) and Voice (terminal), opened with the command LHPC shows, now read
  running, on their own radio only (two radios set to the same Voice socket both show it).
- MeshCore as repeater only: Home and the Apps page say why there is no MeshCore CLI command instead of showing one that
  cannot connect.

## 0.17.0

Breaking release!

What breaks

- LHPC's managed systemd units change. Without LHPC's nginx front end, installs that use them need the first step
  under "Upgrading from 0.16.15" once.

How to fix

Upgrading from 0.16.15:

- Without LHPC's nginx front end, if you use LHPC's managed services: run `lhpc self-update --repair-integration` once
  after upgrading. The console may show `units-stale` until its next update; `lhpc status` is authoritative.
- Installed with `--no-service`: an update to 0.17.0 from the shell still runs 0.16.15's updater, which adds LHPC's
  systemd units and enables them where the user's systemd runs.

Main features

- Self-update: an update to 0.17.0 from an older release installs the new units without a command where LHPC's nginx
  front end runs; the console may briefly become unavailable after the update.
- Self-update: an update that changes LHPC's systemd units installs them itself, from the shell and from the console.
  While units-stale remains recorded, `lhpc status` names the repair command.
- Self-update: from 0.17.0 an update leaves an empty LHPC unit set empty (an install made with `--no-service`).
- The update may warn that a reboot starts the console loopback-only. If you last applied the firewall with LHPC 0.16.12
  to 0.16.15, that can be wrong: before you reboot, do what `lhpc firewall` says.
- Firewall: LHPC applies its own changes, and there is an on/off switch (Firewall page, `lhpc firewall on|off`). To get
  it, run the apply command on the Firewall page once; until then the firewall works as before.
- Firewall: narrowing SSH access in the open-port settings, or saving a stack port that is SSH's, asks for one confirm.
  Root does not check it: a program that runs as LHPC's user can change the firewall without sudo, SSH included.
- Firewall: the apply command LHPC shows writes its script anew before it runs it; `lhpc firewall --script` fails when
  it cannot write the script.
- Access point: **Back to AP mode** is refused while a firewall change is unfinished, and it names the command that
  switches the firewall's AP rules on when they are off.
- Apps › LoRaHAM Pi Control › Time shows what sets the clock, switches NTP/GPS on or off and sets the time by hand.
  On an installed box, run once the command the page shows to get the buttons.
- Time page: "Use this" on the GNSS row compensates for the time spent reading GPS data.
- GPS: LHPC's feed no longer stays stale after the clock has gone back.
- The web console clears a stuck update and renews a client certificate (**Renew** in the certificate table), and a
  remote browser with a valid client certificate can download the `.p12` files.
- The Firewall page and `lhpc firewall` name an unreadable settings file when LHPC needs it to build the rules.
- Voice: opening the settings or quitting while talking ends the transmission first, and a stalled microphone no
  longer blocks them. Run `lhpc update voice --yes`, then `lhpc build voice --yes`.
- MeshCore: the GPS file for openHop never takes over a file another account left at its temporary name. Run
  `lhpc build meshcore --yes`.
- Home: **Restart console** on the system card restarts the web console only; the running stacks and jobs keep
  running.

Components

- LoRaHAM_Voice: 6a5670bbc -> e9c13fe9d (e9c13fe), used by loraham-voice, loraham-voice-cli
- loraham-meshtastic-bridge: 66d18e27c -> 3ec8a5ca8 (v0.1.3-2-g3ec8a5c), used by meshtastic-bridge

## 0.16.15

- MeshCom-Firmware: 507e59991 -> 9890d4c05 (v4.41a.12.20.P-4-g9890d4c0), used by meshcom-firmware

Breaking release!

What breaks

- After the update a running radio shows as offline, because the radio sockets moved from `/tmp` to LHPC's private
  folder.

How to fix

- Upgrading from 0.16.14: stop daemon, chat, voice, kiss, reticulum and meshcom where installed and run for each
  `lhpc update <stack> --yes`, then `lhpc build <stack> --yes` (one installed as a binary needs only the update).
- Where MeshCore is installed, stop it too and run `lhpc build meshcore --yes`.
- Only if you typed a `/tmp` path into a stack's daemon socket setting: first set it to the default that
  `lhpc config <stack>@<radio>` lists. An empty field is not the default.
- Then restart every stack you use, a stopped one too, on each of its radios (`lhpc stack restart <stack>@<radio>`;
  where Graywolf is used, only Graywolf, not KISS). A reboot does not start a stack you stopped.
- Each stack starts with its *Daemon radio parameters* card, values saved there earlier too (*Reset to defaults*
  drops them).

Main features

- Reticulum: from interface v0.4.5 on, a node you start by hand with your own config may open its client port to
  the network. The port has no login: limit it with your firewall. The config LHPC writes keeps it on this box.
- Meshtastic 2.8 keeps GPS on with gpsd at a loopback address (`auto`, `localhost`; not this box's LAN address): the
  node reads gpsd directly, not the LHPC feed it did not accept. Restart a running Meshtastic once after the update.
- An open port held by another program is named as that on Home, in yellow; red stays for LHPC's own open port and for
  one whose program LHPC cannot tell.
- Remove radio deletes all its data (settings, identities, logs) after a warning; its id is free again.
- LoRaHAM daemon: its *Daemon radio parameters* page shows the values the radio reports, else the saved ones; *Apply*
  sends changes to the radio and saves nothing. The menu *Live radio settings* is gone.
- LoRaHAM daemon, same page: *Reset to defaults* is now *Daemon defaults*; the new *Stack defaults* takes the running
  stack's saved values back to its defaults.
- Restarting a stack on one radio brings back the optional apps you started there by name; a daemon stop that a
  running chat blocks names the process to end.
- Reticulum: saving a joined radio's settings, or a refused Connect, no longer changes the node's config while another
  start or stop is writing it.
- MeshCore with plugins: after a clean stop on a slow box, update and build no longer ask for a reboot. The build for
  this update may ask once more.

## 0.16.14

- MeshCom-Firmware: 546716e6e -> 507e59991 (v4.41a.12.19.PA), used by meshcom-firmware
- openhop-core: 95fd8f0aa -> 9475888ee (v1.1.4-67-g9475888), used by meshcore-node
- openhop-repeater: 12e3569b8 -> 8f99be8f6 (1.1.5-200-g8f99be8), used by openhop-repeater-src

- Reticulum: its radio panel takes a preamble of 6–512 symbols, the range its interface accepts; Save refuses a
  larger value instead of the node failing at its start.
- Sideband: the location plugin is enabled from the first start.
- MeshCom runs on Espressif QEMU esp-develop-9.2.2-20261109; its source build accepts an older system meson. Run
  `lhpc update meshcom --yes`.
- MeshCore: the GPS file for openHop is never written through a symlink planted at its temporary name. Run
  `lhpc build meshcore --yes`.
- KISS: the firewall page lists KISS when its allow-list is open and "Bind host" is empty. With LHPC's firewall on,
  apply it again after the update, ticking KISS for network access; until then that KISS and its Graywolf do not start.
- KISS: "Bind host" works now; empty (the default) follows the allow-list, as before. An address you saved there
  counts from now on: this box must have it, and Graywolf and the serial link need 127.0.0.1 or 0.0.0.0.
- Install and self-update work on a system whose Python `packaging` is older than 24.2.
- A start refused for a missing callsign or name links to the field to fill in.
- Home puts a newly added radio's card first in the default layout.
- A start, build or update blocked by a running auto-install says so and since when.
- New console tab icon.
- MeshCore is ready for the newest openHop: its new library is installed, and a password hashed in openHop's
  dashboard no longer stops the stack from starting.
- MeshChat's settings load again (`lhpc build reticulum --yes`).
- Newer Python libraries for MeshCore, MeshChat and meshcore-cli.

## 0.16.13

- meshcore-cli: bde74dc89 -> d99ad1bbb (v1.6.18), used by meshcore-cli
- LHPC libraries: click 8.5.0 -> 8.5.1, pycparser 3.11 -> 3.12, setuptools 84.0.0 -> 84.2.1

- LoRaHAM daemon and chat v1.7.7: the chat refuses another user's daemon socket under `/tmp`. Run `lhpc update
  daemon --yes`, `lhpc update chat --yes`, `lhpc build chat --yes` (a source-built daemon: `lhpc build daemon --yes`).
- The Meshtastic RF-log decoder uses pycryptodomex 3.24.2.
- Pins: PlatformIO 6.2.0 (Meshtastic and MeshCom firmware builds), cryptography 51.0.1, Sideband 2.3.2
  (`lhpc update reticulum --yes`, then `lhpc build reticulum --yes`).

## 0.16.12

Breaking release!

What breaks

- Where the console shows *Update required* after the update, a reboot before the fix starts the console
  on the box only (loopback).

How to fix

- Run the commands the *Update required* notice lists, once, before a reboot.

Main features

- Firewall: a second apply while a transition cleanup is pending keeps the old proxy port open and the old
  blocked port blocked until the cleanup, instead of failing its check.
- Firewall helper refusals and apply messages say in plain words what was checked.
- Docs: shorter pages that link the page owning each detail; the test matrix says +20 dBm TX on the LoRaHAM
  board is not tested.
- Code comments say what the code does now (internal clean-up).

## 0.16.11

0.16.11 is a patch release; nothing breaks.

- Web console and CLI: unused code, settings and style rules removed (internal clean-up).
- Fixed the first-boot firewall error that stopped all OS image builds with LHPC 0.16.10.
- Console: scripts and styles are sent compressed and cached until the next update, hidden tabs stop asking for
  live data, and greyed settings are easier to read.
- CLI: help and messages are shorter and say what each command does; removed internal codes from CLI
  messages.
- Install, update and build messages are shorter and name the file or command to check.
- Radio, network, firewall and web server messages are shorter; shown addresses use the configured web
  scheme and port.
- Web pages: shorter texts; the start refusal names `lhpc webserver expose`.
- Settings pages: shorter texts; *Reset to defaults* says it turns stack web proxies off.

## 0.16.10

0.16.10 is a patch release; nothing breaks.

- No change in how LHPC works on a box or PC (internal clean-up only).

## 0.16.9

0.16.9 is a patch release; nothing breaks.

Main features

- MeshCore: the stack page says *Rebuild available* after this update (the bundled host's code was tidied, no
  change in behaviour); MeshCore still starts as built, and Build picks the change up.
- CLI: `lhpc stack` and `lhpc kill` exit 2, the usage-error code, on a bare `<stack>` that must name its radio
  (`<stack>@<rid>`), as `lhpc config` does.

## 0.16.8

0.16.8 is a patch release; nothing breaks.

Main features

- Installer: after a default uninstall, a reinstall and `uninstall.sh --purge` work again; `install.sh --target`
  sets the HTTPS console up in that target; a bare `lhpc uninstall --yes` also removes binary-installed stacks.
- Two radios running the same stack: a failed start or a post-start re-run on one radio leaves the other alone.
- CLI: a declined `--join` saves nothing, `lhpc test --tx` names a band without a radio, `lhpc --help` hides
  internal commands, a busy `lhpc install` names a working retry.
- GPS: `lhpc gps --source nmea` checks this box's gpsd; `bootstrap-deps.sh --with-gps` on a PC with a hardware
  clock says gpsd is not installed by this run, and the script removes its temporary files.
- Network: after a Wi-Fi join the panel shows the router's name when the router hands out a local domain; a join
  that allows the console also adds it to the console certificate.
- Console: Install Stacks opens its form on the Install level's own page; in a row opened by a click, Scheme
  http offers only the no-auth access mode.
- Firewall: a failed apply prints why it failed and what was undone.
- Test lab: one Docker or Podman line runs the published lab image on your own PC (docs/testlab.md); in a
  Codespace, links to MeshCore's web UI and the stack proxy pages open the forwarded address.
- Reticulum: the build log names the Sideband install on the step that runs it.

## 0.16.7

Breaking release!

What breaks

- Where the console shows *Update required* after the update, a reboot before the fix starts the console
  on the box only (loopback).

How to fix

- Run the commands the *Update required* notice lists, once, before a reboot.

Main features

- Console: on a box without internet or DNS, Update/Install, Check for updates and the doctor page answer without
  waiting for retries, and Reticulum's Connect runs in the banner; installs and updates keep their retries.
- Firewall: narrowing a stack's allowed networks to other networks blocks open connections from the removed
  ones, and a single allowed host (/32) applies. MeshCore refuses a GPS file another account created.
- Upstream pins: KISS TNC v0.6.6, rns-interface v0.4.4, Meshtastic bridge v0.1.3, MeshCom bridge v0.3.3.
- Test lab: the Codespace badge opens GitHub's quick start page: one button creates the lab with default
  settings, or resumes your existing one.
- The log docs (job logs, run-log cap, RF logs, Decrypt) have their own page, docs/logs.md.

## 0.16.6

0.16.6 is a patch release; nothing breaks.

Main features

- Test lab: the Codespace opens with every stack built, from a lab image published at each release.

## 0.16.5

0.16.5 is a patch release; nothing breaks.

- No change on a box or PC.

## 0.16.4

0.16.4 is a security patch release; nothing breaks.

Main features

- Web UI: refusal pages for invalid band or radio selections (such as an unknown `radio` in a log page link) are
  sent as plain text, so a crafted link can no longer put its own markup on that page.

## 0.16.3

0.16.3 is a patch release; nothing breaks.

Main features

- Web UI: browser tabs show an icon; the menu rows' links (logs, page ›) and the log page tabs are larger tap
  targets; every form field has a name for screen readers.
- The pinned dependency list is now `requirements.txt` (`requirements.lock` stays as a link to it), so GitHub's
  dependency graph shows the exact versions a box installs.

## 0.16.2

0.16.2 is a patch release; nothing breaks.

Main features

- Apps › LoRaHAM Pi Control › Backup: the button is "Create Backup" and a banner says "Creating backup..." and then
  "Backup successful"; the panel no longer shows the `lhpc backup` / `lhpc restore` commands.
- Apps: the page lists only the installed stacks (Auto-install installs the others); a radio card's Start a stack
  dropdown offers only installed stacks, else it says "No stacks installed".
- A failed boot restore names the working restart command, `lhpc stack start <stack>@<rid>` (CLI and dashboard); the
  empty Web Proxies All Stacks form says "No enabled radio in the hardware list can run a stack with a web UI."
- Test lab in Codespaces: every start brings the simulated gpsd and the local APRS-IS sink up again (before, only
  `lhpc-testlab reset` did, which also rebuilt every stack); `lhpc-testlab fakes` does it by hand.

## 0.16.1

0.16.1 is a patch release; nothing breaks.

How to fix

- An install from before 0.16.0 needs gpg and gpg-agent for password backups and restores: run
  `sudo apt install gpg gpg-agent` once (a new install has them).

Main features

- MeshCore: meshcore-cli 1.6.16 with meshcore 2.3.24.

## 0.16.0

Breaking release!

What breaks

- `lhpc secrets …` is gone: the commands are `lhpc backup` and `lhpc restore`; backup files made before 0.16.0 are
  refused, and a backup needs every stack stopped.
- SSH is now the "SSH" row of Firewall › Open ports (`lhpc firewall open-port`); `--ssh-ports` is gone and the row
  does not follow a later sshd port move: change the row.

How to fix

- After updating, stop every stack (`lhpc stack stop <stack>@<rid>`) and make a new backup with `lhpc backup`.
- After updating, check the SSH row's port(s) under Firewall › Open ports, then run the firewall apply command once
  (`sudo bash ~/loraham-pi-control/config/files/firewall/firewall-apply.sh`) before a reboot.

Main features

- Firewall › Open ports: one list of rows with port ranges, in the console and with `lhpc firewall open-port`.
- `lhpc backup` / `lhpc restore` carry settings and radio logs too, so one file restores a whole box; optional
  password; console download and restore.
- The LoRaHAM daemon is v1.7.5: at a stop it frees its GPIO lines before it releases its pin and instance locks.
- Meshtastic: `lhpc stack start` now waits out the node's reboot that LHPC's settings order, so a client right
  after the start no longer hits the reboot gap.

## 0.15.3

- openhop-core: 1fb73054d -> 95fd8f0aa (v1.1.4-1-g95fd8f0), used by meshcore-node
- openhop-repeater: b544ddd59 -> 12e3569b8 (1.1.5-2-g12e3569), used by openhop-repeater-src

## 0.15.2

Breaking release!

What breaks

- Meshtastic follows develop 2.8.3 (web client 2.8.2): the published binary runs the daemon backend, no compile;
  an SPI radio moves to the daemon at its next start.
- Reticulum 1.6.2, LXMF 1.3.2, NomadNet 1.5.2, Sideband 2.3.2: peers on Reticulum 1.6.0 or older cannot talk to it.

How to fix

- Keep a Meshtastic radio on SPI: `lhpc config meshtastic@<rid> backend spi`.
- Update every Reticulum peer that runs 1.6.0 or older to 1.6.1 or newer.

Main features

- The LoRaHAM daemon is v1.7.4, built with a newer RadioLib (8.0.0-94-g8b0625a2); protocol and settings are
  unchanged.
- meshcore-cli 1.6.15, MeshCom firmware 4.41a and openHop core + repeater at their current dev lines.
- Reticulum's direct SPI driver logs a frame with a bad CRC with a running count (was dropped silently).
- Auto-install on the binary channel no longer asks GitHub's release API, so a rate-limited box still installs; a
  refused stable check names the API's answer, and a `~/.netrc` entry for `api.github.com` lifts its hourly limit.
- Installing or updating Meshtastic from the binary also builds its bridge; no hand step before the first start.

## 0.15.1

0.15.1 is a patch release; nothing breaks.

Main features

- Home: a box with no radio shows its "No radio configured yet" card alone; a USB radio's card shows a USB mark,
  green when its stick is plugged in, red when a start would be refused; each running stack's heading links its RF log.
- Auto-install: the Abort button goes away once the run has ended.
- `lhpc webserver expose`: the question to replace the server certificate no longer shows as an `ERR` line.
- Client certificates: a newly created client CA carries the box's name and the docs label each certificate
  per box (`lhpc-laptop-<hostname>`), so a browser that knows two boxes tells them apart.
- GPS `auto` with no receiver: the stacks show `no receiver` with the hint `lhpc gps --source fixed|off`
  instead of degraded; a receiver that stops delivering still shows degraded.
- The manual Raspberry Pi install moved from the README to docs/install-pi.md.

## 0.15.0

Breaking release!

0.15.0 is 0.14.9 as the release of the 0.14 line: LHPC on a PC, Meshtastic through the daemon, Doctor and the
reworked web console. Coming from 0.14.9, nothing changes; coming from an older 0.14 release, these break:

What breaks

- LHPC's five systemd user units changed (0.14.7): every box needs a one-time repair; until then status and doctor
  name it and `lhpc self-update --apply` refuses.
- The Dependency Overview page (`/dependencies`) and the Auto-install cards are gone (0.14.9); both now live under
  Apps › LoRaHAM Pi Control › Install.
- Meshtastic's dev lane builds `develop`, not `master`, and an SPI radio on a transparent-radio build moves to backend
  `daemon` at its next start (0.14.5).

How to fix

- From 0.13.x: first 0.14.0's "Upgrading from 0.13.x" below.
- Follow "Upgrading from 0.14.4", "… 0.14.6" and "… 0.14.8" below from your release on, in that order; from 0.14.6
  or older, run `lhpc self-update --repair-integration` first.

Main features

- Install on a Debian 13 or Ubuntu 26.04 PC (x86_64, docs/install-pc.md); the daemon, MeshCom and Meshtastic
  install there as prebuilt binaries, and Meshtastic runs on a USB stick from its dev lane.
- A headless PC image is published beside the Pi images (proven in a virtual machine only).
- Meshtastic runs through the LoRaHAM daemon on any radio from its dev lane; every radio on a box is its own node.
- Apps › LoRaHAM Pi Control › Doctor runs `lhpc doctor` in the browser; its build, install and update fixes are
  buttons.
- The dashboard's cards drag into any order; Install › Dependencies lists every dependency of LHPC, the web server
  and each installed stack.

## 0.14.9

Breaking release!

This release removes the Dependency Overview page (`/dependencies`) and the Auto-install cards, and renames two
Install entries; their places are now under Apps › LoRaHAM Pi Control › Install.

- Dashboard: drag cards by their header into any order and rows (press and hold on phones, a Move button by keyboard);
  the layout is kept per browser.
- Apps › LoRaHAM Pi Control › Install: Update is now LHPC-Update, System dependencies is now Dependencies.
- On a PC, the dependency counts take a stack's SPI device as optional, and its row no longer shows the Pi's
  `config.txt` command.
- Install › Dependencies shows every dependency of LHPC, the web server and each installed stack, one fold per group;
  a stack's System dependencies uses the same rows, so a build tool a binary install does not need reads "not needed".
- Removed: the Dependency Overview page (`/dependencies`) and its Apps card; use Apps › LoRaHAM Pi Control › Install ›
  Dependencies.
- Auto-install is now Apps › LoRaHAM Pi Control › Install › Install Stacks, usable inside the tree; its page
  (`/auto-install`) stays as the level's page.
- Removed: the Auto-install card on Apps and the second card of All menus; use Apps › LoRaHAM Pi Control › Install ›
  Install Stacks.
- Install Stacks (Auto-install) starts with no stack ticked; tick the stacks to install, or All. The CLI
  `lhpc auto-install` is unchanged.
- The Install Stacks page headings and the welcome button drop "all": Install and Build Stacks, Update Stacks,
  Install and update stacks.
- Web page footer: the version links to the update section on Apps; the footer has no Home link any more.
- Web page header is slimmer: the title links to Home and shows the box name when it fits; Apps sits at the right.
- Home: a part that turns from degraded to running refreshes the page within the poll; in the first minute after a
  start a missing listener reads *starting*, not *degraded*. A booting row on a band card keeps its Stop.
- Home: a card's component row that has nothing else to show (a library or firmware) shows its installed version
  when known.
- Radio card RX-TX Monitor: the uptime reads as days, hours, minutes and seconds (`1d 5h 34m 05s`); no `0d` under a
  day.
- The online demo now follows releases again.
- A settings or hardware change refused while Auto-install runs now says so.
- A port the firewall drops reads safe also while a firewall transition cleanup is pending.
- Webserver card: a port the firewall drops reads "blocked by firewall".
- Webserver card: a reachable port reads "public · firewall not verified" while the firewall is absent, not verified
  or has changes not yet applied.
- Web console: `GET /api/doctor` returns the same checks as `lhpc doctor`, as JSON.
- Apps › LoRaHAM Pi Control › Doctor shows `lhpc doctor`'s checks grouped, problems first; it runs only when you open
  it or press Run again.
- Doctor's build, install and update fixes are buttons that start the task; other commands are copy boxes, and a
  fix on a settings page links to it.
- Doctor reissues a client certificate marked for expiry once you confirm the revocation, and shows the new
  passphrase once.
- Doctor's Repair button rewrites the units when boot restore would be skipped and the console can reach systemd
  (otherwise it names the shell command); the console keeps running.
- `lhpc doctor` names the next step for an expired server certificate, an unanswering `systemctl --user` and
  resource conflicts; a missing `/dev/gpiochip0` is only information on a PC.
- Web console: the one-time passphrase of a newly issued client certificate shows under the Issue button, in its
  result, no longer at the top of the page.
- Webserver: in the default access mode the server CA certificate (`/webserver/ca.crt`) downloads without a client
  certificate, so a phone can fetch the trust first; nothing else is opened, and the CA's private key is never served.
- Web console: Webserver and mTLS proxy › Certificates › Server certificate has a Download ca.crt button.

Added

- A PC (Debian 13, Ubuntu 26.04) installs Meshtastic as a prebuilt binary, like the Pi.

Fixed

- On a host without a Bluetooth adapter (a VM, a PC without it) the first Meshtastic radio gets its own node MAC from
  the machine-id, so meshtasticd no longer refuses to start with a blank MAC.
- `lhpc meshtastic --info` right after a Meshtastic start no longer fails: the start's node identity step now waits
  for the node's replies, so none is left for the next client.

Upgrading from 0.14.8

- A bookmark of `/dependencies` no longer opens; use Apps › LoRaHAM Pi Control › Install › Dependencies.
- On a PC, Meshtastic runs on a USB stick from its dev lane: `lhpc update meshtastic --source dev --yes` switches the
  source build and builds it.

## 0.14.8

- meshcom-qemu-raspi: 32e9daa66 -> 441adf5ca (pin/32e9daa-7-g441adf5), used by meshcom-gps-relay, meshcom-qemu
- openhop-repeater: 521ff9c27 -> 371cafe3f (1.1.4-249-g371cafe), used by openhop-repeater-src

## 0.14.7

Breaking release!

This release changes LHPC's five systemd user units: they drop `ProtectKernelModules=`, which Ubuntu 26.04 refuses.
Every box needs the first step under "Upgrading from 0.14.6" once. A downgrade to 0.14.6 or older restores at boot
only after that release's `lhpc self-update --repair-integration`.

- loraham-rns-interface: 6c92f2291 -> fa3c702cb (v0.4.2), used by rns-lora-interface

Fixed

- Reticulum: while the node's port is taken but refuses connections, neither a radio's card nor an app started on
  the node (lxmd, NomadNet, Sideband) brings up the box's radios a second time.
- Install on a PC: on Ubuntu 26.04 the web console starts (LHPC's user units no longer carry
  `ProtectKernelModules=`).
- Install on a PC: `bootstrap-deps.sh` installs `dbus-user-session` and `lhpc doctor` names it when it is missing;
  without it the web console did not start (226/NAMESPACE).
- Install by hand (README step 5, docs/install-pc.md step 4): a last line now installs the WebGUI's units; without
  it the WebGUI did not start.
- Add Hardware: on a box with no hardware list and no board set up (a PC), the first USB stick can be added and
  creates the list; after `lhpc hardware unset`, with nothing else set, the old-configuration banner no longer shows.
- Install and update: the Meshtastic web client and graywolf downloads from GitHub retry any failed answer up
  to 3 times, so a passing unusual HTTP error from GitHub no longer stops the install.

Upgrading from 0.14.6

- Every box, once after the update: `lhpc self-update --repair-integration`; until then status and doctor name it and
  `lhpc self-update --apply` refuses. A box installed by hand runs the next step instead (it includes this one).
- A box installed by hand (README step 5 or docs/install-pc.md step 4): run `lhpc self-update --repair-integration &&
  lhpc webserver init && lhpc webserver start-service` once (it installs the WebGUI's units).
- A PC without dbus-user-session (`dpkg -s dbus-user-session` fails): first `sudo apt install -y dbus-user-session`,
  then the line above where it applies, then reboot.

## 0.14.6

- meshcom-qemu-raspi: b4d3bc0c2 -> 32e9daa66 (pin/32e9daa), used by meshcom-gps-relay, meshcom-qemu
- MeshCom-Firmware: 5bca4703b -> 991119081 (v4.40a.11.22-44-g99111908), used by meshcom-firmware
- openhop-repeater: 98444069e -> 521ff9c27 (1.1.4-247-g521ff9c), used by openhop-repeater-src
- extra.meshtastic-web: 2.7.2 -> 2.8.1 (2.8.1)

## 0.14.5

Added

- `bootstrap-deps.sh` knows its platform: a Raspberry Pi, or Debian 13 / Ubuntu 26.04 on x86_64. On any other it
  prints a warning and continues.
- On a PC, `bootstrap-deps.sh` leaves out `config.txt`, `liblgpio-dev` and, with a hardware clock, the time source; it
  grants only the groups the system has, and a stack start no longer requires a group the system does not have.
- On a PC, `lhpc doctor` and a start of Meshtastic's or Reticulum's `spi` backend say *unsupported on x86_64 (needs
  SPI)*; nothing is refused. Meshtastic on the `daemon` backend is allowed on a PC, not proven yet.
- On a PC, the install's dependency check of an `spi` backend only warns for the SPI device, with that reason, and
  names `lhpc config <stack>@<rid> backend daemon` when the stack has a daemon backend.
- On a Debian 13 or Ubuntu 26.04 PC, the daemon and MeshCom install from a prebuilt x86 binary, as on a Pi;
  Meshtastic installs from source there.
- Install LHPC on a Debian 13 or Ubuntu 26.04 PC with the new guide, docs/install-pc.md.

Changed

- Meshtastic's dev lane builds upstream `develop` (tip of tree) instead of `master`.
- Meshtastic runs through the LoRaHAM daemon on any radio (backend daemon; needs a meshtasticd with transparent radio,
  today the dev lane); backend spi keeps the direct RF95 path, and an SPI radio with an older build stays on it.
- Meshtastic on the daemon has its Daemon radio parameters panel: its POWER is the bridge's TX power ceiling; it
  sends after a CAD timeout, with a 1 s CAD wait (other stacks keep theirs).
- A second Meshtastic radio on one box is its own node: from r2 on, each radio gets its own node number (r2's changes
  once, it was r1's).
- `lhpc update` refuses an update that builds from source, as `install` does, while a mandatory system dependency is
  missing, naming its install command (it used to build and then fail).
- A settings save that checks ports is refused, naming the file, while a stack's settings file does not read (it no
  longer fails with an error).
- A daemon on a USB radio no longer waits for a reboot after a change of the SPI chip-select mode.
- Builds use PlatformIO's own build cache when `PLATFORMIO_BUILD_CACHE_DIR` is set for LHPC (unset: no cache, as
  before).
- A stack settings file that does not read no longer breaks the dashboard, Apps page, firewall view, webserver apply,
  other stacks' starts or the remote console at boot; its own settings page answers 409, "Repair or remove it".
- On a binary Meshtastic install the console no longer refuses the web client's Build, and every console Build of
  the web client keeps its chosen line (stable/dev) and records it, as `lhpc build meshtastic-web` does.

Upgrading from 0.14.4

- A Meshtastic on the stable or dev lane, or moving to one, needs libjsoncpp-dev: run `sudo apt install -y
  libjsoncpp-dev` (or `sudo bash bootstrap-deps.sh`) before its next start, install or update.
- With the managed firewall installed, apply it once before Meshtastic's next start (a new row per radio for its
  bridge): until then a backend `daemon` start is refused and prints the commands.
- A Meshtastic installed from the dev lane stays on its `master` commit until `lhpc update meshtastic --source dev
  --yes` moves it to `develop`; its warning about commits only this checkout has means `master`'s, which stay upstream.
- A Meshtastic on the dev lane has no bridge yet (backend `daemon` needs it): before its next start run `lhpc install
  meshtastic --source dev --yes && lhpc build meshtastic-bridge` (it keeps the installed checkout).
- On a build with transparent radio an SPI radio's next Meshtastic start moves it to backend `daemon`; to keep `spi`,
  run `lhpc config meshtastic@<rid> backend spi` first.
- A 32-bit OS on a 64-bit CPU that installed a prebuilt binary (it cannot run): for each such stack
  `lhpc install <stack> --source pinned --yes`, then `lhpc build <stack> --yes`.

Fixed

- A stack installed as a binary (daemon, Meshtastic, MeshCom) no longer asks for build tools, -dev packages or a
  library its binary does not link; the binary install checks the artifact's own packages.
- `lhpc update <component>` for a component of a stack with a published binary names the stack to update (and
  lhpc's own update for a part lhpc runs) instead of saying no binary is published.
- A component without an update of its own, named where a stack is wanted, points at its stack's update and lhpc's own
  instead of at itself.
- A 32-bit OS on a 64-bit CPU (such as 32-bit Raspberry Pi OS on a Pi 4/5) no longer gets a prebuilt binary it
  cannot run; a new install builds from source.

## 0.14.4

- MeshCom-Firmware: 2dcac7d85 -> 5bca4703b (v4.40a.11.22-42-g5bca4703), used by meshcom-firmware
- reticulum: e40191b3d -> f55c0c6ea (1.6.1-2-gf55c0c6e), used by rns
- nomadnet: b2f852c9e -> c9dbc11d9 (1.5.1), used by nomadnet
- lxmf: c3ff2d6dc -> 7dfc83535 (1.3.1), used by lxmd

## 0.14.3

Fixed

- Stack stop: members of a component's own process group that outlive its main process are SIGKILLed after a grace
  (manifest `stop_group_grace`, default 30 s), so a stop no longer leaves them running; the main process never is.
- Stack stop: a stop that leaves a process running names that instance's hard stop, `lhpc kill <stack>@<rid>`.

## 0.14.2

- MeshCom-Firmware: bcc3b3ef8 -> 2dcac7d85 (v4.40a.11.22-26-g2dcac7d8), used by meshcom-firmware
- openhop-core: 141d94492 -> 63f9d305a (v1.0.10-490-g63f9d30), used by meshcore-node
- meshcore-cli: 6d9547f5b -> 34355c914 (v1.6.10), used by meshcore-cli
- openhop-repeater: 72266e24f -> 98444069e (1.1.4-231-g9844406), used by openhop-repeater-src
- sideband: ef572b58e -> 1d7670cbd (2.3.1), used by sideband

## 0.14.1

Fixed

- Image builds: the bootstrap no longer stops at its USB setup when the build boots the image's system (no udev runs
  there); udev reads the rule at the first boot.
- Home: with no radio configured, a card says so and links Configure Hardware.

## 0.14.0

Breaking release!

0.14.0 names every radio by its id and runs each stack per radio: settings, ports, commands and the firewall rows
change. A 0.13.x box needs the steps under "Upgrading from 0.13.x", in their order. Or start fresh:

- Fresh start (all settings and stack data are lost): first copy away what you keep;
  `~/loraham-pi-control/config/secrets/` holds the MeshCore and repeater identities.
- With the managed firewall installed: `sudo bash ~/loraham-pi-control/config/files/firewall/firewall-reset.sh`.
- Then `bash ~/loraham-pi-control/src/loraham-pi-control/uninstall.sh --purge` and install 0.14.0 as the README
  says, or flash the ready-made 0.14.0 image.

Upgrading from 0.13.x

In this order. Before the update:

- Finish or undo an interrupted binary install with 0.13.x (`lhpc install <stack> --source binary --yes` completes
  its recovery): 0.14.0 refuses the older binary-install journal by name.
- Reticulum links switch to RNode framing together: on every box, stop Reticulum first (`lhpc stack stop
  reticulum@<rid> --yes`; an update never stops a running stack).
- Voice runs on 433 radios only and Reticulum on 868 radios only: stop Voice on an 868 radio and Reticulum on a
  433 radio; afterwards they have no instance there (their old settings files stay unused).

The update, then before the reboot:

- `lhpc self-update --apply`. Its result may say "N config default migration(s) could NOT be completed and will be
  retried on the next self-update.": ignore it, 0.14.0 no longer migrates settings.
<!-- upgrade-0138: the slow-build lane runs these commands (lhpc_testlab.upgrade_0138); a test keeps them equal -->
- 0.13.8's update stopped with "git refused the fast-forward": in `~/loraham-pi-control/src/loraham-pi-control` run `git status --short --ignored` (what the reset replaces, ignored files marked !! included: copy away any you need),
  `git log --oneline origin/main..HEAD` (local commits the reset abandons: if it lists any, keep them first, e.g. `git branch keep-local`), `git reset --hard origin/main`, `lhpc self-update --apply --yes`; if that still reports local changes, copy away anything you need, then run `lhpc self-update --apply --overwrite --yes` only if you agree to discard them.
- If that reset fails with "index.lock': File exists": once no git runs in that checkout, `rm .git/index.lock`, then
  run the reset again.
<!-- /upgrade-0138 -->
- Radio detection needs the system gpiod/spidev in the console's venv: run once `sed -i 's/= false$/= true/'
  ~/loraham-pi-control/venv/lhpc/pyvenv.cfg`.
- With the managed firewall installed, apply it once (the helper changed, each radio has its own rows): `sudo bash
  ~/loraham-pi-control/config/files/firewall/firewall-apply.sh`.
- Remove the old host-wide USB blacklist if present: `sudo rm -f /etc/modprobe.d/lhpc-usb-radio.conf`; then reboot.

Radios and settings:

- MeshCore's Web UI now starts with the stack (modes chat, chat+repeater) on the radio's one Companion connection: to
  use another client there, or to keep it off, untick it in that radio's MeshCore Settings → Optional components.
- An optional part that is not built is now skipped with a warning and the rest of its stack starts; for MeshCore's
  Web UI run `lhpc build meshcore --yes`.
- The box says "the old [radio] configuration is present and nothing was converted": set up your radio list with
  `lhpc hardware <setup>` (an existing list is kept; a bare `lhpc hardware` only shows it), add your USB sticks on the Hardware page, dismiss the old warning.
- MeshCore keeps its identities: before its first start, move config/secrets/meshcore_identity.key,
  openhop_repeater_identity.key and openhop_repeater_admin.txt to config/secrets/<rid>/.
- The 0.13.x per-band values (`tx_`/`cadmon_`/`cadrssi_`/`hipower_`/`ocp_<band>`) and the stack-wide auto-start
  ticks are no longer read: set them per radio, and re-enter settings and pages.
- Per-band daemon values (`dp_<band>_<PARAM>`) are no longer read: move each by hand to `dp_<PARAM>` in
  `<stack>@<rid>.toml`, or to the radio's row with `lhpc config daemon@<rid> --daemon-param`.
- The 0.13.x daemon RF logs are not compatible and no longer listed: delete them,
  `rm -f ~/loraham-pi-control/logs/rf-daemon-433.log* ~/loraham-pi-control/logs/rf-daemon-868.log*`.
- Grant +20 dBm again with `lhpc hardware --high-power <rid> on` (it is never carried). A POWER you set by hand stays;
  a USB stick that should keep 17 dBm: set it (`lhpc config daemon@<rid> --daemon-param POWER=17`).
- KISS: edits you made in a `loraham_kiss_tnc.conf.example` are no longer read: note them, set POWER in kiss's settings.
- A MeshCore in mode chat+repeater needs a repeater name before the mode is saved again: Settings → Repeater →
  "Repeater node name", or `lhpc config meshcore@<rid> repeater_name <name>`.

Stacks:

- Reticulum on the daemon: its radio values are on the radio's Daemon radio parameters panel (Reticulum's defaults);
  re-enter yours there (the Config page keeps frequency, SF, BW, CR and power for `backend = spi` only).
- Reticulum, on every box: `lhpc config reticulum@<rid> rnode_framing yes` (where `no` was saved; harmless
  elsewhere), then `lhpc update reticulum --source pinned --yes` and `lhpc build reticulum --yes`.
- Go on only when that succeeded on every box. Set the RNode devices on the link to the boxes' frequency,
  bandwidth, spreading factor and coding rate.
- MeshChat starts with Reticulum by default (saved choices stay). If it is not built it is blocked with its printed
  remedy and the stack start fails while the node is up: run the remedy or untick it on Settings.
- Then on every box `lhpc stack start reticulum@<rid>`: `rnstatus` shows the LoRa interface's MTU 508 (255 = still
  bare). Until every box has started, a started box and one not yet started cannot hear each other.
- Every other installed stack whose pin moved (from 0.13.8: daemon, chat, kiss, meshcom, voice; from 0.13.0–0.13.7
  also meshcore), in this order: stop it (`lhpc stack stop <stack>@<rid> --yes`);
- for a source-built daemon: install `libusb-1.0-0-dev`, then once `lhpc install daemon --source <your lane> --yes`
  (adds the Meshstick library clone);
- `lhpc update <stack> --yes`, then for a source-built daemon `lhpc build daemon --yes`, then start it.
- Re-point phone apps and clients of a radio other than r1 to its ports (base + 133 × (n − 1)); restart running GPS
  stacks so their feeds move.
- Scripts: `lhpc stack <verb> <stack> [--band B]` and `lhpc kill <stack>[@<band>]` name the instance now,
  `<stack>@<rid>` (`lhpc hardware` lists the radios).
- A hand-written manifest's post-start step (`tcp_wait`, `tcp_send`) names its host as an IP address: a name is refused.
- A bare `lhpc update <stack>` (and the console's Update) no longer moves a dev or stable source to the pin; to go
  back to the pins run `lhpc update <stack> --source pinned --yes`.
- Latest stable is the latest release (any branch) unless a plain version tag (`v1.2.3`) on the branch comes after it;
  with no release the latest plain tag, else the branch tip. Pre-release (`v3.0-rc1`) and four-part tags are not plain.
- Latest stable sources read "unchecked" until the next `lhpc source-check` reads them on their branch (the console runs
  it in the background).
- If a stack should use a new default, reset that setting: `lhpc config <stack>@<rid> <param> <new default>`, or all
  of its settings with `lhpc config <stack>@<rid> --reset`.
- A stack whose boot restore was skipped (a 0.13.x band record, a disabled or missing radio) is not restored at a
  later boot either: start it by hand.
- No longer read, remove them if you like: `~/loraham-pi-control/profiles/known-working/`,
  `~/loraham-pi-control/state/last-start/` and `~/loraham-pi-control/state/selfupdate-migrate.json`.

Main features

- USB radios: Meshstick and PINE64 adapter (868 MHz), CH341A + RFM98PW stick (433 MHz), added and bound on the
  Hardware page; a USB radios page and a build guide for the 433 MHz stick are in the docs.
- Per radio: the hardware list names each radio; a daemon and every stack run per radio (`<stack>@<rid>`, own
  settings, RF log and ports).
- Two radios on one band each run their own daemon: address one by its radio id (`lhpc stack stop daemon@rN`).
- Radio cards on Home, one per radio: what runs there with its call or node name, its clients,
  "Start a stack on rN"; boxes keep their open/closed choice, the nav line links the Apps page.
- Reticulum reaches the radio through the daemon (any radio, USB too; `backend = spi` keeps the direct driver),
  frames like RNode devices, and MeshChat starts with it and announces the box on the air.
- Stopping a radio's daemon first takes that radio out of the Reticulum node; the confirm names it.
- Stopping the Reticulum node also stops the daemon each connected radio's start brought up, unless another stack
  on that radio still uses it; the confirm names it.
- Radio power per radio: USB radios start at 14 dBm, SPI radios at 17, the PA over-current limit per radio
  (LoRaHAM daemon v1.6.1); a POWER set by hand stays.
- MeshChat's start announce waits 3 s after MeshChat answers, so Reticulum's own announce at registration no
  longer swallows it.
- MeshCore: a frame the daemon holds on a busy channel (about 8 s at SF12) is no longer logged `unconfirmed`
  with a reconnect: the host waits out the daemon's whole channel-busy wait for its result.
- MeshCom bridge: a TX's time limit covers the daemon's channel wait plus the frame's time on air, so a slow
  frame (SF12/BW125) no longer closes the link as a TX timeout.
- SX126x radios at BW 125 kHz: the daemon no longer reads an idle channel as busy, so a managed TX is no longer
  refused with CHANNEL_BUSY (LoRaHAM daemon v1.6.2).
- LoRaHAM daemon v1.7.2 builds on RadioLib 8.0.0 (RadioLib 7 no longer builds it); protocol and settings stay.
- A daemon TX waiting for a free channel no longer cuts off a frame the radio already reports as arriving: every
  box on daemon 0.9.0 or later lost that frame. A frame in its first symbols can still be cut (LoRaHAM daemon v1.7.2).
- A failed GPIO operation in the daemon's log names the lgpio call, the pin and lgpio's error (LoRaHAM daemon v1.7.1).
- SX1262 LoRa: a received frame's RSSI is RadioLib 8's average over the packet, so it differs from 0.13.x.
- SX127x FSK: a frame with a bad CRC is now dropped by the daemon and counted in `rx_drops` (the chip used to discard
  it unseen).
- The frequency register is 1 step lower at SX127x 869.525 MHz (61 Hz) and SX1262 439.9125, 869.4625 and 869.525 MHz
  (0.95 Hz); every other tested frequency is unchanged.
- Upstream pins: LoRaHAM daemon v1.7.2, RadioLib 8.0.0, KISS TNC v0.6.5, libch341 745bd06 (new), MeshCom QEMU b4d3bc0,
  bridge v0.3.2, rns-interface v0.4.1, MeshCom firmware v4.40a.11.22-18, Voice 96c95f1.

Known limitations

- An interactive app's command on the Apps page runs only after its first start from the console (the start writes
  that radio's own config directory).
- A client's stop also stops its radio's daemon when no other client uses it, also a daemon started by hand.
- The Apps page without `?radio=` shows each stack's Settings for one instance: the radio it runs on, else the first
  radio able to run it.

## 0.13.8

- LoRaHAM_Voice: 9c000225f -> 2547c4b80 (2547c4b), used by loraham-voice, loraham-voice-cli
- meshcom-loraham-bridge: 7c86c96aa -> 8500df8bf (v0.2.0), used by meshcom-bridge
- meshcom-qemu-raspi: 647c2b59b -> 722b5e8e5 (722b5e8), used by meshcom-gps-relay, meshcom-qemu
- MeshCom-Firmware: 10203967d -> 4f60051ce (v4.40a.10.28-31-g4f60051c), used by meshcom-firmware
- meshcore-cli: dfcc74ee2 -> 6d9547f5b (v1.6.9), used by meshcore-cli
- openhop-repeater: 85fc14a6b -> 72266e24f (1.1.4-179-g72266e2), used by openhop-repeater-src
- loraham-rns-interface: f0281cc99 -> 015540bd2 (v0.3.1), used by rns-lora-interface

## 0.13.7

Fixed

- Console: on a box with less than 1 GiB of RAM (a Pi Zero 2 W) the console's build and test jobs run one at a
  time instead of all at once, so the console keeps answering during a build.
- Reticulum docs: a build whose node or client no longer runs the node's wheel fails at the step after its final
  pip install (the node has later non-pip steps), as the page now says.

## 0.13.6

Fixed

- Reticulum: nomadnet, lxmd and Sideband install and keep the node's RNS (its wheel, no clone), so a console Build no
  longer exhausts a 512 MB box, and a newer RNS from PyPI no longer replaces it.

## 0.13.5

- MeshCom-Firmware: 05b842a28 -> 10203967d (v4.40a.spserver-24-g10203967), used by meshcom-firmware

## 0.13.4

Fixed

- Reticulum: a console Build of nomadnet, lxmd and Sideband no longer fails with "Failed building wheel
  for rns"; each installs RNS from its own clone of the pinned checkout.

## 0.13.3

Fixed

- Wi-Fi access point: an `lhpc-ap` profile without the firewall's AP rules (clients got no address) is named
  by doctor, `lhpc firewall` and the Network panel; Back to AP mode saves the rules and waits for their apply.
- MeshCore repeater: after a reboot it is restored again (and starts again); a record of the earlier boot
  no longer reads as an unverified stop.
- Boot restore: a stack it could not start names the reason (`lhpc autostart`, the run's summary) instead
  of only "run truncated".

## 0.13.2

- meshcom-qemu-raspi: 4369e529f -> 647c2b59b (647c2b5), used by meshcom-gps-relay, meshcom-qemu
- MeshCom-Firmware: f2b3a3496 -> 05b842a28 (v4.40a.hbserver-12-g05b842a2), used by meshcom-firmware
- openhop-core: bef702148 -> 141d94492 (v1.0.10-457-g141d944), used by meshcore-node

## 0.13.1

Fixed

- Demo page: the stack pages answered 500 since 0.12.10 (the browser cannot start the thread pool a status
  snapshot uses); the demo now runs those probes one after another.

## 0.13.0

Changed

- The web, nginx and boot-restore systemd units change, and the MeshCore dashboard's managed routes move to the
  nginx proxy: after this update run, in this order, `lhpc self-update --repair-integration` (the units; until then
  boot restore runs on the old units and `lhpc self-update --apply` is refused), then `lhpc webserver apply` (the
  proxy rules; until then the dashboard's settings tabs answer 404 as before the update).
- Going back to 0.12.0 or older afterwards restores at boot only after that release's repair.
- MeshCore repeater: openHop keeps its own settings (guide docs/openhop-on-lhpc.md), moved at the first start (0.12 no
  longer finds them); routes LHPC owns answer "Managed by LoRaHAM Pi Control"; the repeater also gets the GPS position.
- Updating from 0.12.10 or older re-downloads meshtasticd and installs the Meshtastic web client (its own component
  since 0.12.11); if meshtastic then shows "not built", run `lhpc install meshtastic --source binary` once.
- `tools/check_houserules.py` reads a repository's own `.houserules.toml` (its test layout, changelog and budget
  file), so the other own repositories can run it.

Fixed

- `lhpc uninstall` and `lhpc clean` no longer stall 15 s and drop the mesh password setting while recovering an
  interrupted MeshCom binary install.
- A stack stop no longer reports a failure when its GPS feed waits on a gpsd without a fix or an unreachable gpsd: the
  feed now exits at once on the stop signal.
- MeshCore: the Companion (TCP 5000, no authentication) bound every interface for a loopback allow-list other than
  `127.0.0.1` (`127.0.0.1/32`, `127.0.0.0/8`); it now binds loopback for each, and an unreadable allow-list refuses.
- Firewall: `meshcore_allow = 0.0.0.0/0` (everyone) got no row, so the default-drop firewall dropped the Companion for
  everyone while the dashboard showed it public; it is now one unrestricted accept, as for `kiss_bind`.
- Binary channel: the "newer binary" line followed the index's list order (another platform's binary or an earlier one
  listed first showed it); it now shows only when another LHPC's binary for this box was published later.
- The GPS Monitor's socket (`monitor.sock`) appears only once it accepts connections, as the position feed's does.
- The meshcore-cli build also byte-compiles its installed dependencies, so one that does not parse on this Python
  fails the build (meshcore 2.3.16 on Python 3.11 installed and failed only at first run).
- Kernel chip selects: a binary or image-installed daemon at its pinned release was refused as predating them; it
  starts now. A build whose history cannot be checked (a shallow `dev` clone) is refused as such.
- Meshtastic on an Uputronics dual board with crossed modules (`uputronics-x`) used the 433 module's CS and IRQ for
  868; its pin defaults now follow the hardware setup.
- A start of a running SPI stack after config.txt changed the chip-select mode (no reboot yet) answered only
  "already running"; it now warns that the next start is refused until a reboot.

## 0.12.11

- openhop-core: 6e6dcf65f -> bef702148 (v1.0.10-449-gbef7021), used by meshcore-node
- meshcore-cli: a43041fff -> dfcc74ee2 (v1.6.6), used by meshcore-cli
- openhop-repeater: 9c958e311 -> 85fc14a6b (1.1.4-171-g85fc14a), used by openhop-repeater-src

Changed

- Web console: the access log records each client-certificate login with the certificate's name, one line per
  full TLS handshake (it logged failures only).
- Configured trusted signers are enforced: with `[provenance].trusted_signers` set, a source install or update
  whose pin carries no trusted signature is refused (it was installed with a `signature-unavailable` label).
- Install and self-update take LHPC's Python dependencies only from `requirements.lock`, every file hash-checked
  (`--require-hashes`); the README's manual install does the same.
- `lhpc doctor` names the SPI chip-select mode (config.txt, running kernel), the refusal SPI stacks get while the two
  disagree, and for each installed daemon and Reticulum node whether its build supports kernel chip selects.
- The binary channel installs the newest binary published for this LHPC, also after a newer LHPC has published its
  own (the plan then names `lhpc self-update --apply`); the binaries are listed in `index-v3.json`.
- MeshCore repeater modes: the host's radio marker is `external` (was `loraham`); no change with the pinned openHop.
- The Meshtastic web client is its own component: Known working, Latest stable or Development, switched without
  touching meshtasticd (`lhpc update meshtastic-web --source …`).
- Graywolf: `lhpc update graywolf --source stable` installs the latest upstream release (`--upstream` still works);
  a bare update is the pinned release (`--source binary`); `pinned`/`dev` are refused.

Fixed

- The MeshCom runner pin → 4369e529f: on a Raspberry Pi Zero 2 W, 0.12.10 could not provision a fresh MeshCom node
  (the firmware rebooted mid-list; provisioned nodes were not affected); the runner now waits for each command's echo.
- Adopting a local checkout keeps its local branches named `build`, `node_modules` or `__pycache__`; they were
  dropped from the new source's `.git` as if they were build artifacts.
- MeshCore: a restart can no longer leave plugins blocked until a reboot: the node's stop waits up to 2 s for the
  plugin manager's own shutdown before it signals it again.
- Web console: with a stack web UI on plain http, the https listeners send HSTS `max-age=0`, which prevents new HSTS
  lockouts and clears an already-cached policy on the next HTTPS visit (all-https boxes keep HSTS, stack UIs too).
- Web console: a revoked certificate's leftover `.p12` is no longer handed out, by the download or
  `lhpc webserver cert export`.
- Web console: a form or request the browser marks as sent from another site or from another port of the
  box (a stack's web UI) is refused even with a valid token.
- Web console: while the console runs, the client-CA CRL is renewed a week before it expires, so remote client
  certificates are no longer refused for up to five minutes every 30 days while it waited for the expiry.
- The one-time .p12 passphrase no longer travels in the session cookie; a console restart before the page loads
  loses it (issue the bundle again).
- The MeshCore position feed's socket appears only once it accepts connections; a client could find it and be refused.
- GPS Monitor: a receiver that reports no satellites waits for a satellite list once per 30 s, not on every
  read, so its polls are no longer slowed by up to 6 s each.

Removed

- `--accept-pin-mismatch` and the console's "install anyway" checkbox: a binary is installed only when it was built
  for this LHPC's pins; an acceptance recorded by an earlier version is still shown while it is in force.

## 0.12.10

Changed

- MeshCom runs the stock firmware under QEMU (meshcom-qemu-raspi c2335d12f -> 8692acd69, MeshCom-Firmware
  e1e2acea6 -> f2b3a3496): the overlay adds files only and no longer patches the firmware.
- Kernel chip selects (`bootstrap-deps.sh --spi-mode hardware-cs`, then a reboot) serialise the SPI bus for the daemon,
  Reticulum and meshtastic; a box whose boot file and running kernel disagree refuses SPI stacks until it is rebooted.
- The dashboard checks for changes made elsewhere every 10 s (was 4 s; still 2 s while a start is pending), and log
  pages fetch new lines every 5 s (was 2 s).
- The Apps page loads faster: a closed stack's settings are prepared only when the stack is opened; the page itself
  is unchanged.
- The console reuses a source's git status for up to 30 s while its git metadata and the directories of its
  tracked files are unchanged, so pages load faster; a hand edit of an existing file can take up to 30 s to show.
- When reuse does not apply, the console probes sources in parallel, up to four at a time.

Fixed

- A refused socket-mode start of the console (no Waitress) no longer leaves its watchdog threads running, and
  writes nothing.
- Adopting a local checkout while a git command runs in it no longer copies that command's lock into the new
  source, where git then refused to run.
- Auto-install of MeshCom from its published binary moves a clean MeshCom run-script checkout to its pin itself
  when an earlier install left it at another one, instead of asking for a source build.
- MeshCore: LHPC's own transmit limit is gone, which delayed repeats by up to 27 s; in the repeater modes openHop's
  budget at the configured percentage is the limit, and the chat mode has none unless client-repeat is on.
- An `lhpc` command stopped with Ctrl-C prints one line naming `lhpc status` instead of a Python traceback (exit
  status 130, as before).
- The GPS sky view no longer alternates with "no satellites reported" when gpsd reports the satellites only
  every few seconds: a read waits up to 6 s for the next list, and the console keeps the last one for up to 30 s.
- MeshCore repeater dashboard: a restart no longer signs everyone out; the login-signing secret is kept in
  `config/secrets/` and is part of `lhpc secrets backup`.
- MeshCore repeater dashboard: the radio presets list loads (it reported "Presets file not found"); radio settings
  are still changed in LHPC's Settings.
- Graywolf's update check now says why GitHub could not be reached: curl's exit code and the end of its message,
  in the result and in the status it keeps.
- Reading a stack's status (console pages, `lhpc status`) no longer takes git's index lock or rewrites the git
  index in the stack's source checkout.
- The dashboard's and the log pages' background refresh no longer runs git for every installed source; what they
  show is unchanged.

## 0.12.9

Fixed

- `lhpc update <stack>` now also updates the stack's installed optional components (e.g. meshcore-cli, nomadnet,
  lxmd, sideband) whose pins moved; like a required one, a running one makes the update refuse until it is stopped.

## 0.12.8

Fixed

- The controller now waits up to 2 s for a just-started component's process identity to become complete, reducing
  the chance of leaving it running unowned on a loaded box.
- The release check no longer reads a program that exited as a stalled one (and retries it); an exit is reported as
  the stack's failure.

## 0.12.7

- meshcom-qemu-raspi: 3c30c07e4 -> c2335d12f (c2335d1), used by meshcom-gps-relay, meshcom-qemu
- MeshCom-Firmware: 62095658c -> e1e2acea6 (v4.40a), used by meshcom-firmware
- openhop-core: cedb26b4b -> 6e6dcf65f (v1.0.10-441-g6e6dcf6), used by meshcore-node
- meshcore-cli: d4eac61bd -> a43041fff (v1.6.5), used by meshcore-cli
- openhop-repeater: b846c7912 -> 9c958e311 (1.1.4-151-g9c958e3), used by openhop-repeater-src
- reticulum: d5962d14e -> e40191b3d (1.5.5-1-ge40191b3), used by rns
- nomadnet: cfe23af68 -> b2f852c9e (1.4.4), used by nomadnet
- lxmf: e52016c20 -> c3ff2d6dc (1.2.0), used by lxmd
- sideband: 1402bb6a4 -> ef572b58e (2.2.0), used by sideband
- extra.graywolf: 0.14.13 -> 0.14.14 (0.14.14)

## 0.12.6

Fixed

- The test lab's checks of a spawned helper wait until the helper's command line is visible, so they no longer
  fail on a slow runner.

## 0.12.5

Fixed

- The release check's interactive start test retries a stalled third-party UI once and keeps the first attempt's
  stack.
- A GPS monitor test no longer fails when the time contains its test latitude.

## 0.12.4

Fixed

- After a binary install, the console's task banner says "Next: Start." instead of "Next: Build.".

## 0.12.3

Changed

- The dashboard's note about missing GUI-only dependencies says this is expected on a headless box (Lite image,
  no desktop).

Fixed

- A console update request while the console is up to date (a page loaded before the last check) no longer shows
  the "Update & restart now" confirm; it returns to the panel with "Already up to date".

## 0.12.2

Upgrade note — boxes with the firewall installed: This release changes the firewall helper: after the update the
firewall shows *Update required* until it is re-applied (`lhpc firewall --script`, then the printed `sudo bash
…/firewall-apply.sh`, `sudo systemctl start lhpc-firewall-check.service`, `lhpc webserver apply`; or the
dashboard's re-apply). Until then the old helper keeps protecting the box.

Changed

- `lhpc stack start <stack> --yes` on a band the daemon holds for another stack stops that stack and the daemon on
  that band only; it no longer stops the whole daemon, so clients on the other band keep running. `lhpc stack
  stop daemon` takes `--band`.
- After a power cut or crash during a self-update, boot restore clears the dead helper's leftover record itself
  (recording the update as interrupted) instead of refusing at every boot.
- The release check blames a stack for an interactive program only when it exited or drew a traceback or an
  exception line, not when it is still starting at the deadline; its failure shows the program's logs.

Fixed

- A stack stopped in the console stays stopped after a reboot (a Stop with the stack's band no longer skipped the
  operator's stop intent).
- `lhpc stack start` on a running Meshtastic whose GPS feed has no position source (`auto`) finds it already
  running instead of refusing.
- The console's start and restart banner shows the shared-SPI warning (the daemon on 433 MHz beside Meshtastic
  on 868 MHz), as the CLI does.
- The firewall no longer reports NetworkManager's access-point table (`nm-shared-<iface>`) as foreign: a table
  whose base chains are all forward chains, or postrouting NAT chains that only rewrite addresses, cannot drop the
  box's own traffic.

## 0.12.1

Changed

- Boot restore, `lhpc status`, `lhpc doctor` and uninstall accept the systemd units the next release will ship
  (*compatible*): boot restore runs on them, and status and doctor name `lhpc self-update --repair-integration`,
  which rewrites this version's. No installed unit changes in this release. Going back from a later release that
  changes units to 0.12.0 or older (also skipping 0.12.1) restores at boot only after that older release's
  `lhpc self-update --repair-integration`.
- The MeshCore CLI's pinned dependencies move to meshcore 2.3.15, which meshcore-cli v1.6.5 needs; v1.6.4 installs
  with them as well.
- The slow-target release check carries the last Zero 2 W measurement of an operation however old it is, and a
  moved pin whose build comes near the budget no longer asks for a new one; every limit still holds twice
  anything measured.

Fixed

- `lhpc self-update` asks to re-apply the firewall only when the installed firewall helper is not the new
  version's — the same check the dashboard's notice makes. Before, it asked whenever the update changed the
  helper, also when the installed one already was the new build.

## 0.12.0

Upgrade note — boxes with the firewall installed: this release changes the firewall helper, so the dashboard
reads *Update required* after the update; run `sudo bash <runtime root>/config/files/firewall/firewall-apply.sh`
(and `lhpc webserver apply` if remote access is configured) before a reboot.

New

- An update (`lhpc update`, `lhpc self-update --apply`, or the console) ends converged; unchanged, with the
  cause and the fix; or in a named state `lhpc status` shows with the one command that resolves it; or
  *recovery-required* where lhpc cannot prove what it finds is its own or cannot record what it did
  ([operations](docs/operations.md#what-happens-when-an-update-fails) lists them).
- An update builds the stack again when its new sources need it.
- `lhpc stack start` on a band another running stack holds asks, as the console does, whether to stop it; `--yes`
  stops the holders without asking (also in a script); with no terminal and no `--yes` it refuses, naming both.
- Boot restore prepares chat as `lhpc stack start chat` does, instead of skipping it.
- The console's housekeeping records each task's last success and last failure: `lhpc doctor` lists every task
  with its time, and the dashboard shows a task whose last run failed until a later run succeeds.
- Every release is installed, built and self-updated on a test box throttled to a Pi Zero 2 W before it ships.

Changed

- A build locks every source it builds from and records their revisions. MeshChat, the MeshCore web UI and CLI,
  NomadNet, the LXMF router, Meshtastic and the MeshCom QEMU node then read *not built* until one `lhpc build`
  of their stack (built from source; on the binary channel nothing changes).
- The console's Build on a single component builds that component, as `lhpc build <component>` does.
- A refusal `lhpc update`, `lhpc build`, `lhpc self-update` and the binary channel return outright names what to
  do (a command, or a *nothing to run here* line), as do the named `lhpc install` refusals (a shared source's
  remotes, stacks sharing a checkout, a journal or set-aside failure); a suggested retry repeats the `--band` or
  `--source` you gave.
- A failed stack start stops again what it started and names anything left running.
- A restart of chat counts the manual start of its terminal program as success, as its start does.
- `lhpc status`: a stack whose main process died while its helpers run reads *failed*, no longer *degraded*.
- Starting the daemon on 433 MHz while Meshtastic runs on 868 MHz, or the reverse, shows a warning: avoid
  transmitting on both at once.

Fixed

- After Ctrl-C, a full disk or an I/O error during a source install or update, or a self-update, the next command
  of that kind cleans up what was left; what lhpc cannot prove as its own is kept and named.
- An update keeps the old source tree (*prior-in-use*, the process named) while another process can still
  write into it — a process lhpc can inspect (an open file, a working directory or root inside it, a shared
  writable mapping), or any process with a file in the tree open for writing or mapped writable when that
  file is checked (a read lease is refused then, regardless of /proc readability; a writer that opens a
  file after its check is a later writer, as one after the check returns) — instead of deleting what that
  process writes later. A
  process whose working directory, root or an open directory descriptor is inside the old tree, with no
  file open there, is not seen when lhpc cannot inspect it (an open directory lets it create files), nor
  is a superuser process: move the old tree out by hand if such a process exists.
- A checkout whose `.git` cannot be checked (update, uninstall) or is a dangling or looping symlink (update,
  uninstall, binary install, switch to the source channel, auto-install update) is treated as changed, no longer
  as clean.
- Refuses now, with nothing changed: a self-update that cannot record its firewall follow-up; a firewall apply or
  check while an interrupted change cannot be read.
- `lhpc self-update` no longer says "Up to date." while the venv is behind a checkout with a new version number.
- A disk or permission error on a file lhpc must not lose no longer reads as "the file is gone".
- A failed console build no longer stays shown after a later successful `lhpc build` of that component; one
  whose stop could not be verified still does.

## 0.11.11

Upgrade note — boxes with the firewall installed: this release changes the firewall helper again, so the dashboard
reads *Update required* after the update; run `sudo bash <runtime root>/config/files/firewall/firewall-apply.sh`
(and `lhpc webserver apply` if remote access is configured) before a reboot. From this release on, the console,
`lhpc doctor` and `lhpc firewall` say so themselves before the reboot. A secret named with `@file:` (the MeshCom
HMAC password) must be a regular file of at most 64 KiB, not a symlink; anything else stops the start or build.

Changed

- A build on a slow Pi is no longer killed while it still compiles: a step stops only after 10 minutes with no
  CPU, output or disk/network activity, or by a 24-hour runaway guard.
- The MeshCore CLI's dependencies are pinned; after the update it reads *not built* until one
  `lhpc build meshcore-cli --yes`.
- `lhpc update <component>` without `--source` picks the same channel as the console.
- An operator or admin override of LHPC's systemd units marks them *overridden* (a drop-in the distribution ships
  for every service, under `/usr/lib` or `/usr/share`, does not count); one-click update and boot restore stay
  off until it is removed.
- A restart that the firewall gate, an ambiguous saved value, a running conflicting stack, the GPS check or the
  radio mode would refuse is refused before anything is stopped; the running stack stays up.
- `signature-verified` now means the signature covers the pinned commit.
- Refuses now: an update while a checkout holds a Git repository of yours (naming the folder); a per-band *Reset
  to defaults* while the shared settings file is broken or GPS is in use.
- Boot restore starts nothing while the folder of operator stop notes cannot be read; the evidence is kept for
  the next boot.

Fixed

- A source update interrupted by a crash or power loss right after one of its renames is finished by recovery,
  one interrupted after the old source was archived no longer leaves the archived copy behind, and a partial
  download of an interrupted install or update is removed by the next source operation.
- Firewall: after an `sshd` `ListenAddress` change, SSH stays reachable on every address sshd still listens on
  until sshd is restarted; a KISS TNC or MeshCom bridge bound to `::` is blocked for IPv4 too when it is not
  ticked for direct access.
- A damaged client-certificate list is no longer replaced by an empty one; `tls-renew` on a full disk no longer
  leaves a new key beside the old certificate.
- A Meshtastic Reset or Busy pin reaches the generated `meshtasticd.yaml`, and a Reticulum value with `"` or `\`
  reaches `reticulum.conf` unchanged.
- A setting the daemon refuses is shown as failed with its reason; "Apply live" is refused on a band another
  running stack uses, and hardware "Detect" while Meshtastic or Reticulum drives that radio.
- `bootstrap-deps.sh` no longer breaks a `config.txt` that does not end in a newline.

## 0.11.10

Upgrade note — boxes with the firewall installed and remote access configured: this release changes the firewall
helper, so the dashboard reads *Update required*; run
`sudo bash <runtime root>/config/files/firewall/firewall-apply.sh` and `lhpc webserver apply` after the update,
before a reboot — otherwise the boot gate keeps the console loopback-only (fail-closed) until you do.

36 small defects found by a full code review of 0.11.9, each with a regression test. The ones an operator could meet:

- Settings "Reset to defaults" no longer turns HMAC authentication off: the HMAC-managed `password_file` is kept
  (it was cleared with the other run parameters, without the disable confirmation).
- `install.sh`: a failed install no longer removes `config/`, `state/` or `backups/` that existed before the
  install (the rollback snapshot compared newline-separated names against space-separated ones); units written
  before a render failure are now rolled back too.
- A per-band daemon stop keeps the restart-required marker and the known-working candidate of the other band.
- `lhpc poststart` and the `meshtastic` reconverge give a typed "busy" refusal under lock contention instead of a
  traceback; a bare web "Update" keeps the stack's installed channel instead of switching it to the binary.
- The TX test of a client whose band is not served is refused instead of running on another served band.
- `lhpc webserver start-service` loads the new config into an already running nginx and reports success only
  when the listener comes up; the firewall gate no longer refuses "console back to local-only" on an AP-managed
  box; `uninstall --prep` sees a persisted HMAC "unsafe" phase.
- Daemon integer SETs are ASCII decimal only and sent in canonical form; a failed launcher write settles the
  web job's reserved attempt; a failed secondary web job releases its admission.
- No more 500 page or traceback on bad input: non-numeric console/proxy ports and a bad certificate label in
  `cert export` are typed refusals; a terminal job marker with a non-string `finished_at` is rejected; a non-UTF-8
  unit file reads as unreadable; a malformed config journal target blocks recovery; non-scalar RF-log fields read
  as blank.
- Leftovers removed on failure: the firewall atomic writes' temp files, a marker leaf after a failed write,
  the atomic-rename probe dirs; a failed binary extraction (tar or containment error) unwinds its transaction; a
  failed source set-aside mid-switch undoes the checkouts it adopted; the migration record survives a git
  failure after HEAD moved.
- `clean` also removes the `.prev.log` halves and the web start/restart logs.
- Honest reporting: a failed-apply restore that did not succeed says so in the receipt; the status rollup
  reads degraded when a not-installed main has sidecars up; Graywolf upstream update refuses an unknown
  installed version; gpsd "unreachable" is not overwritten with "closed"; the next gpsd address is tried when a
  socket cannot be created; bridge NMEA coordinates are validated as the Monitor's; a demo restart of an
  optional component is refused like start/stop; a failed packaged-service disable in `bootstrap-deps.sh` goes
  to the final verdict instead of aborting.
- An edit made to a file inside the archived `.prev` copy while an update or its recovery removes it is no longer
  lost: the copy is moved aside, checked again and deleted only if still unchanged, otherwise put back and kept.
- An update interrupted after the old source was archived, and completed by the next source operation, no longer
  leaves the archived copy behind; before, every later update of that source failed with "activation failed —
  active source untouched" until the `.prev` folder was removed by hand.
- The dashboard no longer offers a band-switchable stack (Graywolf, KISS, Reticulum, …) in the "Start a stack" list
  of its other band while it runs; that start was always refused.

## 0.11.9

- Docs: one place per fact; shorter; verified against the code.
- Tests: the house rules kept for everything since the last audit; every lane separated cleanly
  (needs_git_checkout, short socket paths, named decoder skips).

## 0.11.8

- After "Update & restart now" the console shows its "Restarting" page before it stops; before, a fast restart
  could stop it first and the browser got the proxy's "Not responding" page instead (the update itself was not
  affected). Effective from the next update after this version: the page comes from the console being updated.
- The controller's lock folders under the runtime root and its lock files are created 0700 and 0600
  whatever the caller's umask; under a strict umask (0277) on an empty runtime root they came out
  0500/0400 and the next command failed with a permission error. A lock the secrets commands cannot
  open (an unwritable lock folder or lock file) is now named as such, instead of "Another operation
  holds the controller's locks" or a traceback.

## 0.11.7

- `lhpc secrets backup` writes one plain file (0600, in clear) with the box's certificates, secrets and stack
  identities; `lhpc secrets restore` checks it, prints what it would overwrite, and applies it with `--yes` (nothing
  exists yet) or `--overwrite`, the console stopped; `--only pki` shares the two certificate authorities with another
  box. The console's LHPC row shows both commands. The bundles' one-time passphrases are not in the file.
- A lagging library or firmware image no longer blocks a start; services still do (the maintainer's decision
  after 0.11.5). The daemon's RadioLib and MeshCom's firmware still read "behind" in the update status and still
  stop an install at the pin check.
- Moving the console or a stack proxy between "this box only" and the network no longer leaves six false error
  lines in nginx's error log (five `bind() … failed (98: Address already in use)`, one `still could not bind()`)
  when nginx runs, holds that listener and the last applied state shows it as ours on the same port: `apply` then
  restarts nginx for that change without trying a reload first. Otherwise it reloads first, as before.

## 0.11.6

- The console's pass tries to cut long-lived logs above an 8 MiB trigger (at most the last 1 MiB, from just after its
  first newline, is kept in `<name>.prev.log`): the run logs (also at a start), the controller's four unit logs and
  nginx's two; it also tries the Meshtastic trace's 5 MB roll. The pruner no longer deletes a controller log.
  See docs/maintenance.md, "Run-log cap".
- The certificate end-date marks start at exactly 60 days (client certificates) and 30 days (the server
  certificate) before the end; before, a certificate with exactly that much time left was still shown as fine.

## 0.11.5

- The demo's install route works again: its `spawn_web_job` takes `accept_pin_mismatch`, as the real service does.
- The console's server certificate is issued for at most 825 days as Apple counts them (Apple requires 825 days
  or fewer); one in the fixed provisional window (a PKI made without a verified clock and not yet normalised) is
  not capped (over the cap while it is provisional). Its end date shows in the console, `lhpc webserver status`
  and `lhpc doctor` (an expired one makes doctor non-OK), and active client certificates are marked from 60 days
  before they expire. Upgrading does not replace an existing 826-day certificate; to replace it by hand:
  `lhpc webserver tls-renew`, then `lhpc webserver apply`.
- While the PKI is still marked provisional, the server certificate's replacement (`lhpc webserver expose`,
  the Settings Apply) and the reissue when the box joins a WLAN are dated from the clock once it is verified,
  as `webserver init` does; before, they kept the fixed provisional window until the console's normalisation
  ran. Only under an unverified clock do they still take that window.
- `--accept-pin-mismatch` (0.11.4), corrected: a start now checks every component the installed binary covers
  (the daemon's also carries RadioLib), so a library whose pin moved past an accepted pair blocks the start
  like the daemon itself; a console consent whose mismatch has gone (the published binary now matches the
  pins) is refused with "review the install again" instead of installing; `lhpc install … --check` keeps the
  flag. The warning's tooltip says it clears when the pins match, and the stale-consent text says the binary
  or LHPC's pins changed.

## 0.11.4

- A binary install or update refused by the pin check can be accepted once, knowingly:
  `--accept-pin-mismatch` on `lhpc install --source binary` and `lhpc update`, and a checkbox on the console's
  refusal page. The acceptance covers exactly the pairs shown and is honoured at starts and boot restore while it
  still matches; status, doctor and the console show it until LHPC catches up. A lag in a component whose run
  scripts come from LHPC's own checkout (MeshCom's emulator) cannot be accepted, and auto-install does not accept;
  its refused row names the manual command.

## 0.11.3

- MeshCore: LHPC no longer redacts the repeater's login log lines; upstream logs them (openhop-dev/openhop_core#156).
- Adopting a local source retries the `.git` copy up to seven times within about 6 s while git is repacking
  the checkout (it retried once before); a longer repack still fails the adoption, with the active source untouched.
- The hidden unit commands (`self-update --run-service`, `webserver --run-restart-service`,
  `webserver --firewall-boot-gate`, `autostart --run-service`) are refused when the systemd invocation marker
  (`INVOCATION_ID`) is absent, e.g. when run by hand in a shell; the refusal names the command to use instead.
- A disk-space warning (bytes and inodes): `lhpc doctor` (critical makes it non-OK), `lhpc status`, a notice
  on every console page and one log line per change.
- MeshCore: saving a repeater mode without a saved repeater name says where to save the name (Settings → Repeater, or
  `lhpc config meshcore repeater_name <name>`); the Mode form on the stack says so before the button is pressed.
- On the CLI, confirming a stack (`lhpc known-working <stack>`) names each source as "<commit> (selector <selector>)"
  and adds "; the manifest pin" when the commit is the manifest pin, so a `dev`-selected checkout at the pin no longer
  reads as "runs dev".
- `lhpc webserver verify` also checks that the server certificate was issued by this box's own server CA
  (`server_chain`); a foreign leaf fails with the reason and "run `lhpc webserver tls-renew`, then `lhpc webserver
  apply`". The check reports only; it blocks no apply, update or start.
- Remote exposure no longer replaces the installed server certificate silently. When the certificate does not name
  this host's LAN address, `lhpc webserver expose` shows old and new names and asks (off a terminal it writes
  nothing unless `--replace-certificate` is given), and the console's Settings Apply shows the replacement and
  saves nothing until it is applied again. A certificate that already names the address is left untouched; a
  replacement keeps the server key; an unreadable certificate or key is never replaced. A WLAN join reissues
  only when the certificate lacks one of the join's names, and its outcome names old and new.
- Boot restore brings back an optional service that was started on its own before the reboot (the MeshCore web UI,
  the KISS serial bridge, lxmd, MeshChat, Sideband): it is started after its stack, and only when the stack started.
  A part that fails does not fail the stack; the restore's log (`logs/lhpc-boot-restore.log`, web: Controller logs →
  boot-restore) names it with its reason.
- The console's RF confirmation for a transmitting auto-install run starts one run: the same confirmation sent again
  (an old copy of the session cookie, or two requests at once) is refused ("already used") while it is among the last
  256 confirmations used, and a confirmation made before the console restarted is refused too; the operator confirms
  again.
- Meshtastic: the start sets the node identity last (fixed position, region, GPS mode, then the owner name), so no
  later LHPC setting can cut the node-info that the owner push sends.

## 0.11.2

- meshcom-qemu-raspi: b99e6ee33 -> 3c30c07e4 (3c30c07), used by meshcom-gps-relay, meshcom-qemu
- MeshCom-Firmware: ad36784f8 -> 62095658c (v4.35v), used by meshcom-firmware

## 0.11.1

- reticulum: 8a7ad40d6 -> d5962d14e (1.5.2-91-gd5962d14), used by rns
- nomadnet: ad1030156 -> cfe23af68 (1.2.0-123-gcfe23af), used by nomadnet
- lxmf: 795fdaa2b -> e52016c20 (1.1.0-12-ge52016c), used by lxmd

## 0.11.0

**Upgrading with MeshCom from the binary (the default):** it does not start until updated (a new
MeshCom build): stop it (`lhpc stack stop meshcom --yes`), run `lhpc update meshcom --yes`, then
`lhpc stack start meshcom --yes`. The node gets its own node ID at that first start (below).

- Security: the MeshCore repeater no longer writes the decrypted over-the-air login (its admin or guest password) to
  a log. Versions 0.2.8 to 0.10.0 wrote it to logs/start-meshcore-node*.log, the console's Logs page and the repeater
  dashboard's log page; the update redacts existing lines at the node's next start. Change a password that was
  logged (docs/stacks/meshcore.md).
- `lhpc webserver cert revoke` and `reissue` reload the proxy, so new connections with a revoked certificate are
  refused; a failed reload is an error that says what to do.
- MeshCom: each node gets its own random node ID (peers see the same callsign with a new ID once). Behaviour change:
  every emulated node's ID changes once, at its first start after the update.
- Chat receives on 433.775 by default, the channel it transmits on (was 433.900): two chat boxes, a
  Graywolf station and stock ESP32 trackers now hear each other. The split is one setting away:
  `lhpc config chat rx_freq 433.900`.
- Behaviour change: `lhpc clean <stack> --purge` is a full wipe. It now also removes the stack's
  saved state (Graywolf's database, Meshtastic's node data, MeshCore's and Reticulum's stores), its
  node identities and keys, and its generated config files. A reinstall is a new node; peers must
  forget the old one. `lhpc clean meshcore --purge` now removes the MeshCore repeater plugins too
  (they used to survive it). `uninstall` keeps all of it; chat's message log survives a purge.
- `lhpc clean --purge` also removes the stack's post-start launchers and results in `state/post/`.
- Voice terminal client: with two or more listed audio devices (capture-capable or unrestricted PCMs,
  the first 16), the devices set with `lhpc config voice` are used without a prompt when both are
  listed; otherwise it asks, and Enter now takes the offered default (a single listed device is used
  as before; with none the saved names are kept). Audio device names of 63 or more characters no
  longer run past the device list (LoRaHAM_Voice 9c00022). On an installed box:
  `lhpc update voice --yes`, then `lhpc build voice --yes`.
- `lhpc doctor` shows whether the clock is verified for certificates, why not, and advice that holds for every
  reason.
- A self-update whose clean-up of untracked files failed still syncs the venv and refreshes the units; the one-click
  update no longer asks for a console restart it does itself.
- Start and boot restore name the daemon's real failure (e.g. a binary behind the manifest, or a daemon that is not
  installed).
- `lhpc hmac enable|renew|disable meshcom` on a binary install refuses before the preview, not only with `--yes`.
- Auto-install: the "All" version select no longer shows "Development" as chosen; it sets every row that offers the
  chosen version, and "Each stack's default" puts them back.
- `lhpc install --source <selector>` over an installed source from another selector says so and names
  `lhpc update <stack> --source <selector> --yes`.
- A binary install refused by the pin check names `lhpc self-update --apply` first, the source build second; so does
  the auto-install page's blocked row.
- Docs: a reflashed Meshtastic node has a new key on the same node number; a peer that stored the old key must
  remove the node before direct messages work again.
- Docs: the test matrix records host tests of binary stacks as skipped, lists the voice terminal variant only where
  the GTK app cannot run, and names which callsign row a refused licensed start marks.
- Docs: Meshtastic's node-info at start: sent when the firmware counts the re-applied owner as a change, then its
  own check about 30 s later; a later "Skip send NodeInfo" line is the 10-minute throttle and can mean it already
  went out.
- Docs: a failed reload's retry is scheduled normally, and the command says when it could not be.
- Docs: a minor release keeps one commit per feature under its release commit, which is not amended;
  the live-test record follows in the first docs commit after the tag.

## 0.10.0

**Upgrading, daemon from the binary (the default):** stop it (`lhpc stack stop daemon --yes`), run
`lhpc update daemon --yes`, restart your stacks — daemon-backed stacks need daemon 1.2.0.
**Upgrading with MeshCom:** it does not start until updated (QEMU 9.2.2): stop it
(`lhpc stack stop meshcom --yes`), run `lhpc update meshcom --yes`, then
`lhpc stack start meshcom --yes`.
**Upgrading with MeshCore:** it is *not built* and neither starts nor restores at boot: run
`lhpc stack stop meshcore --yes`, `lhpc update meshcore --yes`, `lhpc build meshcore --yes`, then
`lhpc stack start meshcore --yes`.

- +20 dBm on SX127x, per band, off by default: `lhpc hardware --high-power <band> on|off` or the
  daemon's Hardware settings, from the band's next daemon start (LoRaHAM daemon 1.2.0). Nothing
  enforces the datasheet's limits (duty cycle ≤ 1 %, VSWR ≤ 3:1); warranty void if disregarded. On the
  LoRaHAM 433 RFM98PW, do not use sustained +20 dBm: this setting has not been validated for the
  module's external PA. Radiated power at +20 dBm is still to be measured.
- Meshtastic transmits at 17 dBm at most by default (a lower setting on the node is kept);
  `lhpc config meshtastic max_power 20` raises the cap.
- MeshCom keeps its node settings and message counter across updates and rebuilds (`lhpc clean meshcom
  --purge` resets them); firmware from `makrohard/MeshCom-Firmware` `lhpc-speed` and QEMU 9.2.2 with
  the flash-cache patch until upstream ships them.
- MeshCore: the repeater's new admin password has 15 characters, so a MeshCore client can log in over
  the air; openhop-repeater dev b846c79.
- Reticulum 1.5.4; lxmd, nomadnet and Sideband run the node's RNS (`lhpc build reticulum` after the
  update).
- Prebuilt binaries serve the latest release only; an older release installs from source or
  self-updates first.
- A box without NTP or GPS no longer locks every browser out when its revocation list expires;
  `fake-hwclock` keeps the last known time across a reboot.
- Dashboard: the System box has a GNSS row (linked to the GPS Monitor) and, on AP-managed boxes, a
  Network row, with coloured pills (GNSS fix; Wi-Fi dBm, Eth, AP).

## 0.9.2

- **MeshCom firmware: the QEMU build now fetches the pin (R8).** The meshcom-qemu setup step
  reads `{pin:src/MeshCom-Firmware}`, a new build-step token the manifest parser resolves to the
  `meshcom-firmware` component's `pin_commit`; from 0.2.10 to 0.9.1 the step carried a hardcoded
  674413c while the pin moved to 80b85a5, so every published meshcom artifact was labelled with a
  commit it did not contain. A repo test now refuses a literal commit in any build step, an
  unknown `{pin:…}` path is a manifest error, and the binary packer (`lhpc-binaries`) refuses to
  pack a firmware checkout that is not the pin. The QEMU overlay was rebased onto the pin
  (meshcom-qemu-raspi: b322a88 -> 74a3a081f), so the meshcom binary is rebuilt for this release.
  **The MeshCom firmware itself changes with it**: nodes move from upstream 674413c (v4.35p.08.29
  era) to the pinned 80b85a5 (v4.35t.09.20), several upstream releases at once — the first real
  firmware change since 0.2.10. Proof: `docs/live-tests/live-test.md`, section "0.9.2 patch proof" (binary
  install through the pinned-clone gate, node boot on the new firmware, T-Deck exchange both ways).
- `lhpc stack restart <stack>` brings back the optional components that were running (MeshChat
  beside rns, an optional client started by name): before, a restart raised only the run order
  and left them stopped (F-R3, `docs/live-tests/reticulum-rnode-test-2026-09-24.md`). The plan
  lists them as `[optional] … restarted with the stack`.
- meshcom-qemu-raspi: b322a8895 -> 74a3a081f, used by meshcom-qemu (overlay rebased onto the
  firmware pin; no other pin moved).

## 0.9.1

- Reticulum: the LoRa interface's short-term airtime guard defaults to **33 %** of its 15 s window
  on both bands (was 5 % on 868, 10 % on 433). At 5 % one 196-byte frame at SF8 filled the window,
  so any multi-frame reply the box had to send — an `rncp` file, a large LXMF, an attachment from
  MeshChat — was paced to one frame per 15 s and the sender timed out, while receiving worked
  (live test against a real RNode: `docs/live-tests/reticulum-rnode-test-2026-09-24.md`). 33 is
  Reticulum's own example for its RNode interface. The long-term limit (the legal duty cycle,
  1 % on 868 / 10 % on 433) is unchanged, and so is the operator's ability to set either value.
- Pins unchanged since 0.8.3; no binary is rebuilt. Image v0.9.1 is built so the two version
  lines stay equal.
- Correction to the 0.9.0 note on MeshCom-Firmware: the QEMU headless build does not check the
  firmware pin out at all — `scripts/setup.sh --ref 674413c…` in the meshcom-qemu build step is a
  hardcoded commit (since 0.2.10), and the published meshcom artifact is labelled with the pin
  while containing that commit plus the overlay. So the 0.8.3 pin move changed a label, not the
  bytes, and every meshcom artifact since 0.2.10 carries the same firmware. The release bot holds
  `src/MeshCom-Firmware` until the build follows the pin and the overlay is rebased (open item R8).

## 0.9.0

- **MeshCore repeater: the openHop plugin manager runs beside the repeater.** The dashboard's
  *Plugins* page needs upstream's separate manager process, which natively is a root systemd unit;
  the node's host now spawns it in the repeater roles (new Repeater setting `plugins`, default
  `on` — every repeater box starts it on its next stack start) and stops it with the stack. Plugins
  are third-party wheels from upstream's catalogue, installed at the operator's click, outside
  lhpc's pinned closure and unsandboxed: the boundary is written in `docs/stacks/meshcore.md`.
  The manager is not restarted after a crash; an unclean manager or node death leaves a
  same-boot marker that refuses a replacement manager and `build`/`update`/`uninstall`/`clean`
  of the stack (and the controller uninstall) until a reboot — a duplicate plugin tree is never created.
- Components can declare a `stop_timeout` (0–600 s) for the lifecycle's cessation wait; the
  MeshCore node uses 40 s (its host stops the manager, the GPS feed and the radio, each bounded)
  and every other component keeps the 5 s default. Upstream's 5 s exit watchdog is armed only
  after that bounded cleanup.
- Live proof on the reference box (both repeater roles, the crash/orphan/reboot semantics of the
  marker, the maintenance refusals, and the dashboard's *Plugins* page through the proxy):
  `docs/live-tests/meshcore-plugins-test-2026-09-22.md`. Release matrix (fast lane by the
  maintainer's standing waiver — no heavy compile on the box): `docs/live-tests/live-test.md`.
- Pins unchanged since 0.8.3, so the binaries published there satisfy this manifest. Upstream
  MeshCom-Firmware has moved past the pin (`dc1a012c`, KISS mode v2), but the QEMU headless
  overlay patch no longer applies there; the pin is held until the overlay is maintained.

## 0.8.3

- MeshCom-Firmware: 6edc74997 -> 80b85a5a2 (v4.35t.09.20), used by meshcom-firmware
- openhop-core: c95a68445 -> cedb26b4b (v1.0.10-423-gcedb26b), used by meshcore-node
- meshcore-cli: 568d158bc -> d4eac61bd (v1.6.4), used by meshcore-cli
- openhop-repeater: 9e375da77 -> 277f11c3f (1.1.4-43-g277f11c), used by openhop-repeater-src

## 0.8.2

- The release bot can release again. Its policy had no rule for `src/meshchat`, so every scheduled
  run since 2026-09-14 refused at its first stage — correctly, and reported only in its own
  repository. The rule is in the bot; here, `pin-validation` now runs the bot's own check against
  the checked-out manifest on every push, so a stack that pins a new source cannot merge without
  its policy rule.
- A test asserted meshcore-cli's exact pinned commit and turned the bot's first candidate red with
  every moved stack otherwise proven. It now asserts a lower bound (never below v1.6.3, the first
  3.11-clean release), which is the contract it was written for. Nothing on a box changes; no image.

## 0.8.1

- Chat is an ordinary pinned source. Its `artifact` flag made every install take the LoRaHAM daemon
  repository's branch tip instead of the manifest pin; the day after 0.8.0 that tip was one
  documentation commit past the pin, the image build installed it, and the image's composition
  check refused the result. Chat now installs and verifies the pinned commit like every other
  source (the same change Voice had in 0.3.10). No shipped component carries the flag any more.

## 0.8.0

- **GPS Monitor.** Under *Position (GPS)* the console gains **Monitor** (first) and **Settings** (the
  form as it was). The Monitor shows the receiver's fix state, coordinates, altitude with its datum,
  the receiver's reported time, satellites used of seen, a Skyview and an NMEA-stream pane, polling
  only while open. `lhpc gps --monitor [--sats]` prints the same snapshot, read-only.
- gpsd sources are read on demand by a disposable, bounded gpsd JSON client: reports correlated per
  device, never merged across devices, a listed device not called a receiver until it reports a
  position, altitude as `altMSL` / `altHAE` / legacy `alt` with the datum named.
- A **direct receiver** (`source = nmea`) is monitored without ever becoming a second serial reader:
  through the owning MeshCom/MeshCore feed's new best-effort `monitor.sock`, shown as *held* while
  Meshtastic, graywolf or Sideband reads it natively, and by one bounded sample under the lifecycle's
  own device claim when nobody holds it. A stack start that meets the Monitor's short claim waits
  for it instead of failing.
- **Privacy contract changed on purpose:** coordinates are never logged; they are displayed only on
  the Monitor surfaces, under the console's configured access policy.
- `gpsd_owns_device()` now answers *indeterminate* for a reported local device path it cannot
  identify (it used to answer "free"); the direct-NMEA start gate inherits that.
- The NMEA classifier moved from the bridge into `gps.py`, shared with the new parser; the bridge's
  behaviour is unchanged, and gpsd and fixed feeds carry no monitor at all.
- Live proof on the reference box (gpsd, real u-blox, including the no-fix → 3D-fix progression, and the browser poll stop/resume row): `docs/live-tests/gps-monitor-test-2026-09-19.md`.
- The 0.7.0 full-stack live test is documented: `docs/live-tests/full-stack-test-2026-09-18.md`.
- CI: the test job's timeout is 30 min (was 20). The suite with branch coverage runs 15–19 min per
  Python lane on the hosted runners, and this release's ~90 new tests pushed the 3.12 lane over the
  old limit twice.

## 0.7.0

- **A status page no longer costs reception.** Reading `GET CHANNEL` on the daemon's CONF socket
  runs a CAD scan: it takes the radio mutex, puts the chip into CAD and re-arms RX, so it destroys
  a frame that is arriving. LHPC issued it constantly — the dashboard's per-band column and the
  RX/TX activity window each polled it every 3 s (per tab, so the cost grew with open tabs), and
  `read_view()`, the generic status read, bundled it into every admission check, blocker test and
  SET read-back. Measured on a Pi Zero 2 W at SF12/BW125: **54 % of frames delivered with the
  console open, 100 % with it closed**; a T-Beam on the same bench heard 12 of 12 throughout. The
  loss scales with airtime, so it was worst on the longest-range settings — including LoRa-APRS.
- `read_view()` is now STATUS + STATS and is passive by construction. Channel data is an explicit
  call: a passive read (`GET CHANNEL NOSCAN`, daemon 1.1.0) for anything periodic, and a scanning
  read reserved for a deliberate, operator-invoked measurement. Not a flag on the old function —
  a flag is how a destructive operation gets back into a generic status read.
- The RX/TX activity window polls a feed-only endpoint; it used to fetch the whole radio view and
  discard everything except the log text. MeshCore's noise-floor poller, which asked every 5 s for
  an RSSI it could get passively, now does. `SET MODE=…` no longer scans to confirm itself.
- The dashboard shows CAD state as "—" until something scans, with a **Scan now** button
  (POST + CSRF — it changes radio state, so it is not a GET). `CADSCAN=0` means *no verdict was
  taken*, not "the channel is free".
- **Listen-before-talk is unchanged.** The daemon still runs CAD before every transmission in
  MANAGED mode. What changed is that reading a status page no longer does.
- `lhpc daemon <band>` still takes a real measurement: asking once, by hand, is the case CAD is
  for.
- Pins the LoRaHAM daemon to **1.1.0** (`58051e9`), which adds the `GET CHANNEL NOSCAN` the passive
  reads above depend on. Measured on a Pi Zero 2 W at SF12/BW125, polling the CONF socket at the
  console's own cadence: **3 of 12 frames delivered with the scanning command, 24 of 24 with the
  new one** — indistinguishable from not polling at all.
- **Commissioning no longer depends on a clock.** `webserver init` refused to create the PKI on an
  unverified clock (0.6.0's gate), and firstboot runs it before the console exists — so a Lite box
  in AP mode with no RTC, no NTP and no GPS fix never finished commissioning: no console, no
  firewall, no way for anyone to fix the clock. The 0.6.2 Lite image failed its firstboot gate
  exactly there. `init` is now ungated. Under an unverified clock it mints the PKI with a **fixed
  provisional validity** (2025-01-01 to 2049-12-31 — the last date expressible as UTCTime, tested
  against OpenSSL, NSS and GnuTLS) instead of dates from the bad clock, writes a marker
  *before* the first certificate, and the console watchdog normalises the server certificate
  (same key) and the CRL once the clock is verified — reloading nginx, never running Apply, so a
  saved-but-unapplied setting is not pushed live in the background. The CAs are never rotated
  automatically. `tls-renew`, `cert issue/reissue/revoke` and a certificate-changing exposure stay
  gated; `--accept-unverified-clock` is removed from `init`, where it now had nothing to override.
- Enabling remote exposure is gated on whether it will actually **reissue the certificate**, not
  on exposure itself: an address already in the SANs changes nothing and is never refused; a
  missing one is reissued provisionally while the PKI is provisional, and gated as before once
  commissioned. `local_ip()` follows the default route, so a Lite box with the AP up and an
  ethernet lead plugged in hit the missing-SAN case at firstboot.
- One lock for every PKI writer. There was none: the watchdog rebuilds the CRL from a background
  thread on every box, so it could load the inventory, an operator could revoke, and the rebuild
  then overwrite that revocation. `init`, renew, issue, reissue, revoke, discard-export, the CRL
  heal and normalisation all take it; the watchdog skips a pass it cannot get, an operator gets
  "PKI operation busy". The CRL heal also now reloads nginx instead of running Apply.
- **An lhpc update can no longer leave a built stack running old shipped code.** Some build steps
  bake lhpc-shipped assets into what they build — the MeshCore host package, the meshcore-webui
  patch, the MeshChat frontend, fetch and gate scripts. Their sources are pinned and did not
  move, so nothing marked them stale when the asset changed: the passive-read fix above reached
  the source tree of a box that updated, but its MeshCore venv kept polling with the scanning
  command until someone rebuilt. Every asset a build step consumes is now recorded beside the
  completion marker with its content digest, and `is_built` recomputes it — a changed asset reads
  **Build required** (binary channel: reinstall) until the component is rebuilt. Consequence of
  the first release with the records: after updating to 0.7.0 six components read *Build
  required* once. Two are binary-covered and take the index reinstall the console offers
  (meshtastic, meshcom — nobody rebuilds QEMU); four rebuild locally in minutes (graywolf,
  meshcore-node, meshcore-webui, meshchat). Fresh installs and images are unaffected. The same
  rule reaches the binary channel: an artifact built by an older controller carries no asset
  records and reads *behind* until the index holds one built at 0.7.0 — so this release
  republishes meshtastic and meshcom, not only the daemon.


## 0.6.2

- Pins the LoRaHAM daemon to **1.0.0** (`4f84b6d`). The reliability release: CAD read from the
  chip's registers instead of a pin it may not route, so Uputronics boards get real
  listen-before-talk; a failed GPIO call is no longer mistaken for a logic level; `POWER` and the
  OCP limited to what the board can reach; FSK frames limited to the 63 bytes the FIFO holds; LDRO
  actually written at long symbol times; English, UTC-stamped log output. Both daemon sites move
  together — the chat stack builds from the same repository.
- Pins the KISS TNC to 0.6.2: no TX retune when RX and TX are equal.
- `POWER` is validated against the chip actually fitted. LoRaHAM daemon 1.0.0 accepts 2–17 dBm on
  SX127x boards (below 2 the driver transmits on RFO instead of the antenna's PA_BOOST pin; 18 and
  19 RadioLib refuses; 20 carries a duty-cycle contract the daemon does not enforce) and keeps
  0–20 on SX1262. lhpc admitted 0–20 for every board, so an operator with a LoRaHAM or Uputronics
  box could enter `POWER=0`, have it accepted, and get `ERR INVALID` from the daemon. The board's
  `--hw` preset now decides the range at the gate that admits the SET *and* in the number input
  beside it. A box with no hardware configured, or an unknown preset, still validates the union of
  both families and leaves the refusal to the daemon — narrowing by guess would make a Waveshare
  box refuse power levels its SX1262 accepts. No stack default changes: chat and kiss ask for 17,
  meshcore 14, meshtastic 17/10, reticulum 10.

## 0.6.1

- The AP is no longer torn down seconds after a phone drops off it. A screen lock, or a phone
  leaving an SSID with no internet — which an AP-mode box by definition has — ends the association
  while the operator is still in front of the box, and the preferred-network retry fired within
  seconds. It now waits 180 s after the AP was last seen not provably idle. "Retry now" ignores it.
- A stack's web UI serves the branded "not responding" page instead of nginx's raw 502 when its
  upstream is stopped or restarting. Only the console block had it.
- The nginx access log keeps non-2xx/3xx only. Routine success was 6,836 of 6,919 lines in one day
  and nothing rotates this file. That reduces growth; it does not bound it — errors still log
  without limit.
- The task banner polls every 2 s only while a job is running, and every 15 s otherwise.

## 0.6.0

- GPS as a time source. `bootstrap-deps.sh` installs chrony and gpsd by default; chrony sets the
  clock from NTP, or from the receiver over SHM when no NTP source is selectable. NTP always wins
  when reachable. `--no-time-source` opts out; a box with `[gps] source = nmea` is skipped, because
  gpsd would take the receiver. Installing chrony REMOVES systemd-timesyncd.
- Unverified time may not mutate the PKI. Issuance, reissue, revocation and remote exposure refuse
  before their first write unless the clock is synchronised, within a second, and not before 2025 —
  an RTC-less box booting in 1970 would otherwise mint certificates that lock out the console.
  `--accept-unverified-clock`, or a WebGUI checkbox, accepts the risk for one operation.
- The client CRL now also repairs itself when its `lastUpdate` is in the future, not only when expired.

## 0.5.1

- Image-only release (`loraham-images` v0.5.1: Desktop slimming). No controller changes.

## 0.5.0

- Starting a second component of a running stack no longer retunes its radio. The stack's daemon
  parameters are applied once before its components start, and the app then owns the radio it
  tuned; with a component already running on that band nothing re-sends the app's frequency, so
  the re-apply put the band back on its default (433.175 instead of the KISS TNC's 433.775) and
  the stack went silent while status, radio state and RX readiness all still read healthy. A band
  already served for the starting stack is now left alone, as one held by another stack already was.
- Voice on 868 can transmit: the shipped profile was SF11 at 250 kHz, where one voice packet spends
  about 1.2 s on the air to carry 260 ms of speech, so the app refused the mode and no PTT was possible.
  The 868 default is now SF7, like 433.
- Daemon pin 2a0db88: LoRa frames that fail the CRC are dropped and counted (`rx_drops`) instead of
  being handed to the stacks — the daemon cleared the radio's IRQ flags before RadioLib could read
  the CRC verdict, so a corrupted frame on a marginal link arrived as a valid message (chat, kiss/
  graywolf, voice, MeshCom, MeshCore all read the daemon's frames). Same pin for the shared chat source.
- MeshCore: a node with a fresh companion database gets the Public channel, as a MeshCore device
  has out of the box. Without it the node could not send to Public at all and logged every received
  channel message as an unknown channel hash. Seeded on a first start only, so a channel an operator
  removed stays removed.
- Web console: the client-CA CRL is re-checked on every network-watchdog pass on every box (was: only
  on AP boxes and at a WLAN join), so a box that outlives the CRL's 30-day nextUpdate no longer locks
  every client certificate out of the exposed console.
- Reticulum talks to RNode devices: `rnode_framing` (off by default) makes the LoRa driver use the
  RNode firmware's air format and preamble; the RF-log decoder strips the header byte and
  reassembles split packets; a start with the switch on refuses while the built driver predates
  it. Driver pinned at its audited framing release.
- RF-log console: one log page with a band row and a stack row, rows in time order with dir,
  ascii and decoded as the default columns (no filter), the switches at the bottom — the shown
  stack's and every stack's at once (`lhpc rflog --all on|off`, reads *mixed* when they differ) —
  and Clear all (`lhpc rflog --clear-all`); the per-stack RF-Logs submenu is gone (the switch is
  in Settings), each dashboard radio card links the band's RF logs under its daemon control, and a
  hidden table stays hidden on a phone.
- RF logs: every stack's radio boundary writes what it heard and sent, one line per frame, kept
  across restarts — the daemon per band, the KISS TNC (graywolf), the MeshCom bridge, the MeshCore
  host, the Reticulum LoRa driver, and meshtasticd's own packet trace. One registry drives the
  RF-Logs submenu on each stack card, the log page's switcher and confirmed Clear, and the new
  `lhpc rflog` command. `rf_log` is a band-less stack setting; the restart marker now judges
  applicability per changed parameter. Live proof: `docs/live-tests/rflog-test-2026-09-12.md`.
- RF-log viewer and decrypt: the log page shows an RF log as a sortable, filterable table with
  columns on and off (phone-friendly, raw view one click away), and for meshtastic, meshcore and
  reticulum a Decrypt toggle below the switcher — plus `lhpc rflog <stack> --decrypt [--follow]` —
  decodes the frames in memory with the keys already on the box, under each stack's own
  interpreter and crypto — everything this node's own secrets can open, including Meshtastic
  public-key direct messages and MeshCore requests, responses and path returns. No key moves,
  nothing decoded is written. The managed Meshtastic CLI
  venv gains `pycryptodomex` (a `build_inputs` entry), so an already-built meshtastic reads
  *Build required* once — an incremental rebuild from source, or on the binary channel the
  artifact this release publishes. Live proof:
  `docs/live-tests/rflog-decrypt-test-2026-09-13.md`.
- Pins: LoRaHAM_Daemon 1623ae9, loraham-kiss-tnc b9b7104, meshcom-loraham-bridge 7c86c96,
  loraham-rns-interface 76a7a37.
- Docs: one place per fact — duplicates across the README, the operator docs and the stack docs
  folded into their canonical file with pointers; stack docs no longer carry pin values (the
  manifest is the one source); live-test reports moved to `docs/live-tests/` and linked from the
  docs index only.

## 0.4.5

- The access point is documented where it is configured. The path to remote access set up neither
  the allowed source range nor the certificate address for it, so a box followed the controller's
  own instruction to open `https://10.42.0.1:8443` and answered `403`. Boxes without an AP —
  Desktop and hand-built — are no longer told to configure one.
- Written down because they cost time: `apply` never re-issues the server certificate, so a SAN
  added without `tls-renew` is saved and not served; `cert revoke` refuses without
  `--confirm-label`.
- openhop_core is built pristine — the noise-floor patch is upstream as PR #133, and until it
  merges the noise floor is not reported. An already-patched checkout now reads `dirty` and
  refuses the overwrite; `docs/stacks/meshcore.md` carries the one-time migration.
- A refused source update says to preserve or reconcile the modifications first, and makes
  discarding them an explicit choice rather than the implied one.

## 0.4.4

- openhop-core: 8a3921da1 -> c95a68445 (v1.0.10-413-gc95a684), used by meshcore-node
- openhop-repeater: c02b3cb73 -> 9e375da77 (1.1.4-7-g9e375da), used by openhop-repeater-src

## 0.4.3

- LoRaHAM_Voice: c0b22ddca -> 8e1af01bf (8e1af01), used by loraham-voice, loraham-voice-cli

  The Voice repository rewrote its history and the pinned commit stopped being reachable from its
  `main`, so `pin-validation` failed and the release-verification lane could not clone the source
  at all. The new pin carries the GPLv3 relicence of the Voice sources, so this is a real content
  change and not only a reachability fix. No binary is affected: Voice is covered by no published
  artifact and builds from source on the box.

- A third-party outage no longer decides a release. The headless Pyodide gate fetched `micropip`
  from a CDN while it ran, because the npm pyodide package ships no wheels — one such fetch failed
  and reddened a release whose diff touched no file under `demo/`. Those two wheels are now
  committed under `demo/vendor/` and served through `packageCacheDir`, which Pyodide checks before
  the network. That removes the fetch that failed and nothing more: the gate still resolves the
  lhpc wheel's own dependencies from PyPI, which is recorded in the backlog with the measurement
  that proves it.

- Acquisition steps across CI, testlab and Pages retry three times. Only acquisition: package
  installs, `git fetch` of the pinned remotes, the browser download. `pip-audit` is deliberately
  excluded, because it exits non-zero on a real vulnerability and a retry cannot tell that from a
  network fault; so are the test commands themselves, because a gate that fails once and passes
  twice is telling you something. A test enforces that rule by reading which program each retry
  invokes.

- The Pages deployment job is restricted to `main`. It had no branch guard, so the manual dispatch
  used to verify a change on its own branch would have published that branch to GitHub Pages.

- Documentation that told the reader to do something the project no longer does: the test suite is
  run with `python -m pytest` (CI switched when coverage moved to the checkout), the documented
  local gate no longer names a parallel plugin that is not a dependency, a maintainer patch lands
  on `dev` rather than branching from `main`, and the deploy-script tests no longer claim to need
  no network while running a real `pip install`.

## 0.4.2

- LoRaHAM_Daemon: 82c82c3f1 -> ff3c26a42 (v0.9.0), used by loraham-daemon, loraham-chat

  The daemon repository merged its upstream and published v0.9.0. The merge resolved two
  restructure conflicts and changed no file, so the pinned tree is byte-identical to the one
  0.4.0's test matrix measured; the artifact is republished regardless, because provenance names
  a commit and that commit has to be the one the manifest pins.

- The daemon `pin_tag` names a tag that exists. It read `v112-7-g82c82c3`, but `v112` is not in
  that commit's ancestry: the daemon's history rewrite re-ided 64 commits and orphaned every
  release tag it had, so `git describe` — the convention every other pin follows — yielded
  `110-137-g82c82c3` instead. Nothing enforced this, because CI validates `pin_commit` and never
  the tag, so a provenance label had been naming an unreachable object since the pin moved. The
  daemon repository now carries a reachable `v0.9.0`, which is what both blocks and both stack
  pages record.

## 0.4.1

- MeshCom-Firmware: 674413ce3 -> 6edc74997 (v4.35t), used by meshcom-firmware

## 0.4.0

- The release test matrix ran on the reference box: nine of the twelve rows, the cross-cutting
  checks, a full purge-and-`auto-install` pass (9/9 stacks, 0 blocked, 0 failed), a boot restore
  (3 restored, 0 failed) and the host tests. Every source component ends at its manifest pin and
  every binary stack at `built_from == pin`, with no OOM anywhere in the run. Measured numbers and
  the rows that remain owed are in [live-test.md](docs/live-tests/live-test.md).

## 0.3.16

- LoRaHAM_Daemon: dbd2998b7 -> 82c82c3f1 (v112-7-g82c82c3), used by loraham-daemon, loraham-chat
- LoRaHAM_Voice: 143b83f25 -> c0b22ddca (c0b22dd), used by loraham-voice, loraham-voice-cli
- openhop-repeater: 4705c99c3 -> c02b3cb73 (1.1.4-5-gc02b3cb), used by openhop-repeater-src

  The Voice move carries no code: 143b83f2 and c0b22dd have the identical tree 780298165b6c.
  It is recorded because Voice is tip-tracked, so the release bot would otherwise read it as a
  real move and spend a version number and an image build on nothing.

- Chat builds from `clients/chat/lorachat_ncurses_113.c`. Chat is an artifact source, so it follows
  the daemon repository's default branch rather than its manifest pin, and that repository moved its
  client programs into `clients/`. The compile was still naming the old root path.

- Adopting a local source no longer fails when git repacks the checkout while it is being
  copied. `copytree` lists a directory then reads it, and git packing loose objects prunes
  their fan-out directories in between, so an entry vanishes mid-copy — the same repository
  in a different physical representation. The `.git` copy is now retried once, and only when
  every collected failure is a missing path; a mixed failure, or a vanishing working-tree
  file, still fails the adoption as before.

## 0.3.15

- loraham-kiss-tnc: 3c4461e4f -> e7646c12f (v0.5.1-2-ge7646c1), used by loraham-kiss-tnc, loraham-kiss-serial
- meshcom-loraham-bridge: f0189206a -> 35a9348a0 (35a9348), used by meshcom-bridge

## 0.3.14

- openhop-repeater: 47e49e64a -> 4705c99c3 (1.1.4-3-g4705c99), used by openhop-repeater-src

## 0.3.13

- A build whose every command succeeded but whose completion marker could not be written no longer looks like that component's own build failure. It used to return the last SUCCESSFUL step's log path, and the release lane decides attribution from exactly that identity — so a full disk during Reticulum's build produced evidence against five upstream pins that had built perfectly. Such a result now carries no step identity at all; the log stays named in the failure text, where diagnostics belong.
- The artifact-portability guard runs in CI instead of skipping there. It compares what this controller adds to a published artifact against the publish roots RELEASED controllers declare, read from their tags — and the CI checkout had no tags, so a required job was proving nothing. CI fetches them now, the guard fails rather than skips when they are missing, and it records which tags it compared.
- The daemon and Chat pins move to `dbd2998` (`v112-6-gdbd2998`). Upstream rewrote its history to remove three attribution trailers, which gave 64 commits new ids and left the old pin off `main`'s ancestry — `pin-validation` catches exactly that. Five test-only commits landed ahead of the rewrite (a strict-build flag fix, three test-hygiene fixes, and six daemon-spawning tests that now skip where there is no `/dev/spidev0.*` instead of dying), so the daemon's own behaviour is unchanged; the binary is republished from the new commit regardless, because provenance names a commit that has to exist.
- The attribution rule moves to `lhpc.core.build_regression`, with `tools/build_regression.py` as its command-line form. The binary builder has to answer the same question about the same `lhpc build` output and cannot import the test lab; two copies of this rule would drift, and the direction they drift in is freezing an upstream pin over a broken package index.

## 0.3.12

- The Meshtastic web-client and CLI pins are recorded (`build_inputs`) in a file beside the built artifact. Moving one used to change nothing an installed box could see: the firmware checkout stayed put, so the completion marker stayed valid, the stack still read *built*, and it kept serving the old client and running the old CLI while the manifest claimed the new ones. Beside the artifact and not inside the marker, because an artifact has to be installable by controllers older than itself: the marker's content is compared byte for byte by every controller that ever shipped, and a file outside the publish roots a released manifest declares is refused outright.
- `lhpc status` no longer calls such an artifact current. Binary freshness compares the artifact's own marker as well as its component commits, still without touching the network.
- A binary-installed stack that reads *not built* is now pointed at `lhpc install <stack> --source binary --yes`. The console offered `lhpc build`, which the binary channel refuses — a dead end.
- The manifest refuses to load unless a recorded input is exactly what the build step consumes, so the two copies of a version cannot drift apart. Each entry names the step that consumes it and the argv token it fills (`command = "pip"`, `token = "meshtastic=={value}"`), and that step must carry the rendered token exactly once: a recorded `2.7.11` is not satisfied by a step installing `2.7.110`, nor by another command that carries `meshtastic==2.7.11` verbatim.
- The release-verification lane proves the installed web client is the pinned one, and that the artifact records the manifest's build inputs — a moved pin whose binary was not republished now stops the release.
- That lane names the cases it must report, so a renamed or dropped case fails it instead of passing a count. Each interactive component must now draw something only a working one draws, and a missing Sideband GUI capability fails rather than printing a note.
- A release-lane failure at a stack's own build, start or readiness carries a `STACK-REGRESSION stack=… phase=…` line in its JUnit failure text, so an automated release can freeze exactly the stack that regressed. A build is attributed only where LHPC typed a component's build as failed AT A STEP THE RECIPE DECLARES ITS OWN — a manifest build step now says so with `attributable = true`, which only a compile, a patch or a check over what earlier steps already fetched may carry. A fetching step never is: pip failing on an unreachable package index is typed exactly like a broken recipe, and freezing four MeshCore pins over it is not recoverable in a week. An install never is either, because a clone that could not resolve a host and an upstream that dropped the pinned commit read the same. Everything else — a stop, the lab's fake daemon, a display-dependent predicate, an artifact that was not republished, the identity check over all stacks — stays deliberately unattributed and reports as an ordinary failure.
- The release lane runs with `-x` and stops at its first failure: its cases chain over one radio pair, so a run that continues either buries a genuine freeze under an unmarked prerequisite failure or hands an innocent stack its own marker. A failing case still releases the stacks it started, and a stop that could not stop something is now a visible teardown error rather than a swallowed one — a run whose lab is broken attributes nothing. A case whose prerequisite was never up still says so instead of failing at its own attributed assertion.
- Both Voice variants START in the lane: the GTK app with the display the lane owns, the terminal variant with that display taken down — the box LHPC actually offers it on. Neither is accepted on build evidence any more.
- The MeshCore repeater refusal now names a route the CLI can take. It said *"set repeater_name in the same save"*, but `lhpc config` saves one parameter per call and rejects two with *"too many arguments"* — only the console can save both at once. From a shell the order is `repeater_name` first, then `mode`, and the message says so.
- **Upgrading:** Meshtastic reads *Build required* once after this release, because no existing artifact records these values yet. On the binary channel that is a reinstall of a republished artifact; from source it is a rebuild, largely incremental. The recorded values live in a file beside the completion marker rather than inside it, so a republished artifact still reads *built* to a controller that predates them — without that, neither publishing the artifact first nor releasing the controller first was safe.

## 0.3.11

- CI lints the test lab. `CONTRIBUTING.md` has always named `ruff check lhpc testlab` as the gate, but the workflow ran `ruff check lhpc` only, so findings in `testlab/` could sit on `main` unnoticed — five did, until 0.3.10 fixed them. The workflow and `maintenance.md` now match what contributors are told to run.

## 0.3.10

- Voice is an ordinary pinned source. Its `artifact` flag meant an ordinary pinned install or update took the branch tip and skipped the identity check, so the manifest pin was decorative. It now installs and verifies the pinned commit like every other source.
- Internal: five lint findings in the test lab's release lane are fixed (regex flag aliases spelled out, one import block sorted). No behaviour change; `ruff check testlab` is green again.

## 0.3.9

- **Files you add to a managed source checkout now survive an update.** A stack's own logs and generated settings, or a file you put there yourself, are carried into the new source instead of blocking the update; the old checkout is discarded only once each of them is proven to be there, and a path the new upstream version also ships is a refusal naming the file rather than a merge. LHPC's own regenerable output (`build/`, `.pio/`, `.venv/`, `.work/`, `.run/`, `__pycache__/`, `node_modules/` and a declared built binary) is the exception: it neither blocks an update nor survives one. Editing, deleting or staging an upstream-tracked file still makes the checkout dirty and blocks the update — to run a modified stack, fork it and point the component's remote and pin at your fork. Uninstall and clean are unchanged and keep their existing dirty-tree protection; unlike source updates, they do not carry additions forward.

## 0.3.8

- The release-verification lane no longer reports a pass it did not earn. A stack counts as running only when LHPC's own status says `running` for it, a failed stop is a failure rather than housekeeping, an interactive component must draw what it is supposed to draw and must exit cleanly rather than be killed, and the optional components a stack start deliberately leaves alone (Sideband, LXMD, the MeshCore Web UI) are started by name. Both Voice variants are proved, because they share one checkout and it proves neither.
- Its identity check fails closed: a mandatory component that is not installed is a failure, not a printed note, and a binary stack is compared against every component its artifact covers. Artifact integrity is checked before the stacks start, because an emulated node writes to its own flash as soon as it boots.
- `release-verify` runs on `main` pushes and explicit dispatch only. It used to run on every push, including `dev`, which spent half an hour proving a commit nobody was about to release.
- Documentation: how `main` advances by both release paths; that a binary row's build is refused rather than skipped; that a `dev` checkout reads `match` when the branch tip IS the pin; and the four different questions provenance answers, of which file integrity is the one that is time-sensitive.

## 0.3.7

- openhop-core: 8cdb04e73 -> 8a3921da1 (v1.0.10-410-g8a3921d), used by meshcore-node
- openhop-repeater: efc5616ec -> 47e49e64a (1.1.4-1-g47e49e6), used by openhop-repeater-src

## 0.3.6

- A default install lands on the composition this release proved: without `--source`, install, update and auto-install take the published binary where there is one, else `pinned` (was `dev`). The image builder runs that same bare auto-install, so a fresh image carries the release's pins instead of the branch tips of the day. `dev` and `stable` stay available as explicit choices.
- New test-lab lane `release` (CI job `release-verify`): every stack an automated pin release may move is installed on its default channel, built, started and verified by its own state, then re-proved to BE the candidate manifest's commits. Interactive components run on a real terminal; GUI ones where LHPC's own predicate says they can. The daemon and RadioLib are the lab's fixtures and are never proved there — they need the radio.
- Release policy: a patch release (pins or a fix) branches from `main` and has two producers, the maintainer and the [release bot](https://github.com/makrohard/lhpc-release-bot); a minor release comes from `dev` with the full box matrix. An image follows every release. A patch returns to `dev` as a fast-forward or a pull request, never a rewrite.
- The lab lanes upload their own build, start and state logs as run artifacts, so a red lane says which component failed.

## 0.3.5

- Tests fail only for LHPC behaviour now. The JavaScript source-arithmetic and hand-built-DOM harnesses are replaced by real headless Chromium, the deployment tests run the shipped scripts, the testlab coverage matrix gives way to enumerating the app's own routes, and the remaining source scans are replaced by the behavioural seams they stood in for.
- The suite is organised by the behaviour it protects (`core`, `stacks`, `web`, `cli`, `install`, `host`, `repo`), the test lab has three named lanes (`unit`, `acceptance`, `browser`), and the suite runs from any working directory, on a machine with no browser, with nothing skipped.
- No product change: the only non-test edit in this release removes a test-only hook from `system.js` that the deleted Node harness needed.

## 0.3.4

- LHPC's own tests for the MeshCore host application ran in no gate at all; they now run in CI against the manifest-pinned openHop core. No external project's own test suite runs in LHPC CI.
- `--source stable` resolves through one rule instead of two: the newest version-shaped tag, else the default-branch HEAD. The local and the remote (auto-install) paths used different regexes and different fallbacks, so the same selector could install different commits of one component.

## 0.3.3

- Documentation: one canonical owner per subject, short context and a link everywhere else; `live-test.md` keeps the newest live run only (git history holds the rest). No behaviour change.
- The release rule now says which releases run the full [test matrix](docs/test-matrix.md): a minor release (`0.X.0`) does, a patch release runs the live checks its own change calls for.

## 0.3.2

- Internal: core service coupling reduced — logic moved into plain core modules (`restart_required`, `power`, `jobs`, `resources`, `gps`, `procident`); no behaviour change. Public surface, CLI and routes identical; live re-proof of every moved flow in `docs/live-tests/live-test.md`.
- CI measures and publishes branch coverage (summary and `coverage.xml` per Python version); no threshold.

## 0.3.1

- Meshtastic serves the newest web client: LHPC pins the meshtastic/web release itself (v2.7.2, sha256-verified on every install) instead of the firmware's `bin/web.version`, which had stayed at 2.6.7 across the 2.7.x/2.8.0 firmware lines. The binary artifact ships the client, so a republish follows the pin.
- Branch model: `main` is the latest release, `dev` is where changes land; CI and testlab run on `dev` too. `CONTRIBUTING.md` says what should be green.

## 0.3.0

Breaking pre-1.0 cleanup; a fresh image or a clean final-0.2.10 install is the supported path. Pins
unchanged since 0.2.10. Release test: `docs/live-tests/live-test.md` (from-zero install, all stacks, boot restore
on a Zero 2 W).

- **iGate removed;** Graywolf is the APRS station (RF↔APRS-IS through the KISS TNC, with a web UI).
- **Source `strategy` and the `link`/`linked` states removed;** every managed source is a clone under
  the runtime root, and a symlink is never a managed source. Stale read tolerances and the old MeshCore
  identity rescue are gone with them.
- **Uninstall keeps operator data** (`config/`, `backups/`, `profiles/`, the stacks' app data under
  `state/`); `--purge` removes everything. A checkout without an ownership record is refused, never
  adopted silently.
- **Binary channel:** updates go through the index; a binary auto-install row that cannot start is
  reported blocked, never successful.
- **Console truth:** a saved proxy Disable stays visible until Apply removes the listener; a
  gate-deferred Webserver Apply is announced on every page until the firewall is applied; the firewall
  scripts exist from bootstrap on and every apply sequence ends with `lhpc webserver apply`.
- **Manifest:** shell-era build/run/test strings removed; shell shorthand refused. `bootstrap-deps.sh`
  never invokes sudo. Stored passwords are masked on the stack page with a Show button.
- **Docs:** consolidated to one home per fact, READMEs rewritten and ground-truthed in both languages,
  the release procedure in `docs/test-matrix.md`, dead code and history wording removed throughout.

## 0.2.10

- Reticulum 1.5.2; MeshCom firmware at the `dev` tip 674413c (QEMU overlay rebased, GPS UART drain bounded under QEMU); Meshtastic follows the stable tag v2.7.26 (binary republished).
- Known-working works on headless boxes: an optional GUI sidecar never adopted on a Lite install no longer blocks the composition.
- The release test matrix (`docs/test-matrix.md`) is the leading pre-release live test.

## 0.2.9

- Start means start: a web Start or Restart runs the saved configuration; Settings is the only place configuration changes; only a resource conflict or a dependent to stop gets a confirmation.
- Detached web Start/Restart as a tracked job with the task banner; identity refusals redirect to the Settings row.
- The stack page's Password section shows the stored password with a copy button; MeshCom's HMAC password included.
- The managed Meshtastic CLI is listed on the Dashboard as an on-demand component.
- Faster pages: every piece of evidence is read once per request.

## 0.2.8

- MeshCore repeater: the meshcore stack (*MeshCore (OpenHop)*) gains a `mode` setting — `chat`, `chat+repeater`, `repeater` — hosting the upstream openHop repeater beside the companion node.
- One proxied web page per component; proxy deny lists tolerate spelling variants; denied paths answer 404.
- The MeshCore build consumes the pinned repeater checkout: after the update run `lhpc install meshcore` once.

## 0.2.7

- AP fallback: the 10-minute retry of the preferred Wi-Fi no longer takes the AP down while a client is connected to it (`iw` station table; a missing `iw` defers the automatic retry, the console's Retry still works), and a disarmed `lhpc-ap` profile is re-armed by the network watchdog. `iw` joins the default bootstrap
- A webserver Apply that the firewall gate refused is remembered and completes automatically once the firewall is verified — no second click after the sudo step. The Firewall panel shows it while it is owed, the dashboard "(pending Apply)" badge links to the Webserver panel. Only the policy that was deferred is activated; a later webserver or proxy edit needs its own Apply

## 0.2.6

- Coherent identities: an optional global base operator callsign that licensed stacks inherit while their local callsign is empty; Meshtastic and MeshCore node identities never inherit; a start without a resolvable identity is refused before anything changes.
- A global callsign carrying an SSID is not inheritable; per-stack SSIDs stay local.

## 0.2.5

- **Stacks WebGUIs:** one Webserver subpanel applies a common proxy policy (access, scheme, auth, CIDRs) to every eligible stack web UI at once — ports stay per-stack (existing kept, missing get the normal suggested default), all-or-nothing validation, one atomic save, one nginx apply; the console's own settings live under "LHPC WebGUI"
- auto-install no longer blocks a stack over its gui_optional GUI component's missing toolkit (v0.2.4 Lite image build failure)

## 0.2.4

- **Voice on headless/Lite boxes:** the same source built with `-DNO_GTK` as `loraham-voice-cli`, a pure ncurses TUI with zero graphical linkage — `lhpc stack start voice` prints the exact terminal command; codec2/ALSA moved into the standard bootstrap, GTK stays behind `--with-gui`
- The GTK app is `gui_optional`: absent toolkit/display drops it from build/start/auto-install and status instead of failing the stack; on a desktop it runs exactly as before and the terminal variant is not offered
- The terminal variant is a guarded fallback: direct start/restart refused (its config — incl. the callsign — belongs to the GTK component), exclusive audio enforced, offered only where the GUI cannot run; plan/preview and no-op results tell the same truth
- Interactive components run their pre-start steps, so the printed command actually works (live-found ENOENT)
- `bootstrap-deps.sh --dry-run` no longer rejects its own `libasound2-dev` (ALSA is not an audio server; PulseAudio stays denied)

## 0.2.3

- `lhpc meshtastic <args>`: a guarded passthrough to the managed Meshtastic CLI against the local node.
- MeshCore runs on openHop Core (a reviewable patch on the LoRaHAM daemon, never a fork) with a browser GUI through the LHPC TLS/PKI proxy — replacing the retired fork and its Tk Node Manager; the one Companion slot is shared safely between the CLI and the WebUI.
- New hardware profile `uputronics-x` (crossed modules); MeshCore `txmaxpower` ceiling 20 dBm, default `txpower` 14.

## 0.2.2

- **MeshCore identity is LHPC-owned:** the node's private key lives in `config/secrets/meshcore_identity.key` (0600) and is adopted, never re-minted on config regeneration; the generated `meshcore-pi.toml` that carried it is 0600
- **MeshCore position follows the box:** the global GPS source (`use_gps`, default on) feeds the node continuously through a `meshcore-gps` bridge instead of freezing at start; `fixed` still writes static coordinates
- meshcore-pi repinned `640978e`: the companion port no longer drops an idle client every ~90 s, current v1 routing/path encoding, a malformed packet or hostile trace can no longer take the node down; daemon defaults corrected to `POWER=14`/`PREAMBLE=16`
- All external software repinned to current upstream (graywolf 0.14.13, meshcore-cli v1.6.3, RadioLib 7.7.1-57, meshtastic v2.7.26-32, Reticulum 1.5.1, Sideband 2.1.0, meshcom-qemu 54c3ec3, MeshCom firmware v4.35p.08.29) — several upstream tags/history had moved and broke a fresh build
- An absent optional component no longer fails the whole stack, and `lhpc build` on an uninstalled component says so instead of failing with rc 127
- Validated on hardware (identity across restart, live GPS, stable Companion, a real advert on 868); peer-to-peer RF is covered by tests against the current wire format only, not field-validated

## 0.2.1

- **"Back to AP mode" no longer refused:** re-activating the box's own shared AP needs the NetworkManager `wifi.share.open`/`.protected` polkit actions the network rule omitted, so it (and a failed join's AP fallback) failed with "Not authorized to share connections via wifi" — stranding the box when the AP was its only way home. The rule now grants them and the auth preflight checks them; re-run the copybox or `bootstrap-deps.sh` on existing boxes

## 0.2.0

- **Interactive in-browser demo** (GitHub Pages): the real console compiled to WebAssembly with Pyodide, driven against a pure in-browser simulation backend — browse the dashboard/Apps and install → build → start → stop any stack with one-stack-per-band handoff and a live radio panel, no Pi, no server, no sign-in. Badge in the README; see `demo/`
- **Codespaces test lab** (`lhpc-testlab`): the real console + CLI + real stack processes (kiss, graywolf, meshcore, meshcom, …) against deterministic fake hardware/OS backends, one click in a GitHub Codespace — fault scenarios, RX/TX injection, simulated reboot, and a coverage-matrix gate. Ships nothing in the lhpc wheel or the Pi image. Badge in the README; see `docs/testlab.md`
- Generic extension point behind both: `ControllerService` honors `$LHPC_SYSTEM_PROVIDER` (`module:factory`) to supply an alternate System/manifest/spawn for out-of-tree simulation harnesses; unset (production, always) it is byte-identical to before
- `{multiarch}` token in manifest `check_file` paths (libslirp) — resolves to the aarch64 literal on the Pi (unchanged), truthful on x86

## 0.1.17

- New **Network** panel (AP-managed boxes only): join an existing Wi-Fi from the console; the box's own AP stays the automatic fallback, and a **preferred** network is re-joined whenever it reappears. Console follows onto the joined network (cert + nginx allowlist stay the gate); expired-CRL self-heal; second polkit rule via bootstrap (opt-out `--no-network-controls`)
- Power buttons now show on a correctly authorized box: visibility asks logind directly (per-action, cached)
- The Reboot confirm page warns that the AP vanishes for a minute or two mid-reboot

## 0.1.16

- Stopping a stack now also tears down the dependency stacks it alone was using (stop graywolf → kiss stops → daemon released); a dependency another running stack still needs stays up
- The Start-confirm page also shows the dependency stacks the start pulls up (kiss under graywolf) — fully editable like the target's own: per-start overrides reach the dependency's launch, and Save persists into the dependency's own config
- Audit hardening: stopping a not-running stack never tears down its dependencies; the stop plan discloses the collateral; an override for an already-running dependency warns instead of vanishing; partial saves report exactly what persisted; graywolf's upstream update preserves an operator stop mid-fetch and refuses admission contention cleanly
- The dashboard's system card gains **Reboot / Shut down** buttons (confirm page, graceful via logind): authorized by a polkit rule that bootstrap-deps installs (opt-out `--no-power-controls`) or the dependency panel's copybox adds on existing boxes; buttons stay hidden until then, and a pending power action blocks new builds/updates until it fires

## 0.1.15

- graywolf's 433 TX default is now **433.775** (single-channel, same as stock ESP32 trackers — they never listened on the old 433.900 split, live-found); the RX/TX split stays available by config

## 0.1.14

- Certificate fetch helpers (the `scp` copyboxes) render in **every serving mode** again — they are operator conveniences addressed at the box's live IP, not secret material, so a plain no-auth box can bootstrap cert auth from them; still offered only for active certificates

## 0.1.13

- graywolf gains an **upstream check**: a network probe of its GitHub releases and a one-click **Update** to the latest — the new `.deb` verified against that release's own `checksums.txt`. The default image/auto-install fetch stays on the reviewed, pinned checksum

## 0.1.12

- **Boot-restore honors an explicit operator stop**: a stack stopped before a reboot stays stopped, even when the stop could not verify the process gone (live-found with Voice restarting on every boot); the next `stack start` makes it restorable again. Scoped precisely to a direct whole-stack stop — internal cascades, band switches and component stops never tombstone
- **Certificates panel** gains fetch helpers under where each is created: paste-ready `scp` commands (Linux PC) addressed at the box's own current IP, plus a plain **Download ca.crt** link for browsers and phones (public certificate, no key). Shown only to a trusted session; offered only for active certificates
- Fetched-package stacks (`graywolf`) show their installed version in the row and offer **Uninstall / Clean all**, plus **Update** — naming the new version — when the manifest pin moves

## 0.1.11

- GPS works out of the box: the global source defaults to `auto`, every stack's `use_gps` defaults to on; a source change is blocked while a GPS consumer runs.
- One radio, one band, enforced across the chain; console start fixes; fetched-binary stacks get Uninstall/Clean; `meshcore-cli` repinned.

## 0.1.10

- New `graywolf` stack replaces `igate`: the same RF↔APRS-IS job through the KISS TNC plus a web UI and a searchable packet log; it follows the global position source.
- LoRaHAM daemon, chat and iGate repinned to `v112-1-g10f4107` (relicensed to plain GPLv3); `loraham-kiss-tnc` v0.5.1 (AX.25 command/response bit fix); `meshcore-cli` and MeshCom firmware repinned.
- Sideband is no longer installed on headless systems (it gates on the `--with-gui` marker).

## 0.1.9

- MeshCom firmware now tracks canonical upstream (icssw-org) at release `v4.35p.08.03` — the external-radio backend merged upstream (PR #1072), retiring the fork pin; QEMU overlay + build surface unchanged

## 0.1.8

- **One global position source** (`lhpc gps`): gpsd local or remote, a receiver read directly, or a fixed position — shared by Meshtastic, MeshCom and Sideband, with a per-stack on/off switch, an exclusive claim on the receiver, and readiness that follows the source rather than the endpoint
- Fixes: an unrelated `socat` is no longer claimed as the KISS serial bridge; `lhpc doctor` reports a gpsd that answers but owns no receiver; the binary-switch tests no longer read the host's process list
- **Time** row in the System panel: local time, UTC, timezone and a sync-state pin — report-only, LHPC never sets or disciplines the clock

## 0.1.7

- Reticulum (RNS) stack: a node that drives the LoRa radio **directly over SPI** — no rnoded, no RNode firmware, no KISS. Owns its band exclusively, shares the SPI bus with the daemon through `spi0.lock`, and refuses to run without a verified radio
- Driver in its own pinned repo ([loraham-rns-interface](https://github.com/makrohard/loraham-rns-interface)): SX127x proven on air on two boards, SX1262 proven on air on 868 (untested on 433); pins/chip/TCXO/PA come from the selected hardware setup, not free-form config
- Restart-safe duty-cycle accounting (reserved before TX, persisted), per-band legal defaults (868: 25 mW/1 %, 433: 10 mW/10 % on a clear 434.500 MHz)
- Generated configs gain a declared file mode, and a secret may be sourced only from `config/secrets.toml` — never from `local.toml`, a default or a band default
- Nested-INI config generation (`ini-update`) with ConfigObj-safe quoting

## 0.1.6

- Binary install channel: prebuilt, smoke-gated artifacts for daemon/meshtastic/meshcom — minutes instead of hours, and the default where published (`--source binary`); pins must match the manifest, switching back to source is non-destructive
- Managed firewall: nftables default-deny you apply with one sudo command, with per-listener choices, an access-point mode (DHCP/DNS on the AP interface) and three honest status dimensions — policy is now settable from the CLI too (`lhpc firewall --mode/--ap/--ssh-ports/--allow-endpoints/--recommended`), so a headless box needs no console
- System monitor
- Boot auto-restore: stacks that were running come back after a reboot, through the normal start path
- Field-validated from zero on a Pi Zero 2W: binary install → mTLS console → stack proxies → own access point with a phone client certificate
- Test hygiene

## 0.1.5

- Hardware setups: `lhpc hardware` selects the radio rig (LoRaHAM / Uputronics dual / Waveshare); daemon v112 multi-hardware, per-band arbitration
- Built-from-source runtime: headless QEMU and server-only meshtasticd compiled from pinned sources into the runtime root
- Headless by default: GUI stacks and their packages are opt-in (`--with-gui`)
- auto-install: per-stack selection, abort and recovery — from-zero proven on Pi Zero 2W and Pi 5
- Self-update hardened: sandboxed CPU-throttled helper unit, nginx-restart escape hatch for bind changes, handles force-pushed upstreams
- bootstrap-deps.sh: dry-run gate, LAN-aware Wi-Fi power-save handling, auto swapfile, persistent journal
- MeshCom HMAC auth + running-task indicators
- Start confirm: per-band stack parameters + callsign enforcement
- Web GUI: dark mode, dependency overview + checks, per-stack daemon params/frequency, unified webserver controls
- Audit + stabilization pass; known-good pins refreshed to the run-proven set (Zero 2W + Pi 5 acceptance runs)

## 0.1.4

- Make web-GUI, meshcom and meshtastic GUI remote exposable With TLS and certificate-auth
- CLI consistency — `lhpc config` (per-stack settings, callsign, daemon params, operator identity), `stack restart`, `webserver proxy`, `cert export`; every next-step hint points at a real command
- per-component update availability indicator
- GUI polishing
- Docs: auto-install flow, expose-with-mTLS + browser client-cert runbook, backup/restore, per-file tables of contents
- Cleanup: slimmed, behaviour-focused test suite; removed dead code (no functional change)

## 0.1.3

- self-hosting
- auto-install
- stack lifecycle
- GUI changes

## 0.1.2

- Full containment: managed clones replace linked dev trees (meshcom/meshcore — in-tree venvs built by `lhpc build`); secret and PTY paths move in-root (`config/secrets/xr_pw`, `state/loraham_kiss`); the local adoption fallback is off by default and must be in-root when set; `strategy="link"` is refused at manifest load.
- Hardening & bugfixes: independent per-band daemons (never launches `--radio both`; safe legacy-both teardown), band-isolated topology-truth conflict gating, SIGTERM-only ownership/PID-safe lifecycle under config-stability locking, and identity-bound post-start runners.
- Daemon & stack parameters: per-stack/per-band daemon radio settings (Save/Apply-live/Reset, browser-only FSK warning) and fully component-scoped run/file config so duplicate parameter names never collide.
- Daemon monitoring: live dashboard plus per-band **View Socket** / **RX·TX** viewers (read-only CONF-socket status, RSSI/CAD/stats).
- GUI structure: per-stack collapsible **Settings** replaces the standalone Config page; reworked header/Apps navigation.
- Self-update: coloured footer version/head freshness, a Self-Update page and Apps entry, and a guarded git fast-forward with durable git-anchored config migration to the new defaults.

## 0.1.1 — hardening

Hardening:

- Descriptor-anchored source transactions, fail-closed session tokens, thin launcher runtime, owned journals; dead-code/docs cleanup; MIT license.

## 0.1.0 — initial version

Terminal CLI and local web console to install, configure and run the LoRaHAM Pi
LoRa stacks (daemon, chat, igate, voice, kiss, meshtastic, meshcom, meshcore).
Adopts and builds each stack's source, starts/stops in dependency order with
per-band radio-conflict gating, writes each app's config, and monitors and
live-tunes the daemon. Bounded read-only status probes; explicit gated mutations;
one-frame TX test on dummy loads. Loopback-only web console (CSRF, CSP).
Validated live on the Raspberry Pi.
