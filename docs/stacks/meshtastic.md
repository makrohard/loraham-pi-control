# Stack: Meshtastic

Rootless `meshtasticd` on its radio's band (868 or 433 MHz), per radio either **through the LoRaHAM daemon** (backend
`daemon`, any radio) or **driving the RF95 directly over SPI** (backend `spi`, SPI radios only): [Backends](#backends).
`lhpc` starts and stops it as a user process — no sudo, no systemd.

| | |
|---|---|
| Components | `meshtastic` (main) · `meshtastic-bridge` (backend `daemon`'s link to the daemon) · `meshtastic-gps` (feed, admitted by the global GPS plan) · `meshtastic-web` (the browser UI, [its own selectors](../provenance.md#the-web-client)) · `meshtastic-cli` (on-demand, `lhpc meshtastic …`) |
| Source / pin | `src/meshtastic-firmware` ← `meshtastic/firmware`, a managed git source: pinned builds the manifest pin (a `develop` pre-release, also published as the binary), stable builds upstream's latest release, `dev` builds the `develop` tip |
| Run | `build/tools/meshtasticd/meshtasticd -c <runtime>/config/files/<rid>/meshtasticd.yaml -d <runtime>/state/<rid>/meshtasticd` |
| Endpoints | TCP API `:4403` · web UI `:9443` on r1, each + 133 per further radio (r2: 4536 / 9576), written into the instance's config (`General.APIPort`, `Webserver.Port`) (HTTPS; rootless cannot bind 443) — both bind all interfaces with no auth; containment: [firewall](../firewall.md#what-actually-listens) |
| Config | `<runtime>/config/files/<rid>/meshtasticd.yaml`, one per instance, regenerated from `lhpc/data/bases/meshtasticd.yaml` at every start (LoRa pins from the radio's board preset, else its band; web root, TLS paths, log level) |
| Artifacts | `build/tools/meshtasticd/meshtasticd`, the web UI at `build/tools/meshtastic-web/web`, the managed CLI venv `build/tools/meshtastic-cli/.venv` (`meshtastic==2.7.11`, `pycryptodomex==3.23.0` for the RF-log decoder) |
| Resources | backend `spi`: `loraham.radio.{radio:868}` + `{radio:433}` exclusive · `spi.bus.0.unlocked` exclusive; backend `daemon`: `loraham.daemon-socket.{radio:868}` + `{radio:433}` consumer, the bridge's `tcp.port.<bridge>` exclusive (24380 on r1, + 133 per further radio) · both: `tcp.port.<api>` + `.<web>` exclusive (4403 / 9443 on r1) |
| System | both backends: the packaged root `meshtasticd.service` must be disabled (`sudo systemctl disable --now meshtasticd`) · backend `spi`: `/dev/spidev0.0` (soft chip selects) or `/dev/spidev0.0`/`0.1` (kernel chip selects, [deps](../cli.md#deps)), `spi` + `gpio` group membership |
| Install channel | **binary** by default (then the web client, `binary`, in the same run); `--source pinned\|dev\|stable` builds natively. Policy: [provenance](../provenance.md#the-binary-channel) |

## Contents

- [Settings](#settings)
- [Backends](#backends)
- [Native build](#native-build)
- [Position (GPS)](#position-gps)
- [Command line (`lhpc meshtastic`)](#command-line-lhpc-meshtastic)
- [Notes](#notes)
- [Conflicts](#conflicts)

## Settings

| param | default | notes |
|---|---|---|
| `region` | `EU_868` (433: `EU_433`) | LoRa region — required for TX; applied after start (a failed push fails the start) |
| `node_name` / `node_short` | *(empty)* | the node's own names (39 / 4 UTF-8 bytes), never the operator callsign; the start is refused until both are set ([architecture](../architecture.md#identity-and-callsigns)) |
| `backend` | `daemon` (an unsaved SPI radio: `spi`) | how meshtasticd reaches the radio: [Backends](#backends); takes effect at the next start |
| `max_power` | `17` | backend `spi`: TX power cap in dBm (1–20), written to the YAML (`Lora.RF95_MAX_POWER`), so it holds from the first frame; the node's own `lora.tx_power` never exceeds it. 20 dBm: `lhpc config meshtastic@<rid> max_power 20`, then restart |
| `use_gps` | `on` | use the global position source |
| `rf_log` | `on` | `logs/<rid>/rf-meshtastic.log` — meshtasticd's own trace file (`Logging.TraceFile`): one JSON line per packet; a build of `develop` (the binary, the pinned build, the dev lane) also writes the node's other trace-level lines there (at each start its file list), which the log page shows as raw lines. Decrypt ([maintenance](../maintenance.md#rf-logs)) reads the peers' keys from `prefs/nodes.proto`, which meshtasticd saves with a delay (a key learned within a minute of the last save waits for the next), so a direct message can show `no-key` while `lhpc meshtastic --nodes` already lists the key |
| `loglevel`, `max_nodes`, `ble`, `mqtt`, `cs`, `irq`, `reset`, `busy`, `ssl_key`, `ssl_cert`, `web_root` | advanced | YAML keys (`cs`, `irq`, `reset`, `busy`: backend `spi` only). `cs`/`irq` default 7/16 (868) and 8/25 (433); `reset`/`busy` are omitted when empty — the Uputronics RF95 boards have neither line, and BCM 6/13 are the daemon's LEDs |
| `data_socket` / `conf_socket` | `/tmp/loraf-<rid>.sock` / `/tmp/loraconf-<rid>.sock` | advanced, backend `daemon`: the bridge's link to the instance's radio daemon |

Region, GPS mode and fixed position are device settings applied through the managed CLI after start;
the node identity goes last, through LHPC's script on the same managed Meshtastic library, which waits
for the node's replies (post-start steps, re-runnable with `lhpc stack poststart meshtastic@<rid>`).
meshtasticd reboots about 7 s after the GPS mode and node identity writes; the script returns once that reboot is
over and the API port accepts again, so start reports ready after it.
The web port is derived, not settable: 9443 on r1, + 133 per further radio; it serves HTTPS only. Upstream meshtastic/web #1464 makes the Add
Connection dialog default a local address to HTTP in Chromium-based browsers; if it shows HTTP, switch it to HTTPS
for this box.

A hand edit of the generated YAML is lost at the next start; change a setting with
`lhpc config meshtastic@<rid> <param> <value>` or the stack's Settings (effective at the next start).

## Backends

- **`daemon`** (the default; any radio of the list): the YAML says `Lora.Module: transparent`, and meshtasticd's
  transparent radio connects to its bridge (`meshtastic-bridge`, `TransparentDevice: 127.0.0.1:<bridge port>`), which
  sends and receives through that radio's LoRaHAM daemon; the bridge's TX power ceiling is the POWER of the stack's
  **Daemon radio parameters** panel ([daemon](daemon.md#radio-parameters)), whose radio rows the bridge sets.
  LHPC sets the region and that ceiling, meshtasticd its modem preset; the bridge applies both to the radio.
  It needs a meshtasticd build with transparent radio: the binary, the pinned build or the dev lane; on Latest stable
  the start is refused, naming that. From Latest stable, the switch to the binary is one command:

  ```
  lhpc update meshtastic --source binary --yes
  ```
- **`spi`** (SPI radios only): meshtasticd drives the RF95 itself (`Module: RF95`, the pins, `RF95_MAX_POWER`), as
  before; on a USB radio the save and the start are refused.

A USB radio runs `daemon`, its only backend. An unsaved SPI radio's backend is decided at its first start on a build
with transparent radio (the binary has it) while it is stopped (a restart of the running instance keeps `spi`): it is then saved `daemon`.
Until then it runs `spi` (what earlier versions ran). `lhpc config meshtastic@<rid> backend spi` keeps `spi`, before or
after the first start; the web form keeps a choice made after the first start (before it, the shown `spi` saves
nothing). A running instance's backend is not changed: stop it, save, start it (here to `spi`; `daemon` the other way):

```
lhpc stack stop meshtastic@<rid> --yes
lhpc config meshtastic@<rid> backend spi
lhpc stack start meshtastic@<rid>
```

On a binary install the install also fetches the bridge for the daemon backend at its release pin and builds it:

```
lhpc install meshtastic --yes
```

A later release's update moves the bridge to that release's pin when it changed, and builds it when it moved or is
not built:

```
lhpc update meshtastic --yes
```

A failed bridge build keeps Meshtastic installed and names its retry:

```
lhpc build meshtastic-bridge --yes
```

## Native build

`meshtasticd` is built with upstream's **`native`** PlatformIO environment — not `native-tft`
(the OBS package's), which links X11/libinput/xkbcommon for an on-device UI. Steps: a managed PlatformIO 6.1.19 venv → `pio run -e
native` → the **link gate** (`meshtastic-link-gate.sh`: `readelf -d` + `ldd` must show no SDL, X11,
Wayland, Mesa/GL, LLVM, PulseAudio, ALSA, libinput, xkbcommon or GTK; fail-closed) → the CLI venv.
The stack's build then installs the **web client** as its own component on its recorded line
([the web client](../provenance.md#the-web-client)) — by default the meshtastic/web release LHPC pins by
version and sha256 (`meshtastic-web-assets.sh`, verified on every install,
independent of the firmware's `bin/web.version`, which is upstream's ESP32 last-known-good). The completion marker lives in the checkout and
is written after the last step, so an updated checkout reads *Build required to start* until rebuilt. A
native build takes about 2¾ h on a Pi Zero 2W.

The CLI and decoder versions are recorded beside the marker (`build_inputs`), so moving either
offers a rebuild; the stack still starts. A binary-channel box is pointed at
`lhpc install meshtastic --source binary --yes`. Moving these pins:
[maintenance](../maintenance.md#moving-a-pin).

## Position (GPS)

Position comes from the global setting ([GPS](../gps.md)); `use_gps` only opts this node in or out.

- **gpsd** — the `meshtastic-gps` feed presents the stream as a serial device, because
  meshtasticd reads only `GPS: SerialPath:`. Expect ~37 s of `No GNSS Module` warnings while it
  probes for a chip.
- **nmea** — meshtasticd reads the receiver directly (no probe delay); gpsd must not also own it.
- **fixed** — the node's own fixed-position support (`--setlat/--setlon/--setalt`); no feed.
- **off** — `position.gps_mode = NOT_PRESENT` and `--remove-position`, so a stored fixed position
  never keeps beaconing.

## Command line (`lhpc meshtastic`)

`lhpc meshtastic <args>` runs the managed Meshtastic CLI against this box's node — a guarded
passthrough (`lhpc meshtastic --help` shows the upstream reference). With two instances running, name one:
`lhpc meshtastic@r2 --info` talks to meshtastic@r2's node (its port, 4403 + 133 × (n − 1)). The Dashboard lists it as the
on-demand component *Meshtastic CLI*; it is never auto-started.

```text
lhpc meshtastic --info · --nodes · --sendtext "hello" · --dest '!12345678' --sendtext "hi" --ack · --listen
```

- Transport selectors (`--host`, `--tcp`/`-t`, `--port`/`--serial`/`-s`, `--ble`/`-b`,
  `--ble-scan`) are refused: the connection is fixed to the local node.
- LHPC-owned local settings are refused with a pointer to their LHPC setting: region
  (`lhpc config meshtastic@<rid> region <value>`); owner name/short (incl. `--set-ham`) → `node_name` /
  `node_short`; GPS mode and fixed position → `lhpc gps`. A remote `--dest` is unrestricted.
- `--configure`/`--import-config` and the channel-URL setters (`--seturl`/`--ch-set-url`/
  `--ch-add-url`) run, then LHPC re-asserts and verifies region/name/GPS; if it cannot, the
  command exits non-zero and names `lhpc stack poststart meshtastic@<rid>`.
- The three `--factory-reset*` flags warn and ask (`--yes` skips); afterwards
  `lhpc stack poststart meshtastic@<rid>` re-applies the managed settings.
- Node operations need the running stack; `--help`, `--version`, `--support`, `--test` do not.

## Notes

- A freshly reset node cannot be direct-messaged until node info has been exchanged (the
  firmware rejects a channel-encrypted DM with `NO_CHANNEL`; broadcasts are unaffected). Every
  start's post-start step re-applies the owner, and the firmware may log a node-info then; its boot
  node-info check follows about 30 s after start. Both pass the firmware's node-info throttle
  (10 minutes by default), so "Skip send NodeInfo since we sent it <600s ago" means one was
  generated, not that it went over the air — a logged node-info is not proof of a transmission.
  (That line and "Started Tx"/"Completed sending" are DEBUG: `lhpc config meshtastic@<rid> loglevel debug`.)
- Each node has its own MAC, meshtasticd's device id: r1's is the host's Bluetooth MAC (its YAML sets no
  `MACAddress`); on a host without a Bluetooth adapter (a VM, a PC without Bluetooth) r1's comes from the machine-id
  like the further radios. Each further radio's YAML sets `General.MACAddress` to a MAC derived from the box's
  `/etc/machine-id` and the radio id, so two radios of one box are two nodes. The node number: the
  binary, the pinned build and the dev lane set it from the node's key at every start; Latest stable keeps the one in
  its state and, when it has none, picks one from the MAC, so a node moved from Latest stable gets a new number once.
- A new image, `lhpc clean meshtastic --purge` or a deleted `state/<rid>/meshtasticd` gives the node a
  new key. After a purge or a deleted state the node keeps its MAC and picks its node number again; a new image keeps
  r1's MAC on a host with Bluetooth and, with its new machine-id, gives the others new MACs.
  A peer that stored the old key drops node-info carrying the new one, so direct messages fail both
  ways (`PKI_UNKNOWN_PUBKEY`, `NO_CHANNEL`) while broadcasts on a shared channel work. On the peer,
  remove the node (`meshtastic --remove-node '!<node id>'`); it learns the new key from the next
  node-info.
- The `gpiochip` is not hard-coded in the YAML base: the Pi Zero 2W header is `gpiochip0`; a Pi 5
  puts it on another chip — add a per-pin `gpiochip:` only if your kernel needs it.
- The web TLS certificate is generated into the writable data dir (`state/<rid>/meshtasticd/ssl`).

## Conflicts

Backend `spi`:

- Claims `loraham.radio.<band>` exclusively: not with the daemon on that band (so not with
  kiss/graywolf/chat/voice/meshcom on 433, meshcore on 868), and not with reticulum on that band.
- `spi.bus.0.unlocked`: `meshtastic + reticulum` is refused on any band pair
  ([architecture](../architecture.md#radios-bands-and-resource-claims)).

Backend `daemon`: a client of its radio's daemon (`loraham.daemon-socket.<radio>` consumer), beside that radio's other
daemon clients; only its TCP ports and its bridge's are its own.
