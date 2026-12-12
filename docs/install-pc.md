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
and goes on. A PC has no SPI bus: Meshtastic's and Reticulum's `spi` backend do not run on it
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
udev rule and `plugdev` come from here.

## 4. Install lhpc

```sh
curl -fsSL https://raw.githubusercontent.com/makrohard/loraham-pi-control/main/install.sh -o install.sh && bash install.sh
```

As [Pi install step 5](install-pi.md#5-install-lhpc). The install starts the WebGUI; when it cannot (no user
systemd), it prints the commands that do.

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

The daemon, Meshtastic and MeshCom come as prebuilt binaries; the rest is built from source. This takes a while.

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

## 8. The radio

Plug the stick in and add it on the console's *Add Hardware* page ([Adding a stick](usb-radios.md#adding-a-stick));
step 3 did the USB setup. [Which stacks a stick runs](usb-radios.md#which-stacks-a-stick-runs) lists the stacks per
stick.
Meshtastic runs on a stick from its published binary, as on a Pi (the start is proven on Debian 13):
[Backends](stacks/meshtastic.md#backends).

## Firewall

LHPC's managed firewall is nftables ([Firewall](firewall.md)); Ubuntu's ufw stays as it is.

## How this page is tested

`.github/doc-run/doc-run.sh` runs every `bash` block of this page in order on a fresh Debian 13 and Ubuntu 26.04
cloud image (the `install-pc` workflow), each block in its own login shell. Its one deviation in the commands: the
commit under test in place of `main` in the raw URL, and `git reset --hard <commit>` after the clone line. Step 4's
`install.sh` line is not a `bash` block, so the run installs by hand (*By hand instead*). A block
that is exactly `sudo reboot` is run as a reboot the script waits for. Before the first block that runs apt and
before the block that runs pip, it fetches the packages and wheels those blocks download, with the lanes' transfer
backoff ([testlab.md](testlab.md#running-the-verification-lanes)); the blocks then run as written: apt finds the
package archives in its cache (its `apt-get update` still runs, with a short network timeout), and pip reads only
those wheels. A download that ran out on the network or the
server reads `EXTERNAL-UNAVAILABLE`; any other failure is `DOC-RUN-FAILED`, never a pass.

The run concludes as its Debian 13 job: an Ubuntu 26.04 red does not turn it red. Read the Ubuntu job by itself:

```sh
gh run view <run-id> --json jobs --jq '.jobs[]|select(.name=="doc-run (ubuntu2604)")|.conclusion'
```

The guest has no radio, so the run starts no radio stack. Each stack's start on Debian 13 is testlab's PC check
([testlab.md](testlab.md#the-x86-leg)).
