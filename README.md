# LoRaHAM Pi Control (`lhpc`)

`lhpc` turns a Raspberry Pi or a Linux PC with a LoRa radio into a working LoRa station. It installs the
stacks you choose, licence-free mesh networks as well as amateur-radio applications, from tested
versions or the latest upstream, and sets them all up from one place. It starts them in the right order,
hands each radio to one stack at a time, and tells you when an update is out. You control everything
from a web interface, also on your phone, or from the command line.

**Where to start:**

- **A Raspberry Pi with a [LoRa HAT or USB stick](#hardware)?**\
  Take the Pi image: Raspberry Pi OS with LHPC and every stack installed and built; its first boot configures
  the box and reads an optional `lhpc-config.txt` from the boot partition. Proven: desktop image on a Pi 5,
  headless image on a Pi Zero 2W.

  > ### → [Raspberry Pi Image](https://github.com/makrohard/loraham-images) · [Pi Install](docs/install-pi.md)

- **A PC (x86) with a [USB stick](#hardware)?**\
  Take the PC image: boot it in a VM and pass a [USB radio](docs/usb-radios.md) through to it. Debian 13,
  headless: the WebGUI and the stacks are used through the browser.

  > ### → [PC image](https://github.com/makrohard/loraham-images/blob/main/docs/install-pc-image.md) · [Install on a PC](docs/install-pc.md)

- **No hardware?**\
  Try it in your browser or in the test lab:

  > [![Live demo](https://img.shields.io/badge/%E2%96%B6%20Live%20demo-in%20your%20browser-2ea44f)](https://makrohard.github.io/loraham-pi-control/)
  > — the real WebGUI in your browser, simulated via Pyodide. **No sign-in.**
  >
  > [![Open in GitHub Codespaces](https://github.com/codespaces/badge.svg)](https://codespaces.new/makrohard/loraham-pi-control?quickstart=1)
  > — the test lab: real stack processes against simulated hardware. **Needs a (free) GitHub
  > account**; or run it on your own PC with one Docker or Podman line, no account.
  > See [`docs/testlab.md`](docs/testlab.md#quick-start).
  >
  > Or build your own radio: [DIY USB LoRa stick](docs/usb-lora-diy-build.md).

<br>

**⚠️📜🛜 Amateur radio:**

- Some of the hardware, frequencies and stacks need an amateur-radio licence to operate (the Free to use column
  under [Stacks](#stacks)).
- You are responsible for complying with your local regulations.

## Contents

- [Hardware](#hardware)
- [Stacks](#stacks)
- [Install](#install)
- [Configure & run stacks](#configure--run-stacks)
- [After it runs](#after-it-runs)
- [Troubleshooting](#troubleshooting)
- [Documentation](#documentation)

## Hardware

Any Raspberry Pi HAT whose radio is an **SX1276**, **SX1278** or **SX1262** wired **directly to the
Pi's SPI bus** — `lhpc` drives the chip itself, so there is no LoRaWAN concentrator, no serial (UART)
radio and no RNode firmware in between. Three HATs ship with a ready-made hardware preset:

<p>
<a href="https://www.loraham.de/produkt/loraham-pi/"><img src="docs/img/readme/hw-loraham.jpg" width="240" alt="LoRaHAM Pi HAT"></a>
<a href="https://store.uputronics.com/products/raspberry-pizero-loratm-expansion-board"><img src="docs/img/readme/hw-uputronics.jpg" width="240" alt="Uputronics Raspberry Pi Zero LoRa Expansion Board"></a>
<a href="https://www.waveshare.com/sx1262-lorawan-hat.htm"><img src="docs/img/readme/hw-waveshare.jpg" width="240" alt="Waveshare SX1262 LoRaWAN/GNSS HAT"></a>
</p>

- **LoRaHAM Pi HAT** — the [LoRaHAM project's](https://www.loraham.de/produkt/loraham-pi/) own
  dual-module board (SX1278 for 433 MHz + RFM95 for 868 MHz).
- **Uputronics Raspberry Pi Zero LoRa Expansion Board**
  ([Uputronics](https://store.uputronics.com/products/raspberry-pizero-loratm-expansion-board))
  — RFM95/RFM98; one board for a single band, or two stacked for dual-band (CE0 = 433 MHz,
  CE1 = 868 MHz).
- **Waveshare SX1262 LoRaWAN/GNSS HAT**
  ([Waveshare](https://www.waveshare.com/wiki/SX1262_XXXM_LoRaWAN/GNSS_HAT)) — 433M and 868M
  variants.

Three USB sticks on a CH341 bridge are supported as well ([USB radios](docs/usb-radios.md)):

<p>
<a href="https://www.elecrow.com/meshstick-usb-to-spi-sx1262-tcxo-lora-usb-stick-usb-plug-and-play-meshtastic-lora-mesh-node.html"><img src="docs/img/readme/hw-meshstick.jpg" width="240" alt="ELECROW Meshstick"></a>
<a href="https://pine64.org/documentation/Pinedio/USB_adapter/"><img src="docs/img/readme/hw-pinedio.jpg" width="240" alt="PINE64 USB LoRa adapter"></a>
<a href="docs/usb-lora-diy-build.md"><img src="docs/img/readme/hw-diy.jpg" width="240" alt="The self-built CH341A stick"></a>
</p>

- **ELECROW Meshstick** ([ELECROW](https://www.elecrow.com/meshstick-usb-to-spi-sx1262-tcxo-lora-usb-stick-usb-plug-and-play-meshtastic-lora-mesh-node.html))
  — SX1262, 868 MHz.
- **PINE64 USB LoRa adapter** (PineDio, [PINE64](https://pine64.org/documentation/Pinedio/USB_adapter/))
  — SX1262, 868 MHz.
- ***Build your own:*** a CH341A stick with an RFM98PW, SX1276/78 or SX1262 —
  **[step-by-step build guide](docs/usb-lora-diy-build.md)**.

Other boards with those chips: choose the preset whose wiring matches
([catalog](docs/cli.md#hardware)); they are not validated here.

## Stacks

| | Stack | Free to use | What it is | Docs |
|:---:|---|:---:|---|---|
| <img src="docs/img/readme/logo-loraham.png" height="32" alt="LoRaHAM"> | `daemon` | | LoRaHAM daemon — owns the radios, one process and socket set per radio | [daemon](docs/stacks/daemon.md) |
| <img src="docs/img/readme/logo-meshtastic.png" height="48" alt="Meshtastic"> | `meshtastic` | ✅ | Rootless `meshtasticd`: drives an SPI radio directly, or any radio through the LoRaHAM daemon | [meshtastic](docs/stacks/meshtastic.md) |
| <img src="docs/img/readme/logo-meshcore.png" height="64" alt="openHop and MeshCore"> | `meshcore` | ✅ | MeshCore on openHop — chat node and/or repeater | [meshcore](docs/stacks/meshcore.md) |
| <img src="docs/img/readme/logo-reticulum.png" height="48" alt="Reticulum"> | `reticulum` | ✅ | Reticulum node: through the LoRaHAM daemon (any radio) or driving an SPI radio directly | [reticulum](docs/stacks/reticulum.md) |
| <img src="docs/img/readme/logo-meshcom.png" height="48" alt="ICSSW"> | `meshcom` | 📜🛜 | MeshCom firmware in QEMU, bridged to the daemon | [meshcom](docs/stacks/meshcom.md) |
| <img src="docs/img/readme/logo-graywolf.png" height="48" alt="graywolf"> | `graywolf` | 📜🛜 | Graywolf APRS station (web UI, digipeater, iGate) | [graywolf](docs/stacks/graywolf.md) |
| | `kiss` | | KISS TNC over TCP (graywolf, xastir, YAAC …) | [kiss](docs/stacks/kiss.md) |
| <img src="docs/img/readme/logo-loraham.png" height="32" alt="LoRaHAM"> | `chat` | 📜🛜 | APRS/chat TUI (local or over SSH) | [chat](docs/stacks/chat.md) |
| <img src="docs/img/readme/logo-loraham.png" height="32" alt="LoRaHAM"> | `voice` | 📜🛜 | LoRa voice — GTK app on desktop, ncurses terminal headless | [voice](docs/stacks/voice.md) |

✅ no licence needed, within the ISM limits (frequency, power, duty cycle)\
📜🛜 amateur-radio licence needed, no encryption

Daemon-backed stacks start the daemon automatically; with backend `spi`, Meshtastic and Reticulum
drive the radio themselves and cannot share it with the daemon (`lhpc` refuses the conflict).
Position (GPS) is one global source with a per-stack switch: [GPS](docs/gps.md).

## Install

- Raspberry Pi, ready-made image: [Raspberry Pi Image](https://github.com/makrohard/loraham-images)
- Raspberry Pi, by hand: [Pi Install](docs/install-pi.md)
- Linux PC (x86): [PC image](https://github.com/makrohard/loraham-images/blob/main/docs/install-pc-image.md) ·
  [install on a PC](docs/install-pc.md)

## Configure & run stacks

*Home* shows one card per enabled radio ("<name> (<rid>, <band> MHz)": a USB radio's stick (green when its stick is
plugged in, its port on hover; red when a start would be refused for its stick, the reason on hover), its daemon's
state, Stop daemon, Radio config, Daemon log and its RF logs, each running stack's heading linking its RF log and each
component with a working web UI linking to it; a daemon running without a listed radio gets its own card with Stop),
the banners (*Needs attention* among them), the Webserver box and the System box; the radios' list is under
*Apps › Daemon › Hardware*. *Apps* has one row per installed stack: Settings, Start/Stop, logs, Password. The console:
[operations](docs/operations.md#operating-the-console).

<details><summary><em>The same from the CLI</em></summary>

```bash
lhpc status                        # what's running (read-only)
lhpc config <stack>                # list the stack's options and current values
lhpc config chat call YOURCALL-10 # set one option (YOURCALL-10 = your callsign+SSID)
lhpc config <stack>@<rid> <param> <value>         # one instance's value (its radio's)
lhpc stack start|stop|restart <stack>@<rid>       # plans + confirms; --yes to skip the prompt
lhpc stack stop daemon@r1                         # stop one radio's daemon only
lhpc logs <target>                 # tail a component log
lhpc rflog <stack>@<rid>          # tail an instance's RF log (what the radio heard and sent)
lhpc rflog <stack>@<rid> --decrypt # the same, decoded with the keys on this box (encrypted stacks)
lhpc doctor                        # environment / dependency checks
lhpc test <stack> [--tx] --yes     # --tx: antenna required; obey RF limits
```

Full reference: [`docs/cli.md`](docs/cli.md); the RF rules: [TX safety](docs/operations.md#tx-safety).
</details>

## After it runs

### Wi-Fi access point

A box with an `lhpc-ap` NetworkManager profile gets the WebGUI's **Network** panel: join a WLAN
from the browser, with the box's own access point as fallback. Creating the profile:
[`docs/wifi-access-point.md`](docs/wifi-access-point.md).

### Autostart

A default install starts the WebGUI at boot, and the stacks running before a reboot come back
([boot restore](docs/operations.md#not-a-supervisor)); switch: `lhpc autostart on|off`.

### Updating

**Apps → LoRaHAM Pi Control → Install → LHPC-Update → Check for updates → Update now**, or
`lhpc self-update --apply`. Backup and mechanism: [self-update](docs/deployment.md#self-update).

## Troubleshooting

| Symptom | Cause | What to do |
|---|---|---|
| `lhpc: command not found` after install | you are on your own machine, not on the Pi — `lhpc` only exists on the box | `ssh <user>@<host>` first, then run it there |
| `lhpc: command not found` on the Pi | PATH not applied | reboot ([step 6](docs/install-pi.md#6-reboot)), or open a new login shell |
| a build looks stalled, is OOM-killed, or the board drops off the network | RAM and Wi-Fi pressure on a small board | [Running on a Pi](docs/maintenance.md#running-on-a-pi) |
| "optional deps missing" on a headless box | GUI components skipped by design | ignore, or `--with-gui` |
| WebGUI unreachable from another machine | not exposed / firewalled | [step 8](docs/install-pi.md#8-the-webgui--and-reaching-it-from-another-machine); [firewall](docs/firewall.md) |
| SSH dropped **during install**, run stopped | the run got SIGHUP; detached build steps may continue | re-run `lhpc auto-install` (it resumes); use tmux ([step 2](docs/install-pi.md#2-first-ssh-login--with-tmux-on-wi-fiheadless-boxes)) or a USB-LAN adapter. Running stacks survive a drop |
| a source install reports "GitHub clone failed" | the clone or the checkout of the pinned commit gave up | reason at the end of `logs/adopt-<component>.log` (`[fail] <step>: …`); re-run the install |
| `auto-install` refuses to start after an interrupted run | leftover run markers | recover it: [auto-install](docs/cli.md#auto-install) |
| a binary-installed stack fails to start; `lhpc logs <stack>` shows `error while loading shared libraries` | a runtime library the binary links was removed after install | `lhpc install <stack> --source binary --yes` (it names the missing packages of the binary it would install) |

## Documentation

Every doc, grouped by task: [`docs/README.md`](docs/README.md).
