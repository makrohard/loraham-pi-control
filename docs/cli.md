# LHPC CLI reference

`lhpc` is the command-line interface to LoRaHAM Pi Control; the web console is a front end to
the same service layer ([architecture](architecture.md#package-layout)).

## Contents

- [Conventions](#conventions)
- [Commands](#commands)

## Conventions

- Plan-first commands (`bootstrap`, `install`, `auto-install`, `stack`, `kill`, `build`, `test`, `update`,
  `uninstall`, `clean`, `daemon --set`) print a **dry-run plan** and apply only after a `[y/N]`
  confirmation, or at once with `--yes`.
- Setting commands (`config <stack> <param> <value>`, `pin`, `hardware`, `gps`, `autostart on|off`) apply at
  once; `firewall` and `webserver` save at once: the firewall is applied by LHPC or its command
  ([firewall](#firewall)), the webserver by its own apply step ([webserver](#webserver)).
- Read-only commands (`list`, `status`, `explain`, `doctor`, `config <stack>`) change no setting;
  `source-check` writes its cache, `state/stackupdates.json`.
- Each `lhpc` start checks `config/local.toml.default` and refreshes it when it can
  ([what it is](operations.md#backup--restore)).
- Fast and bounded (no build, no RF; no mutation except that file and rolling an oversized Meshtastic
  trace when its log is read): `status`, `explain`, `doctor`, `logs` and the console's page loads. No network
  I/O, except one bounded gpsd query when the position source is `gpsd` ([gps](gps.md)).
- Exit codes: `0` success, `1` a command error (`ERR`), `2` a usage error, also a refused command form
  printed as `ERR` (e.g. a bare `<stack>` that must name its radio, `<stack>@<rid>`).
- Help: `lhpc --help`, `lhpc <command> --help`, `lhpc help <topic>`.
- Hidden flags: the console's detached jobs add `--web-result` and `--attempt-id` (`install`, `build`)
  and `--run-id` (`auto-install`); the systemd units' own: [deployment](deployment.md#run-it-under-systemd).

## Commands

- [list](#list) · [status](#status) · [explain](#explain) · [doctor](#doctor) · [deps](#deps) · [source-check](#source-check)
- [bootstrap](#bootstrap) · [install](#install) · [auto-install](#auto-install) · [pin](#pin)
- [config](#config) · [hardware](#hardware) · [gps](#gps) · [autostart](#autostart) · [network](#network) · [firewall](#firewall) · [hmac](#hmac) · [meshtastic](#meshtastic)
- [stack](#stack) · [kill](#kill) · [build](#build) · [test](#test) · [update](#update) · [uninstall](#uninstall) · [clean](#clean)
- [daemon](#daemon) · [logs](#logs) · [rflog](#rflog)
- [web](#web) · [webserver](#webserver)
- [backup](#backup) · [restore](#restore) · [self-update](#self-update) · [help](#help)

---

### list
`lhpc list` — the stacks defined in the manifest.

### status
`lhpc status [<stack>] [--versions]` — bounded, read-only stack/component status; `--versions`
shows source/pin status instead. Under a component that runs as instances, one `instance <stack>@<rid>:` line
each: `running` only while its process is alive and its own endpoints answer (its daemon socket, its listeners);
`degraded` names the endpoint that does not answer; `not running` is an instance whose process ended without a
stop (a crash, a lost USB stick, a kill): start it again, or stop it to clear the line. The console's stack card
lists the same states.

### explain
`lhpc explain <stack>` — a stack and its components (order, bands, ownership).

### doctor
`lhpc doctor` — bounded health checks; local except one bounded gpsd query when the position
source is `gpsd` ([gps](gps.md#health-and-what-the-console-shows)). It names the SPI chip-select mode that
config.txt asks for and the one the running kernel booted with, and the refusal SPI stacks get while
the two disagree or either is unsupported ([deps](#deps)). One line per installed SPI user built
from a component with a `kernel_cs_since` commit (the daemon, Reticulum's `rns`) says whether its
build contains that commit, or names the refusal its start gets with kernel chip selects; on a soft or
off box the line adds that this is checked at start only with kernel chip selects. On an x86_64 PC it lists
the stack backends the PC cannot run: Meshtastic's and Reticulum's `spi` backend (*unsupported on x86_64 (needs
SPI)*). Meshtastic on the `daemon` backend is allowed on a PC ([what is tested](install-pc.md#1-supported-systems)).
A line below names the next step for an expired server certificate (`lhpc webserver tls-renew`), a `systemctl --user`
that does not answer (`loginctl enable-linger <user>`; the web Doctor of a managed console that cannot reach the
user bus says it cannot check it) and observed resource conflicts (`lhpc status`). A missing
`/dev/gpiochip0` is information on a PC and a warning on a Pi, with the HAT and `dtparam=spi=on` check.
One line names the tables and settings of `config/local.toml` that LHPC does not use as written, a misspelled name or a
wrong value, without the value; not every wrong value is found.
The install commands of what is missing come last; a script of more than 40 lines is named there, not printed.
The web console returns the same checks as JSON at `GET /api/doctor` (read-only; one doctor run per request).
Web: *Apps › LoRaHAM Pi Control › Doctor* ([the console's Doctor](operations.md#operating-the-console)).

### deps
`lhpc deps [--script]` — list every declared system prerequisite (apt packages, the
SPI/`config.txt` overlay, `spi`/`gpio` group grants, disabling the OS-managed `meshtasticd`);
Python venv packages are `install.sh`'s. LHPC never installs system packages itself: it shows the
command for each missing one (web: the stack's **System dependencies** view,
*Apps › LoRaHAM Pi Control › Install › Dependencies*).
`--script` prints them as one executable `bootstrap-deps.sh` (one non-interactive
`apt-get install -y --no-install-recommends` first, no third-party apt repository) that you run:

```
lhpc deps --script > bootstrap-deps.sh
bash bootstrap-deps.sh --dry-run                      # pre-flight: simulate only, change nothing; no root
sudo bash bootstrap-deps.sh --spi-mode soft-cs        # or hardware-cs | skip; --operator-user <name> if root
sudo bash bootstrap-deps.sh --spi-mode soft-cs --with-gui   # ONLY on a machine with a display
```

It runs on a Raspberry Pi, or on Debian 13 / Ubuntu 26.04 on x86_64; on any other platform it prints a
warning and continues.
Off a Pi it leaves `config.txt` alone (any `--spi-mode` acts as `skip`), installs no Pi-only package
(`liblgpio-dev`), grants only the hardware groups the system has, and skips the
[time source](operations.md#clock) when the machine has a hardware clock.
Its installs wait up to 5 minutes for another package installation to end (on Ubuntu the automatic updates); its
`apt-get update` does not wait: when that one stops on a lock, run the script again.

`bootstrap-deps.sh` flags:

- `--dry-run` — simulate the default apt transaction; exit 0 only if it resolves cleanly and pulls
  nothing graphical, 5 if unresolved, 6 if it would install a GUI/display package or an audio
  server such as PulseAudio (ALSA is in the default set). Run it first on a fresh image.
- `--spi-mode soft-cs|hardware-cs|skip` (**required**) — `soft-cs`: `dtoverlay=spi0-0cs`, every
  board, each radio drives its chip select as a GPIO. `hardware-cs`: SPI on, no overlay: the kernel
  owns the chip selects ([chip-select mode](architecture.md#radios-bands-and-resource-claims)) (LoRaHAM /
  Uputronics; Waveshare, CS 21, needs `soft-cs`). `skip`: no boot-config change. Idempotent; fails closed on a
  conflicting `config.txt`. A change takes effect after a reboot. Until then, and on any other spi0 layout,
  every SPI stack refuses to start: [the refusals and their fixes](architecture.md#radios-bands-and-resource-claims).
- `--operator-user <name>` — who gets the group grants when run as root directly (default
  `$SUDO_USER`, else the invoking user; never root).
- `--with-gui` — GUI application libraries only, never a desktop.
- `--with-gps` — compatibility only: gpsd comes with the default time source when that runs
  ([clock](operations.md#clock)); installs nothing extra.
- `--no-time-source` — skip chrony/gpsd/fake-hwclock ([clock](operations.md#clock)).
- `--no-swapfile` · `--swap-size <MB>` (default 768) · `--keep-wifi-powersave`
  ([running on a Pi](maintenance.md#running-on-a-pi)).
- `--no-power-controls` · `--no-network-controls` · `--no-clock-controls` — skip the polkit rule for
  Reboot/Shut down, for the Network panel, for the Time page (with its clock save unit).
- `--no-usb-setup` — skip the USB radios' udev rule and the `plugdev` grant; the console's Hardware
  section then offers the same setup as one command ([host access](usb-radios.md#host-access)).

Root is required for everything but `--dry-run` and `--help`. The package set is identical on a
Pi Zero 2W and a Pi 5; QEMU and PlatformIO come later with `lhpc build`. The shipped snapshot of
this script: [what CI enforces](maintenance.md#what-ci-enforces).

### source-check
`lhpc source-check [<target>] [--json]` — check managed sources for upstream updates (network;
refreshes only `state/stackupdates.json`). `--json` prints `{"ok", "summary", "data"}`; `data` names
`stacks_behind`, `stacks_lhpc_first` and `stacks_unchecked` (lists of stack ids; a later release may add keys),
the stacks a self-update reports. A fetched release (graywolf, `meshtastic-web`) is compared with LHPC's pinned
version, on the lane `manual` with your pin, without network; `meshtastic-cli` only on that lane. In `stacks_behind`
`meshtastic-web` and `meshtastic-cli` have their component names, which `lhpc update` takes as well. A refused target (unknown, exit 1) prints no lists.

---

### bootstrap
`lhpc bootstrap [--yes]` — create the runtime root and a starter config.

### install
`lhpc install [<stack>|<part>] [--check] [--source binary|pinned|dev|stable|manual] [--yes]`
— download the published **binary** artifact, or install or verify managed sources in the runtime
root. Channels and defaults: [provenance](provenance.md#selections); the binary channel in
operation: [operations](operations.md#install-channels).

- Without `--source`, a named stack takes its default channel, `manual` when a part of it is recorded on that lane (a
  part that an installed binary covers, or one in the folder of such a part, does not count); `lhpc install` without a
  stack uses `pinned`; `dev` is always explicit.
- `--source manual` also takes one part of a stack, installed or not, and `graywolf`, as
  `lhpc update <part> --source manual` does.
- A failed binary install asks whether to build from source; it never falls back silently.
- `--check` — dry run: the plan plus missing mandatory system dependencies (the apply refuses
  until they are installed). Never prompts or applies.
- The binary channel installs the newest published binary for this box, whatever commits it was
  built from ([provenance](provenance.md#the-binary-channel)).
- On an x86_64 PC no install is refused; a start of Meshtastic's or Reticulum's `spi` backend ends with a
  `[warning]` naming what the PC cannot run ([doctor](#doctor)).

### auto-install
`lhpc auto-install [--source binary|pinned|dev|stable|manual] [--tests] [--tx] [--status]
[--recover [--confirm-orphan]] [--yes]` — install/update, build and test **all** stacks in one run.

- `--tests` runs host tests (off by default); `--tx` implies `--tests` and transmits one bounded
  frame per ready band ([TX safety](operations.md#tx-safety)).
- `--status` — print the run state and any recovery reason.
- `--recover` — acknowledge a crashed run and clear its leftover state. `--confirm-orphan` only
  when a spawned child's termination could not be proven (inspect and terminate it first).

### pin
Show, set or clear your own pins, which the lane `manual` installs. A save checks the same as the console's.

```
lhpc pin                       # every repository and download: its parts, your pin, the address of a repository
lhpc pin <stack>|<part>        # the same for one stack or part
lhpc pin <part> <commit>       # a repository: the full commit sha (40 characters), of any branch or pull request
lhpc pin <part> <version>      # graywolf, meshtastic-web, meshtastic-cli, sideband: a version number
lhpc pin <part> --clear        # no pin: the lane manual installs Known working
```

- One repository has one pin: it counts for every part of it, in other stacks too (the daemon and Chat). The name of a
  stack will do when it has one repository.
- A commit or version that changes is looked up before it is saved (network). Not there, or no answer: nothing is saved,
  exit 1.
- A pin changes nothing on the box until the next install or update on the lane Manual: with `--source manual`, or a plain
  `lhpc update` of what is on Manual already. The answer names the command. MeshCom's firmware is part of the build of the
  QEMU node: with that on Manual, a plain `lhpc build` takes the pin too.

---

### config
View or set per-stack settings and the global operator identity; values are validated before saving.

```
lhpc config <stack> [list]             # list settable params (current value, default, * = identity/callsign)
lhpc config <stack> <param>            # show one parameter
lhpc config <stack> <param> <value>    # set + validate one parameter; a high port SSH uses needs --confirm-phrase close-ssh
lhpc config <stack> --reset [--yes]    # reset this stack's settings to defaults (the daemon panel's stay, except KISS's and Chat's FREQ)
lhpc config <stack>@<rid> --daemon-param KEY=VALUE   # persist the instance's daemon param (daemon@<rid>: radio rN's row)
lhpc config <stack>@<rid> --apply-daemon     # apply the instance's saved daemon params to radio rN's running daemon
lhpc config <stack>@<rid> --reset-daemon     # reset the instance's daemon params
lhpc config <stack> --daemon-param …   # the same for the one radio able to run <stack>; with several, name one
lhpc config <stack>@<rid> [<param> [<value>]] | --reset   # a listed instance's own settings (config/stacks/<stack>@<rid>.toml)
lhpc config operator [--callsign CALL]   # show / set the GLOBAL operator identity
```

- `operator` is reserved (not a stack id); `--callsign` takes the **base** callsign only (no SSID,
  no `/P`). A per-stack value overrides it and may carry that stack's SSID or portable form:
  `lhpc config chat@r1 call YOURCALL-10` · `lhpc config voice@r1 callsign YOURCALL/P` ·
  `lhpc config meshcom@r1 mc_callsign YOURCALL-99`; Meshtastic: `lhpc config meshtastic@r1 node_name
  "Field Node"`, `node_short FN1`. Rules: [identity](architecture.md#identity-and-callsigns);
  syntax per field: [validators](adding-a-stack.md#parameters--config-files).
- A start without a required identity is refused by the dry run already, with a command template
  per missing field (replace the UPPERCASE token). `lhpc config` may clear an identity.
- A `<param>` shared by several components must be written `<component>.<param>`.
- One parameter per call: a setting validated across several parameters is set in the order its
  stack page gives.
- `<stack>@<rid>` — the instance whose settings these are (its radio's band).

### hardware
Show or set the **radio hardware setup**: which band(s) are served and the daemon `--hw` preset
each radio launches with. A fresh install is **not configured** ([daemon](stacks/daemon.md#settings)).

```
lhpc hardware                # show the current setup + served band(s) + the catalog
lhpc hardware unset          # back to 'not configured' (the daemon refuses to start)
lhpc hardware loraham        # LoRaHAM dual-module (SX1278 + RFM95) — serves 433 + 868
lhpc hardware uputronics     # Uputronics dual (CE0 433 + CE1 868)
lhpc hardware uputronics-x   # Uputronics dual, crossed modules (CE0 868 + CE1 433)
lhpc hardware uputronics-433 # Uputronics 433 only (CE0)
lhpc hardware uputronics-868 # Uputronics 868 only (CE1)
lhpc hardware waveshare-433  # Waveshare SX1262 (433)
lhpc hardware waveshare-868  # Waveshare SX1262 (868)
lhpc hardware --high-power r1 on|off  # allow POWER=20 on radio r1 (an SX127x board; 21-22 on a Meshstick); takes effect at its daemon's next start
lhpc hardware --ocp r1 auto|<mA>      # radio r1's PA over-current limit (auto: 140 with high power, else 100); next daemon start
```

Web: *Apps › Daemon › Hardware* (`/hardware`) lists the radios. Each radio's detail page
(`/hardware/radio/<rid>`) and *Add Hardware* (`/hardware/add`, a listed USB stick or a HAT on the SPI bus) offer
**Detect**, the same probe as `lhpc hardware detect <rid>` below. *Add Hardware* also has the **Board setup**
form (the setups above); `lhpc hardware <setup>` stays its CLI equivalent.

#### hardware detect
Ask the chip of one radio in the hardware list whether it answers, on that radio's own lines or stick:

```
lhpc hardware detect r1      # OK    r1: SX127x found (version 0x12)
```

- It is refused before any bus opens while the radio's daemon runs ("Detect refused: r1's daemon is running.
  Stop it first."), and while a stack that drives the radio itself runs on its band.
- Exit status: 0 found, 1 not found or refused, 2 a usage error.

#### hardware remove
Remove one radio from the hardware list (`config/radios.toml`) and delete everything LHPC keeps of it:

```
lhpc hardware remove r3                              # dry run: what goes, what stays; nothing changes
lhpc hardware remove r3 --confirm-phrase remove-r3   # remove r3 and delete its data
```

**A stack you add again on the stick is a new node**, and the others must forget the old one. To keep the radio
for later, disable it instead. For a copy, run `lhpc backup` before you remove it.

- It is refused while the radio runs: its own daemon, or a stack on it. The refusal names each
  ("stop meshcore and stop its daemon, then remove r2"). The Hardware page greys its Remove with the same line.
- What goes: the radio's row with its daemon settings and its binding to the stick, and what carries its id: the
  settings, node identities and keys of its stacks, its logs, its saved web pages and firewall ticks, its launch
  records, and the other radios' link to its Reticulum node.
- What stays: the stick (plugged in, it shows up again as a new stick), the other radios and their
  stacks, and what the box has once: the Reticulum and MeshChat identity and MeshCom's password. MeshCom's
  console log in its source folder stays until its next start writes a new one. The settings that MeshChat's web page
  uses move to another radio; they go with the last one.
- nginx keeps a web page it has of the radio until `lhpc webserver apply`, and LHPC's firewall keeps its open
  ports until LHPC applies the change itself or you apply `lhpc firewall --script`. The result names the first while
  nginx may still have a page, the second when a radio of the list had firewall ticks and the firewall now has changes
  to apply, unless LHPC applies its changes itself; what it then cannot apply, the Firewall page names.
- A path that cannot be deleted is named, and the command fails; the radio is out of the list by then.
- The id is free again: a new radio gets the lowest id that is not in the list and has no old data. An id whose web
  page nginx may still have is skipped until `lhpc webserver apply`. `retired` in an older list is ignored.
- The same command deletes the old data of a radio that is not in the list any more; the Hardware page lists such ids.
- A stack that ran on the radio before the last reboot is not restored at the next boot.

Web: Hardware › the radio › Remove asks "Remove r3 (<model>)?" with the warning and the list of what is deleted. A
page opened before the hardware list changed deletes nothing.

---

### gps
Show or set the **position source shared by every stack** ([GPS](gps.md)).

```
lhpc gps                                        # show the current source (and what `auto` resolved to)
lhpc gps --source auto                          # gpsd on this box if one runs, else no position (default)
lhpc gps --source off                           # no position, explicitly
lhpc gps --source gpsd                          # gpsd on this box (127.0.0.1:2947)
lhpc gps --source gpsd --host 192.168.1.5       # gpsd on ANOTHER box
lhpc gps --source nmea --device /dev/ttyACM0    # a serial/USB GPS directly, no gpsd
lhpc gps --source nmea --device /dev/ttyACM0 --baud 9600
lhpc gps --source fixed --lat 51.4779 --lon -0.0015 --alt 45   # a station that does not move
lhpc gps --monitor                              # live receiver state (read-only; coordinates on this terminal only)
lhpc gps --monitor --sats                       # ... plus the satellite table
```

`--port` sets the gpsd port (default 2947). `--monitor` takes no setting flag
([GPS → Monitor](gps.md#monitor)).

---

### autostart
**Boot auto-restore** (default **on**; also Home → System → Autostart). What it restores and
refuses: [operations](operations.md#not-a-supervisor).

```
lhpc autostart               # show the switch + the last boot-restore result, and what it skipped and why
lhpc autostart off           # disable (applies at the NEXT boot)
lhpc autostart on            # re-enable (the default)
```

---

### network
The [**Network** panel](wifi-access-point.md#the-network-panel) in a terminal: the box's network devices with their
addresses, the access point, and why its last change failed.

```
lhpc network             # devices, access point, and which web pages are closed in the box's networks
lhpc network --ap on     # switch the access point on: it starts when no network can be joined
lhpc network --ap start  # start it now
lhpc network --ap off    # switch it off
lhpc network --ap remove # delete it, with its name and password (not the headless image's own)
lhpc network --look      # look for the box's networks now, while the access point has their Wi-Fi card
lhpc network --open      # open what you opened to a network before to the one the box is in now
```
On a box without an access point, `--ap on` and `--ap start` ask for its name and, unseen, twice for its password; that
needs a terminal. `--ap on` and `--ap start` say so and ask first when another network of the box has the access point's
address range. `--ap on` ends no connection. Another action that ends or may end the SSH session it runs in, cuts the
only connection the box has now, leaves only ones that the console does not let in, or leaves only a Wi-Fi that the box
does not join by itself (unless `lhpc-ap` is back after a restart), says so and asks first; `--yes` switches without the question. It goes on in
the background and leaves the console's settings as they are; only `--ap remove` takes the access point's network out of
the Allowed CIDRs of the console and the stack pages, unless another connection of the box is in that network. A wider
entry stays too.
`--look` switches the access point off; it is back after about half a minute when no network is in range
([more](wifi-access-point.md#the-network-panel)). It asks first only in an SSH session that came in over the access
point, or when LHPC cannot tell over what it came in.

`--open [CIDR]` is the answer **Open** of Home's [question in a new network](wifi-access-point.md#the-network-panel): it
names what opens and asks first; `--yes` opens without the question. What has no certificate login (`no-auth`) needs the
typed yes, or `--without-login` with `--yes`. A box in two networks needs the CIDR.

`--ap-cidr` stores the access point's IPv4 subnet, one setting (`[network] ap_cidr`, default `10.42.0.0/24`) for the AP
profile's address (its first host, e.g. `10.42.0.1`), the firewall's AP rules and the console hint. The box's Wi-Fi
takes it at the next AP start (`lhpc network --ap start`, or **Restart the AP** in the panel). On a box with an access
point the change is refused while the console lets the old subnet in but not the new one.

```
lhpc network --ap-cidr 10.43.0.0/24 --confirm-phrase change-ap-subnet   # a private /16 to /28 subnet
lhpc network --ap-cidr default --confirm-phrase change-ap-subnet        # back to 10.42.0.0/24
```
The firewall's AP subnet moves with the setting when it equals the old setting; one set apart with
`lhpc firewall --ap-cidr` stays, and the AP start is refused until the two agree. Apply the firewall first.

### firewall
Managed **nftables firewall**: `lhpc` renders the ruleset. You run its apply command once; then LHPC applies
its own changes, and the status says when it needs the command again.
Model, modes and the Config/Boot/Live dimensions: [firewall](firewall.md). Web: the controller
row's **Firewall** panel on the Apps page.

```
lhpc firewall                 # status: mode + Config/Boot/Live dimensions, who applies changes, foreign-table note
lhpc firewall on|off          # off: LHPC no longer filters incoming connections; the settings are kept
lhpc firewall --script        # write and print the apply script (run it yourself with sudo)
lhpc firewall --reset-script  # print the reset script (removes only lhpc-owned artifacts)

# policy (omitted flag = unchanged)
lhpc firewall --mode secure-default|compatibility
lhpc firewall --ap on --ap-interface wlan0 --ap-cidr 10.42.0.0/24   # AP DHCP/DNS rules
lhpc firewall --allow-endpoints "id1,id2"  # "" = no direct-access exceptions
lhpc firewall --recommended                # safe preset; not combinable with the flags above

# open ports (SSH is a row too); each change is saved and applied as above
lhpc firewall open-port list
lhpc firewall open-port add Waev 8792                    # tcp, from home (private networks)
lhpc firewall open-port add Outpost 8000-8010 --proto udp --from anywhere   # or --from 192.168.1.0/24
lhpc firewall open-port on|off|remove Waev
lhpc firewall open-port off SSH --confirm-phrase close-ssh   # a change that lets less in over SSH needs the
                                                             # phrase, also `on`, --mode and --recommended
```
Rows, the home network and the SSH row: [open ports](firewall.md#open-ports).

---

### stack
`lhpc stack {start|stop|restart} <stack>@<rid> [--yes]` (`start` also `[--join]`) — start, stop or restart a stack's instance on radio
rN (its radio's band); a radio the stack cannot run on is refused before anything starts. When another
running stack holds what the start needs, `start` asks, as the console's confirm page does,
whether to stop it and start. `--yes` answers yes: `lhpc stack start <stack>@<rid> --yes` stops the
holders and starts, also from a script — the apps first, then the held radio's daemon. Each radio
has its own daemon process, so a radio's daemon stops only with that radio's clients. A no, or no
terminal to ask on, refuses with nothing stopped. `lhpc stack {start|stop|restart} daemon@rN` (`daemon --radio rN` in scripts) acts on the daemon of radio rN alone (its clients
first on a stop) — the remedy a held radio names. A band option is refused by name with the instance form. A start of a
stack that already runs changes nothing; a GPS feed running without a position source under
`[gps] source = "auto"` counts as running.

**Instances.** A stack has one instance on each enabled radio of its bands, `<stack>@<rid>` (`rid` is
the radio's id in `config/radios.toml`); nothing is listed first. A stack with fixed ports (Reticulum,
one node) runs one instance at a time: a start of a second is refused, naming the one that runs. On an x86_64
PC a start of a backend the PC cannot run ([doctor](#doctor)) is not refused; it ends with a `[warning]` naming it.
`start --join` connects a further radio to the running Reticulum node, live, without a restart
([reticulum](stacks/reticulum.md#radios-of-one-node)).
- `lhpc stack start|stop|restart <stack>@<rid>` acts on that instance alone, on its radio's band.
- A bare `<stack>` is refused with the radios it can run on (`kiss can run on r1 or r3: use kiss@r1 or
  kiss@r3`): `lhpc stack start|stop|restart|poststart`, a bare `lhpc kill` and `lhpc config <stack>` (with
  `--reset` or `--daemon-param` too); a bare stop, restart or `lhpc kill` names the instances that run
  (`kiss runs as kiss@r1 and kiss@r3: name one (kiss@r1)`). The console's controls and Settings saves name the
  radio as well, but for two: the daemon's Settings are global (no radio), and the Stop on the card of a daemon
  running without a listed radio names its band ([Home](operations.md#operating-the-console)).
  `lhpc logs <component>` without a radio tails the newest log.
- An instance's ports are the stack's base ports on r1, + 133 per further radio (base + 133 × (n − 1)
  on rN; kiss-tnc on r2: 8134).

`lhpc stack poststart <stack>@<rid> [--yes]` — re-run a RUNNING stack's post-start steps without
restarting it (any live retry runner is cancelled first). Use it when `lhpc status <stack>` shows
"post-start: … NOT applied", e.g. a MeshCom callsign push that outlived its retry window after a
slow QEMU boot.

### kill
`lhpc kill <stack>@<rid> [<component>] [--yes]` — the hard stop of one instance, the stack on radio rN, or of one
component of it, when a stop failed or hangs. A band (`lhpc kill kiss@433`) is no instance: the refusal names the
instances that run (`use kiss@r1 or kiss@r3`). The plan names the processes. Each gets SIGTERM, and
SIGKILL after 5 s if it is still running; unsaved data in them is lost. The targets are the
processes whose argv names this instance, including one you started by hand, and those LHPC's
ownership records name. A component kill leaves the rest of the stack running, and a client stack's
kill never ends the shared daemon (`lhpc kill daemon@<rid>` ends that radio's). A start of the same stack that
is still running is ended first; any other task in progress refuses the kill, naming it. Nothing
else runs a kill. In the console: **Kill** beside each component's Stop, and the whole-stack Kill
on a stop that failed.

### build
`lhpc build <target> [--yes]` — build a stack/component.

### test
`lhpc test <target> [--tx] [--yes]` — run host tests, or a bounded TX test with `--tx`
([TX safety](operations.md#tx-safety)). A component's own upstream suite (openHop Core has one)
is a host test too; it runs against the pinned upstream in the built environment
([policy](maintenance.md#running-on-a-pi)).

### update
`lhpc update [<target>] [--source binary|pinned|dev|stable|manual] [--yes]`
— update a stack/component. Which command for which situation:
[keeping stacks current](operations.md#keeping-stacks-current).

- Which binary it installs, and the refusal when none fits:
  [keeping stacks current](operations.md#keeping-stacks-current); cancelling keeps the working binary.
- On the binary lane (`--source binary`, or a bare update where the stack is installed from its binary), a
  component of a stack with a binary is updated with the stack: `lhpc update <component>` refuses. For a component
  the binary ships, it names the stack's binary update where that binary is available here:

  ```
  lhpc update <stack> --source binary --yes
  ```

  else the stack's reason and the component's source update. For a component the binary does not ship, it names
  the stack's update (on its binary where available here, else on its own lane) and lhpc's own
  ([self-update](#self-update)).
- Switching channels is an `install`, and the CLI says so; only `--source manual` with a pin for a part that the
  binary ships switches here ([selections](provenance.md#selections)).
- An update that builds from source (a stack's lane or `--source`, not `binary`; a bare `lhpc update`: each
  installed stack it updates from source) refuses, as `install` does, while a mandatory system dependency is
  missing, and names its install command.
- Without a target it updates the checkouts of every installed stack, but not what a binary covers or shares a folder
  with, nor a fetched release (Graywolf, the Meshtastic web client): name those.
- Without `--source` the update keeps the installed lane, per source, and never goes back (the
  exceptions: [selections](provenance.md#selections)); the console's list beside Update starts on the installed
  lane, for an app on its binary on **Binary**, and on **As installed** when the parts are on several lanes or one beside
  the binary is on Manual; a named `--source` installs its lane's target wherever it lies, with a warning when back, sideways or over
  commits not on the configured branch or a tag upstream ([selections](provenance.md#selections)).
- A fetched release (graywolf) has no checkout; its lanes:
  [keeping stacks current](operations.md#keeping-stacks-current).
- For a fetched package (`meshtastic-web`) `--source` picks the release, not a checkout:
  `binary` (default), `stable`, `dev` or `manual`; a bare update keeps the recorded one
  ([the web client](provenance.md#the-web-client)). `meshtastic-cli` takes `pinned` (default; `binary` is the same) or `manual`
  ([Meshtastic's command line](stacks/meshtastic.md#command-line-lhpc-meshtastic)).

### uninstall
`lhpc uninstall [<target>] [--yes]` — uninstall a stack/component; settings, state and identities stay.

### clean
`lhpc clean <target> --purge [--yes]` — **destructive** full wipe of one stack: sources, config,
generated config files, saved state (`state_root`), its own secrets (`secret_files`: node
identities, keys, passwords LHPC minted), logs and history. `--purge` is required; the stack must
be stopped. A reinstall is a new node; peers that knew the old one must forget it.
`config/local.toml`, `config/secrets.toml`, undeclared files (chat's `lorachat.log`) and other
stacks stay.

---

### daemon
`lhpc daemon <rid> [--set KEY=VALUE] [--feed] [--yes]` — monitor radio rN's daemon (a band is refused), apply a
live CONF setting (`--set TXMODE=DIRECT`; *busy* while a daemon or that radio is being started, stopped or set), or show
recent RX/TX activity (`--feed`). **Last RX** and **RX ok / err** mean what they do in
[Home's monitor](operations.md#operating-the-console), with `-` for its dash.
Persisted daemon params: [`config`](#config).

### logs
`lhpc logs <target> [--lines N]` — bounded tail of a component's log (default 200 lines). The
older part of a capped run log: `logs/start-<comp>[-<band>][-<rid>].prev.log`
([logs](logs.md#run-log-cap), "Run-log cap").

### rflog
`lhpc rflog <stack>@<rid> [--lines N] [--clear] [--decrypt [--follow]]` ·
`lhpc rflog --all on|off` · `lhpc rflog --clear-all` — a stack's RF log (default 300 lines).
Model and retention: [logs → RF logs](logs.md#rf-logs); keys: [logs → Decrypt](logs.md#decrypt).

- `<stack>@<rid>` — the radio's own file (`daemon@r1`, `meshtastic@r2`); Reticulum has one RF log per radio of the node.
- `graywolf` shows the kiss TNC's log. Switch: `lhpc config <stack>@<rid> rf_log on|off` (graywolf:
  `lhpc config kiss@r1 rf_log off`).
- `--clear` — empty the file in place and remove its previous segment.
- `--all on|off` / `--clear-all` — every stack's switch / every RF log; no stack, one
  at a time.
- `--decrypt` (meshtastic, meshcore, reticulum) — print the tail decoded with this box's keys, to
  the terminal only; `--follow` keeps printing new frames every 2 s until Ctrl-C. Exit 2 on a
  plaintext stack, 1 when the decoder cannot run.

---

### meshtastic
`lhpc meshtastic[@rN] <upstream args>` — guarded passthrough to the managed Meshtastic CLI against
instance `meshtastic@rN`'s node (bare: the one running instance; two running: name one); `--yes` skips the
factory-reset confirmation. What is refused and re-asserted:
[Meshtastic → Command line](stacks/meshtastic.md#command-line-lhpc-meshtastic).

---

### web
`lhpc web [--host H] [--port P] [--socket]` — start the local operator web console (default
`127.0.0.1:8770`, loopback only). `--socket` serves on the protected Unix socket behind nginx
(production).

### webserver
Production webserver (HTTPS / mTLS) control: [webserver](webserver.md). Access modes:
`local-open-remote-auth | auth-everywhere | no-auth`.

```
lhpc webserver status                  # cached status (read-only)
lhpc webserver verify                  # check webserver settings and status and save the result
lhpc webserver apply                   # validate + activate (reload) the current config
lhpc webserver start-service           # generate the config + enable/start nginx (from a shell)
lhpc webserver init [--dns D ...] [--ip I ...] [--confirm-recreate]   # bootstrap PKI (CAs + server cert + CRL)
lhpc webserver configure [--bind B] [--port P] [--access-mode M] [--dns D ...] [--ip I ...] [--confirm-phrase P]
lhpc webserver expose [--cidr C ...] [--access-mode M] [--confirm-phrase P] [--replace-certificate]   # remote exposure (opt-in)
lhpc webserver proxy <page> [--mode local|lan|public] [--port P] [--scheme https|http] [--access-mode M] [--cidr C ...] [--confirm-phrase P]
#   <page> = <stack>@<rid> (the stack's first web UI on that radio), or <stack>-<component>@<rid> for its further web UIs
# --auth is an alias for --access-mode on configure / expose / proxy
lhpc webserver disable-remote          # save the console's loopback bind; `lhpc webserver apply` activates it
lhpc webserver reset-defaults          # reset desired config to safe defaults
lhpc webserver tls-renew               # renew the HTTPS server certificate; `lhpc webserver apply` serves it
lhpc webserver logs [--access] [--lines N]   # error log by default, 300 lines
lhpc webserver cert list
lhpc webserver cert issue <label>      # issue a cert + one-time .p12 passphrase (shown once)
lhpc webserver cert reissue <label>    # rotate a cert + new one-time passphrase
lhpc webserver cert export <label> <path> [--force]   # write the .p12 to a file (mode 0600; no overwrite without --force)
lhpc webserver cert revoke <label> --confirm-label <label>
lhpc webserver cert discard-export <label>
```

- `configure`/`expose`/`proxy` write intent only; `apply` activates it
  ([applying changes](webserver.md#applying-changes-and-recovery)).
- `expose`, and `proxy` in `lan`/`public` mode, need `--confirm-phrase` ([access modes](webserver.md#access-modes),
  [proxies](webserver.md#stack-web-ui-proxies)), as does a `configure` that newly opens the console to the network with
  `no-auth`; `proxy --port 0` = not proxied (omitted: the saved port is kept).
- `expose --replace-certificate` — consent, without a prompt, to replacing the server certificate
  when it does not name this host's LAN address; off a terminal `expose` otherwise writes nothing.
- `--accept-unverified-clock` (`tls-renew`, `expose`, `cert issue|reissue|revoke`) — proceed on an
  unverified clock, this call only ([the clock gate](webserver.md#the-clock-gate)).

---

### backup
`lhpc backup [<file>] [--password | --password-file F]` — one file with the box's certificates, secrets, stack
identities, settings and radio logs; default file `~/lhpc-backup-<host>-<UTC time>.tar` (`.tar.gpg` with a
password: asked twice, or the first line of `F`). What it holds and how a restore behaves:
[operations → backup](operations.md#backup--restore).

### restore
`lhpc restore <file> [--password-file F] [--only pki] [--yes | --overwrite]` — without a flag prints the plan (what
is overwritten, created or left as it is, by category: pki, secrets, identities, settings, Radio logs) and changes
nothing; `--yes` applies when no target exists; `--overwrite` replaces existing targets (on a terminal you
type `overwrite`); `--only pki`
restores just the two CAs. A file with a password asks for it once (or takes the first line of `F`).

### self-update
`lhpc self-update [--apply] [--overwrite] [--repair-integration] [--recover-request] [--yes]` —
check for, or apply, lhpc's own update ([deployment → self-update](deployment.md#self-update)).

- `--apply` — fast-forward, refresh the managed units, and restart the console if it was running.
- `--overwrite` — reset a diverged or dirty checkout to upstream.
- `--repair-integration` — reinstall the managed console and updater units.
- `--recover-request` — clear a stuck one-click request/in-flight record
  ([recovery](deployment.md#recovery)).

### hmac
`lhpc hmac status|enable|disable|renew|abort|recover [<stack>] [--confirm-phrase P] [--yes]` — the
MeshCom HMAC password between bridge and firmware (default stack: meshcom;
[meshcom](stacks/meshcom.md#settings)).

- `enable`/`disable`/`renew` rebuild the firmware and restart the link (minutes). Without `--yes`
  they warn and print the confirm hint; with it they stream each step. The secret is never printed.
- `disable` also needs `--confirm-phrase remove-auth`.
- On the **binary** channel every change is refused until you install from source.
- `abort` — cancel a running apply. `recover` — clear a blocking `unsafe` state left when a
  cancelled build could not be proven stopped: automatically once the session is proven gone, else
  as your acknowledgement after inspecting `ps`.

### _gps-bridge
Internal — `lhpc _gps-bridge <meshtastic|meshcom|meshcore> [--state <dir>]`: started by the lifecycle to feed one
consumer the global position source (NMEA on a PTY for Meshtastic, NMEA into QEMU's UART socket for
MeshCom, line-JSON on a socket for MeshCore).

### _network-finalize
Internal — `lhpc _network-finalize --uuid <uuid> --op-id <token> [--delay <s>]`:
the detached helper of the Network panel's actions and of `lhpc network`; outcome in `state/network-outcome.json`.

### _hmac-apply
Internal — `lhpc _hmac-apply <stack> <enable|disable|renew> <run_id>`: the detached HMAC apply runner.

### _stack-start
Internal — `lhpc _stack-start <target> --web-result web-<start|restart>-<target>.log --attempt-id <hex> [--radio rN] [--stop-owners] [--join] [--cascade] [--restart] [--plan-hash <hash>]`:
the detached runner behind a web Start/Restart
([operations](operations.md#operating-the-console)).

### _webserver-rerender
Internal — `lhpc _webserver-rerender --root <dir>`: run by `lhpc self-update` in the new checkout,
it renders the nginx config, applies it when it differs from the deployed one, and exits 1 when
*Apply needed* stays ([deployment](deployment.md)).

### _units-repair
Internal — `lhpc _units-repair --root <dir> [--lock-fd <fd>]`: while *units-stale* is recorded it reinstalls the managed units like
`lhpc self-update --repair-integration`, without restarting the console; exits 1 when that did not finish.
It holds task admission from its check of the record through the record's clear, and exits 1 while another task holds
it; the shell update's own repair, its child, runs under that update's admission.

### _controller-uninstall-prep
Internal — `lhpc _controller-uninstall-prep [--root <dir>]`: `uninstall.sh`'s quiescence gate; exit
0 = safe to remove ([operations → backup](operations.md#backup--restore)).

### _uninstall-guard-claim
Internal — `lhpc _uninstall-guard-claim [--root <dir>] --pid <pid> --nonce <n> --start <starttime>`:
claims the `.lhpc-uninstalling` guard for `uninstall.sh` (a live owner's guard is refused, a dead
owner's reclaimed).

### _uninstall-guard-release
Internal — `lhpc _uninstall-guard-release [--root <dir>] --nonce <n>`: removes the guard only if
its nonce matches.

### help
`lhpc help [<topic>]` — detailed help: `safety`, `resources`, `profiles`.
