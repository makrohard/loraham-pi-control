# Install on a PC

LHPC on a Linux PC (x86_64) with a [USB stick](usb-radios.md), from an installed system to running stacks. You
sit at the PC: every step runs in a terminal there, as your own user with sudo rights.

## Contents

- [1. Supported systems](#1-supported-systems)
- [2. Check what will be installed](#2-check-what-will-be-installed)
- [3. Install dependencies](#3-install-dependencies)
- [4. Install lhpc](#4-install-lhpc)
- [5. Reboot](#5-reboot)
- [6. Install the stacks](#6-install-the-stacks)
- [7. The WebGUI](#7-the-webgui)
- [8. The radio](#8-the-radio)
- [Firewall](#firewall)
- [How this page is tested](#how-this-page-is-tested)

## 1. Supported systems

Debian 13 and Ubuntu 26.04 on amd64, a server or cloud install. On another distribution `bootstrap-deps.sh` warns
and goes on. On Debian 13 and Ubuntu 26.04 the daemon, Meshtastic and MeshCom default to
[prebuilt binaries](provenance.md#the-binary-channel); on other targets these three default to source builds. A PC has no SPI bus: Meshtastic's and Reticulum's `spi` backend do not run on it
([doctor](cli.md#doctor) lists them). Meshtastic on the `daemon` backend is allowed on a PC: step 6 installs it as a
prebuilt binary (tested on Debian 13, see [How this page is tested](#how-this-page-is-tested)).

## 2. Check what will be installed

Refresh the package lists (a fresh cloud image has none or only some), install curl (Debian 13 under WSL has none)
and fetch the dependency script:

```bash
sudo apt-get update
sudo apt-get install -y --no-install-recommends ca-certificates curl
curl -fsSL https://raw.githubusercontent.com/makrohard/loraham-pi-control/main/bootstrap-deps.sh -o bootstrap-deps.sh
```

Then simulate the script's package set (the simulation is read-only; exit codes: [deps](cli.md#deps)):

```bash
bash bootstrap-deps.sh --dry-run
```

## 3. Install dependencies

```bash
sudo bash bootstrap-deps.sh --spi-mode skip
```

What it does beyond apt: the list under [Pi install step 4](install-pi.md#4-install-dependencies). The USB radios'
udev rule and `plugdev` come from here. To take it back: [Undo the system changes](install-pi.md#undo-the-system-changes).

## 4. Install lhpc

```sh
curl -fsSL https://raw.githubusercontent.com/makrohard/loraham-pi-control/main/install.sh -o install.sh && bash install.sh
```

As [Pi install step 5](install-pi.md#5-install-lhpc). The install starts the WebGUI and says whether it
runs; when it does not, it prints what to do.

<details><summary><em>By hand instead</em></summary>

The same steps one by one; the last line installs the WebGUI's units.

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

## 5. Reboot

Applies the `plugdev` membership to the user services that start the stacks, and the `PATH` with `lhpc` on it.

```bash
sudo reboot
```

## 6. Install the stacks

Which stacks come as prebuilt binaries: [Supported systems](#1-supported-systems). This takes a while.

```bash
lhpc auto-install --yes
lhpc status
```

## 7. The WebGUI

The install started it on `https://127.0.0.1:8443/`. Check that it answers:

```bash
code=$(curl -fsS -k -o /dev/null -w '%{http_code}' https://127.0.0.1:8443/)
test "$code" = 200
echo "WebGUI answers $code"
```

Open it in the browser on the PC. From another machine: [Pi install step 8](install-pi.md#8-the-webgui--and-reaching-it-from-another-machine).
The PC as a Wi-Fi access point: [Wi-Fi](wifi-access-point.md#an-access-point-on-a-pc-or-a-desktop-box).

## 8. The radio

Plug the stick in and add it on the console's *Add Hardware* page ([Adding a stick](usb-radios.md#adding-a-stick));
step 3 did the USB setup. [Which stacks a stick runs](usb-radios.md#which-stacks-a-stick-runs) lists the stacks per
stick.
Meshtastic runs on a stick from its published binary, as on a Pi (the start is proven on Debian 13):
[Backends](stacks/meshtastic.md#backends).

## Firewall

LHPC's managed firewall is nftables ([Firewall](firewall.md)); Ubuntu's ufw stays as it is.

## How this page is tested

CI runs every `bash` block of this page in order on fresh Debian 13 and Ubuntu 26.04 guests
([maintenance](maintenance.md#what-ci-enforces), the `install-pc` workflow).
