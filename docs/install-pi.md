# Install on a Raspberry Pi

From a freshly flashed card to running stacks, in order.

## Contents

- [1. Prepare the card](#1-prepare-the-card)
- [2. First SSH login — with tmux on Wi-Fi/headless boxes](#2-first-ssh-login--with-tmux-on-wi-fiheadless-boxes)
- [3. Check what will be installed](#3-check-what-will-be-installed)
- [4. Install dependencies](#4-install-dependencies)
- [5. Install lhpc](#5-install-lhpc)
- [6. Reboot](#6-reboot)
- [7. Configure](#7-configure)
- [8. The WebGUI — and reaching it from another machine](#8-the-webgui--and-reaching-it-from-another-machine)
- [9. Auto-install the stacks (CLI)](#9-auto-install-the-stacks-cli)
- [10. Stack logins — created on a stack's first start](#10-stack-logins--created-on-a-stacks-first-start)
- [Undo the system changes](#undo-the-system-changes)

## 1. Prepare the card

Raspberry Pi Imager: pick your **model**, **Raspberry Pi OS Lite (64-bit)**, and set **hostname,
username, Wi-Fi + country, enable SSH** before flashing.

<details><summary><em>Headless fallback — if the imager's first-boot customisation doesn't apply</em></summary>

On the Pi, with keyboard and screen:

```bash
sudo rfkill unblock wifi
sudo raspi-config nonint do_wifi_country DE          # your ISO country code
sudo nmcli device wifi connect "<SSID>" password "<PSK>"
sudo systemctl enable --now ssh
sudo hostnamectl set-hostname lhpc-zero              # then match /etc/hosts:
echo "127.0.1.1 lhpc-zero" | sudo tee -a /etc/hosts
sudo sed -i 's/^# *\(en_US.UTF-8\)/\1/; s/^# *\(de_DE.UTF-8\)/\1/' /etc/locale.gen
sudo locale-gen && sudo update-locale
```
</details>

## 2. First SSH login — with tmux on Wi-Fi/headless boxes

From your own machine, to open a session on the Pi:

```bash
ssh <user>@lhpc-zero.local       # the user + hostname you set in the imager
```

Then, on the Pi — everything from here to the end of the install runs there:

```bash
sudo apt update && sudo apt install -y tmux
tmux new -s lhpc                 # run everything below inside this session
#   detach: Ctrl-B then D
```

On Wi-Fi (a Zero 2W above all) the link stalls under build load and cuts SSH; tmux keeps the step
running. After a drop:

```bash
ssh <user>@lhpc-zero.local
tmux attach -t lhpc              # `tmux ls` lists the sessions
```

`bootstrap-deps.sh` and `lhpc auto-install` can be re-run (they resume); `install.sh` refuses an
existing checkout — if `~/loraham-pi-control/venv/lhpc/bin/lhpc --version` answers, do not re-run it.

## 3. Check what will be installed

Read-only, **needs no root**. Exit 5 means apt cannot resolve the packages: run
`sudo apt-get update` and retry. Checks and exit codes: [deps](cli.md#deps).

```bash
curl -fsSL https://raw.githubusercontent.com/makrohard/loraham-pi-control/main/bootstrap-deps.sh -o bootstrap-deps.sh
bash bootstrap-deps.sh --dry-run
```

## 4. Install dependencies

```bash
sudo bash bootstrap-deps.sh --spi-mode soft-cs
```

- **Root required** (`sudo bash …`); the script itself never calls sudo.
- **`--spi-mode` is required** — `soft-cs` (every board) ·
  `hardware-cs` (kernel chip selects: LoRaHAM / Uputronics) · `skip`. Which one, and the optional flags: [deps](cli.md#deps).
- **Beyond apt it** disables the root `nginx.service` ([why](webserver.md#first-time-bootstrap)) ·
  adds a swapfile on small-RAM boards and turns off Wi-Fi power-save during a Wi-Fi install
  ([Running on a Pi](maintenance.md#running-on-a-pi)) · installs `polkitd` and three polkit rules
  for the WebGUI's Reboot/Shut down, Network panel and Time page, and the Time page's clock save unit · installs
  `chrony`, `gpsd` and `fake-hwclock`, replacing `systemd-timesyncd` ([Clock](operations.md#clock)) · disables a packaged
  `meshtasticd.service` · writes the USB radios' udev rule and grants `plugdev`
  ([host access](usb-radios.md#host-access)).

<details><summary><em>Manual — install only what the stacks you'll run need (bootstrap-deps.sh is the source of truth; preview with <code>--dry-run</code>, regenerate with <code>lhpc deps --script</code>)</em></summary>

<!-- test:deps-manual:start -->
```bash
# lhpc itself + fetch/TLS tools (nginx only if you want the WebGUI)
sudo apt install -y --no-install-recommends git python3 python3-venv python3-pip nftables nginx iw ca-certificates curl zstd gpg gpg-agent dbus-user-session
sudo apt install -y --no-install-recommends cmake liblgpio-dev build-essential libusb-1.0-0-dev  # daemon / RadioLib / Meshstick library
sudo apt install -y --no-install-recommends libncurses-dev                              # chat / voice (terminal)
sudo apt install -y --no-install-recommends libcodec2-dev libasound2-dev                # voice (ncurses terminal UI — no graphical packages)
sudo apt install -y --no-install-recommends socat                                       # kiss
sudo apt install -y --no-install-recommends python3-libgpiod python3-spidev            # reticulum (direct-SPI radio, no compiler needed)
sudo apt install -y --no-install-recommends libssl-dev libslirp0 meson ninja-build libglib2.0-dev libpixman-1-dev libslirp-dev zlib1g-dev libgcrypt20-dev   # meshcom (bridge + QEMU built headless from source)
sudo apt install -y --no-install-recommends libyaml-cpp-dev libuv1-dev libgpiod-dev libi2c-dev libusb-1.0-0-dev libulfius-dev libbluetooth-dev libjsoncpp-dev pkg-config   # meshtastic (built from source)
sudo apt install -y --no-install-recommends libgtk-3-dev libx11-dev python3-dev        # only with --with-gui (Voice GTK app, Sideband)

sudo systemctl disable --now nginx.service               # keep the package, disable the ROOT service
# small-RAM boards (<600 MB): a disk swapfile stops the meshtasticd/meshcom builds OOM-ing
sudo fallocate -l 768M /var/swap.lhpc && sudo chmod 600 /var/swap.lhpc && sudo mkswap /var/swap.lhpc
echo '/var/swap.lhpc none swap sw,pri=10 0 0' | sudo tee -a /etc/fstab && sudo swapon -a
printf 'dtparam=spi=on\ndtoverlay=spi0-0cs\n' | sudo tee -a /boot/firmware/config.txt   # SPI overlay · Pi only (PC: skip)
sudo usermod -aG spi,gpio "$USER"                        # → applied by the reboot in step 6 · Pi only (PC: skip)
```
<!-- test:deps-manual:end -->

The polkit rules (Reboot/Shut down, Network panel, Time page) and the clock packages are not in this list:
Apps → LoRaHAM Pi Control → Install → Dependencies has their commands while they are missing;
`lhpc doctor` prints them too, except the long clock set-up script. The USB setup (udev rule, `plugdev`)
is not in it either: the console's Hardware section gives it as one command.
</details>

## 5. Install lhpc

```bash
curl -fsSL https://raw.githubusercontent.com/makrohard/loraham-pi-control/main/install.sh -o install.sh && bash install.sh
#   or from a checkout: ./install.sh
#   options: --target <dir> · --no-service (skip the web service) · --no-path (skip the CLI symlink)
```

Everything but the `~/.local/bin/lhpc` link and the systemd user units lands under
`~/loraham-pi-control/` ([the runtime root](architecture.md#the-runtime-root)).
The install says whether the WebGUI runs; when it does not, it prints what to do.

<details><summary><em>Manual — clone / venv / bootstrap</em></summary>

```bash
mkdir -p ~/loraham-pi-control/src
git clone https://github.com/makrohard/loraham-pi-control.git ~/loraham-pi-control/src/loraham-pi-control
python3 -m venv --system-site-packages ~/loraham-pi-control/venv/lhpc
~/loraham-pi-control/venv/lhpc/bin/pip install --require-hashes --no-deps --ignore-installed -r ~/loraham-pi-control/src/loraham-pi-control/requirements.txt
~/loraham-pi-control/venv/lhpc/bin/pip install --no-deps --no-build-isolation -e ~/loraham-pi-control/src/loraham-pi-control
~/loraham-pi-control/venv/lhpc/bin/lhpc bootstrap --yes
mkdir -p ~/.local/bin && ln -sfn ~/loraham-pi-control/venv/lhpc/bin/lhpc ~/.local/bin/lhpc
export PATH="$HOME/loraham-pi-control/venv/lhpc/bin:$PATH"
lhpc self-update --repair-integration && lhpc webserver init && lhpc webserver start-service
```
</details>

## 6. Reboot

Applies the SPI overlay, the `spi`/`gpio` membership and the `PATH` with `lhpc` on it (without it:
`lhpc: command not found`).

```bash
sudo reboot
```

Reconnect SSH and start a fresh `tmux new -s lhpc`.

## 7. Configure

```bash
lhpc config operator --callsign YOURCALL  # optional; YOURCALL = your base callsign
lhpc hardware loraham                     # pick your radio setup from the catalog:
```

<details><summary><em>The hardware catalog — every <code>lhpc hardware</code> setup</em></summary>

<!-- test:hw-table:start -->
| `lhpc hardware …` | Board(s) | Bands → daemon preset |
|---|---|---|
| `loraham` | LoRaHAM dual-module (SX1278 + RFM95) | 433 → loraham, 868 → loraham |
| `uputronics` | Uputronics dual (CE0 433 + CE1 868) | 433 → uputronics-ce0, 868 → uputronics-ce1 |
| `uputronics-x` | Uputronics dual, crossed modules (CE0 868 + CE1 433) | 433 → uputronics-ce1, 868 → uputronics-ce0 |
| `uputronics-433` | Uputronics 433 (CE0) | 433 → uputronics-ce0 |
| `uputronics-868` | Uputronics 868 (CE1) | 868 → uputronics-ce1 |
| `waveshare-433` | Waveshare SX1262 (433) | 433 → waveshare-sx1262 |
| `waveshare-868` | Waveshare SX1262 (868) | 868 → waveshare-sx1262 |
<!-- test:hw-table:end -->

Uputronics: CE0 carries 433, CE1 carries 868 (`uputronics-x` for crossed modules). Meshtastic's CS and IRQ follow the
setup (CE0: CS 8, IRQ 25; CE1: CS 7, IRQ 16); set them by hand only for a board not listed here.
</details>

`lhpc hardware` alone prints the setup, the catalog and the radios (each one's type, band and USB port). Which
stacks inherit the callsign:
[identity](architecture.md#identity-and-callsigns).

## 8. The WebGUI — and reaching it from another machine

The install started it: **`https://127.0.0.1:8443/`** — no auth on loopback; the browser warns about
the self-signed CA. After `--no-service`:

```bash
lhpc self-update --repair-integration && lhpc webserver init && lhpc webserver start-service   # installs the units, then local-only, no auth
```

**From another machine**, five steps in this order (the certificate first: switching the policy
before your machine holds one locks you out). With the [access point](wifi-access-point.md),
include `10.42.0.0/24` and `10.42.0.1` throughout. Set the date first (`timedatectl`; if it is
wrong: `sudo date -u -s 'YYYY-MM-DD HH:MM' && sudo fake-hwclock save`, or Apps → LoRaHAM Pi Control →
Time); while the clock is
unsynchronised, tick **Accept unverified clock** ([clock gate](webserver.md#the-clock-gate)).

1. **Apps → LoRaHAM Pi Control → Webserver and mTLS proxy → Certificates → Client certificate → Issue client cert**
   — copy the one-time passphrase shown.
2. **… → Web Proxies All Stacks** — one policy for every stack UI (Access `lan`, Scheme `https`, Access
   mode `local-open-remote-auth`, Allowed CIDRs, Confirm `enable-remote`); it lists each stack's web UI on the
   radios of step 7, installed or not.
3. **… → LHPC Webserver** — Scheme, Access mode, Allowed CIDRs and Confirm as above, with **Bind** `0.0.0.0`;
   last, because it is the page you are working in. Its **IP SANs** must name every address you browse to (on
   an AP box add `10.42.0.1`), then re-issue the certificate
   ([why both](webserver.md#remote-exposure-runbook)):

   ```
   lhpc webserver tls-renew
   ```
4. **Apply the managed firewall** on the Pi: run the two commands the panel shows, once
   ([firewall](firewall.md#scenarios)).
5. **Apply** (the button, or `lhpc webserver apply`).

Commands, certificate import, public or auth-less exposure:
[remote exposure runbook](webserver.md#remote-exposure-runbook). Exposing nothing:
[SSH tunnel](ssh-tunnel.md).

## 9. Auto-install the stacks (CLI)

- **Zero 2W / low RAM:** the CLI below, with the console stopped during the builds
  ([Running on a Pi](maintenance.md#running-on-a-pi)).
- **Pi 5:** the WebGUI's **Auto-install** page works as well.

On the Pi, inside tmux:

```bash
tmux attach -t lhpc || tmux new -s lhpc   # on the Pi: the session from step 6, or a new one
lhpc auto-install --yes
```

daemon, meshtastic and meshcom install a prebuilt binary by default
([binary channel](provenance.md#the-binary-channel)); the rest build from source. Measured on a
Pi Zero 2W: ≈ 5 h with `--source pinned`. A re-run resumes
from what is compiled. Host tests and `--tx`: [auto-install](cli.md#auto-install).

<details><summary><em>Per-stack instead of everything</em></summary>

```bash
# daemon — LoRaHAM daemon, owns the radios (one process per radio); binary by default (no build step)
lhpc install daemon
#   from source instead:  lhpc install daemon --source pinned && lhpc build daemon

# chat — APRS/chat TUI
lhpc install chat
lhpc build chat

# voice — LoRa voice (terminal variant builds headless; the GTK app needs --with-gui)
lhpc install voice
lhpc build voice

# kiss — KISS TNC over TCP
lhpc install kiss
lhpc build kiss

# graywolf — APRS station (digipeater + iGate, own web UI); drives the radio through the KISS TNC,
#            so kiss and daemon come with it. The build step fetches the pinned upstream .deb.
lhpc install graywolf
lhpc build graywolf

# meshtastic — binary by default (no build step); source: ≈ 2¾ h Zero 2W (measured on v2.7.26)
lhpc install meshtastic
#   from source instead:  lhpc install meshtastic --source pinned && lhpc build meshtastic
#   (does not build at present, see below)

# meshcom — binary by default (no build step); source: ≈ 2 h Zero 2W (measured)
lhpc install meshcom
#   from source instead:  lhpc install meshcom --source pinned && lhpc build meshcom

# meshcore — MeshCore on openHop (chat node, repeater, or both)
lhpc install meshcore
lhpc build meshcore

# reticulum — RNS node (through the daemon, or SPI directly), plus NomadNet, LXMF and Sideband
#             (Sideband is a desktop app — it needs bootstrap-deps.sh --with-gui)
lhpc install reticulum
lhpc build reticulum
```

Meshtastic from source, pinned or Latest stable, does not build at present:
[Native build](stacks/meshtastic.md#native-build).

```bash
lhpc stack start <stack>@<rid>
lhpc status
lhpc stack stop <stack>@<rid>
```
</details>

The emulated MeshCom node boots for minutes after its start ([meshcom](stacks/meshcom.md#notes)).
Each step prints `[log] <component> -> tail -f <path>`; a quiet build, memory, an interrupted run:
[Running on a Pi](maintenance.md#running-on-a-pi).

## 10. Stack logins — created on a stack's first start

A stack with a login of its own creates it on its **first start** (**Apps → *stack* → Start**);
**Apps → *stack* → Password** then shows it with a copy button. Per stack:
[graywolf](stacks/graywolf.md), [meshcore](stacks/meshcore.md),
[meshcom](stacks/meshcom.md); the rule: [secrets and passwords](operations.md#secrets-and-passwords).

## Undo the system changes

`uninstall.sh` runs without root and leaves what `bootstrap-deps.sh` ([step 4](#4-install-dependencies)) changed in
the system, the installed packages too. LHPC keeps no record of what was there before it, so each step below stands on
its own: take it only if its condition fits this machine. Reboot after the last one; after it all of them count.

<!-- test:undo-bootstrap:start -->
- **Reboot, networks and clock without a password**, and the Time page's clock save unit. Only if no other LHPC on this
  machine uses them:
  ```bash
  sudo rm -f /etc/polkit-1/rules.d/49-lhpc-power.rules /etc/polkit-1/rules.d/49-lhpc-network.rules
  sudo rm -f /etc/polkit-1/rules.d/49-lhpc-clock.rules /etc/systemd/system/lhpc-clock-save.service
  ```
- **USB radios' udev rule.** Only if no other program opens the USB radio without root:
  ```bash
  sudo rm -f /etc/udev/rules.d/90-lhpc-usb-radio.rules
  ```
- **Swapfile.** Only if the memory is enough without it (`free -h`). The file and its `/etc/fstab` line go only when the
  swap is off:
  ```bash
  if awk '$1 == "/var/swap.lhpc" {on = 1} END {exit (!NR || on)}' /proc/swaps || sudo swapoff /var/swap.lhpc; then
    sudo sed -i '\|^/var/swap\.lhpc[[:space:]]|d' /etc/fstab && sudo rm -f /var/swap.lhpc
  fi
  ```
- **Wi-Fi power-save.** Only if an install over Wi-Fi turned it off and you want the system's default back. The file, which
  goes only if it is as the install wrote it:
  ```bash
  f=/etc/NetworkManager/conf.d/wifi-nopowersave.conf
  printf '[connection]\nwifi.powersave = 2\n' | cmp - "$f" && sudo rm "$f"
  ```
  And the setting in the Wi-Fi connection the install ran over (names: `nmcli connection show`), which counts on its own;
  if you had set a value there yourself, put that in place of `default`:
  ```bash
  sudo nmcli connection modify "<connection name>" wifi.powersave default
  ```
- **The system's own nginx.** Only if you run a site of your own with it:
  ```bash
  sudo systemctl enable nginx.service
  ```
- **A packaged `meshtasticd`.** Only if you installed that package and want its service back:
  ```bash
  sudo systemctl enable meshtasticd.service
  ```
<!-- test:undo-bootstrap:end -->
- **Groups** (`plugdev`, `spi`, `gpio`). Only if the account was not in the group before and nothing else needs it, for
  `spi`, as an example: `sudo gpasswd -d "$USER" spi`.
- **SPI (Pi only).** Only if nothing else uses SPI: remove the lines `--spi-mode` added to `/boot/firmware/config.txt`
  (`dtparam=spi=on`, with `soft-cs` also `dtoverlay=spi0-0cs`).
- **Clock packages and the GPS time source:** [Clock](operations.md#clock), "Turning it off".
- **Lingering**, switched on by `install.sh`. Only if no other service of the account runs without a login:
  `loginctl disable-linger "$USER"`.
