# Stack: MeshCom (QEMU)

Unmodified MeshCom firmware running headless under QEMU, bridged to the LoRaHAM daemon on
433 MHz. The firmware has no real radio (`EXTERNAL_RADIO`); channel access is the daemon's, in
**MANAGED** mode (the bridge also sets `TXMODE=MANAGED` on connect). Start order: daemon → bridge
→ GPS feed → QEMU.

| | |
|---|---|
| Components | `meshcom-bridge` · `meshcom-gps` (position feed, admitted by the global GPS plan) · `meshcom-gps-relay` (test fixture) · `meshcom-qemu` (main) · `meshcom-firmware` (the PlatformIO image, cloned by ref during the build) |
| Source / pin | `src/meshcom-qemu-raspi` ← `makrohard/meshcom-qemu-raspi` (run/build/setup scripts + the QEMU overlay) · `src/meshcom-loraham-bridge` ← `makrohard/meshcom-loraham-bridge` · firmware `icssw-org/MeshCom-Firmware` branch `dev`, pinned by commit |
| Bridge | `build/meshcom-loraham-bridge --bind 127.0.0.1 --port <port> --backend loraham --data-socket <runtime>/state/loraham/loraf-<rid>.sock --conf-socket <runtime>/state/loraham/loraconf-<rid>.sock [--password-file …] --ping-interval-ms 30000 --pong-timeout-ms 90000 --rflog on --rflog-path <runtime>/logs/<rid>/rf-meshcom.log --max-power <POWER>`; `<port>` is 7000 on r1, + 133 per further radio; consumes its radio's framed socket `<runtime>/state/loraham/loraf-<rid>.sock`; built with cmake (needs `libssl-dev`) |
| QEMU node | `scripts/run.sh --env qemu-headless-extradio-gpsd --qemu <binary> --node-image <runtime>/state/<rid>/meshcom/node-flash.bin --instance <n − 1> --ports <web>:<console> --xr-redirect 7000:<bridge port>` on rN; web UI `127.0.0.1:18083`, net-console `127.0.0.1:12323` on r1 (each + 133 per further radio); readiness window 600 s |
| Firmware image | `.work/MeshCom-Firmware/.pio/build/qemu-headless-extradio-gpsd/flash.bin`, completion marker `.lhpc-build-complete` beside it |
| Callsign | `mc_callsign` is pushed over the net-console (`--setcall`) after boot, unless a `--info` probe shows the node already has it (it persists in the node's NVS); an empty or cut reply counts as not ready. Re-sent on a stepped schedule (~15 min) until the firmware ACKs; a call never confirmed shows `UNVERIFIED` in `lhpc status` and does not fail the start. `lhpc stack poststart meshcom@<rid>` re-runs it |
| TX power | the node's power, never above the radio's POWER (the bridge's `--max-power`); how it is set and changed: **TX power** under [Settings](#settings) |
| Secrets | `<runtime>/config/secrets/xr_pw` (0600) — the HMAC password, first line |
| Resources | `tcp.port.<port>` for the bridge, web UI and net-console (7000 / 18083 / 12323 on r1) exclusive · `loraham.daemon-socket.{radio:433}` consumer · `loraham.profile.433` requirement `MANAGED` · `meshcom.uart1.feed` exclusive (one feed on the UART: production or fixture) |
| Install channel | **binary** by default ([provenance](../provenance.md#the-binary-channel)): the QEMU binary, firmware image and bridge overlaid on the pinned clone, which keeps the run scripts. Its firmware has an empty password: open auth, HMAC changes refused until installed from source. `--source pinned\|dev\|stable` builds everything on the box (about 2 h on a Pi Zero 2W); the firmware it builds is the pinned one on each of them ([Build tooling](#build-tooling)). To follow an LHPC update that moves MeshCom's pins: [Notes](#notes) |

## Contents

- [Settings](#settings)
- [Build tooling](#build-tooling)
- [Position (GPS)](#position-gps)
- [Notes](#notes)
- [Conflicts](#conflicts)

## Settings

| param | component | default | notes |
|---|---|---|---|
| `mc_callsign` | qemu | inherits the global base callsign while empty | optional numeric suffix `-1`…`-99`, shaped like `N0CALL-99` with your own call |
| `use_gps` | qemu | on | use the global position source |
| `env` | qemu | `qemu-headless-extradio-gpsd` | firmware image to boot; another env needs its own build |
| `qemu` | qemu | the managed in-root binary | advanced: a custom `qemu-system-xtensa` |
| `port` / `bind` | bridge | `7000` on r1, + 133 per further radio / `127.0.0.1` | the firmware's baked `XR_PORT` stays 7000; `--xr-redirect 7000:<port>` forwards it to this bridge; a high `port` SSH uses needs a [confirm](../firewall.md#open-ports) |
| `backend` | bridge | `loraham` | `fake` = no RF |
| `password_file` | bridge | blank = open auth | managed only by the HMAC flow, never by generic config |
| `ping_interval` / `pong_timeout` | bridge | 30000 / 90000 ms | XR keepalive sized for QEMU/TCG stalls (the bridge's own 15 s / 10 s defaults flap under emulation) |
| `rf_log` | bridge | on | RF log `logs/<rid>/rf-meshcom.log`: raw MeshCom frames received (RSSI/SNR) or sent — TX on the daemon's `TX_RESULT` (`ok`; `unconfirmed` when the bridge faulted with the frame already handed over), never on submit; no decoding. Switch semantics: [logs](../logs.md#rf-logs) |
| `rate` / `loop` | gps-relay | 5 / on | fixture replay only |

RF parameters but the power come from the firmware over the XR protocol, so the daemon panel shows them greyed; its profile is
in [daemon](daemon.md#radio-parameters).

**HMAC password** — `lhpc hmac status|enable|disable|renew` ([cli](../cli.md#hmac)). The firmware
has `XR_HOST=10.0.2.100` (forwarded per connection to its instance's bridge by `--xr-redirect`), `XR_PORT=7000` and `XR_PASSWORD` (first line of
`config/secrets/xr_pw`) baked in at build; the bridge reads the same file via `--password-file`.
`enable`/`renew` mint the secret, rebuild the firmware and restart the link (minutes). While HMAC
is enabled the stack page's **Password** section shows it; change it only through those actions,
never by editing the file ([operations](../operations.md#secrets-and-passwords)).

**TX power** — After the callsign, the radio's POWER (the daemon panel's value for this instance) is sent the
same way (`--txpower`, probed with `--info`); the node stores it, and the bridge configures the daemon with
the node's power at every XR connect but never above that POWER (its `--max-power`): a node asking more gets
no radio (`lhpc status`: "NO RADIO: power above panel") until its power is set. A higher POWER takes effect at
the next start (the stack is marked restart-required); a lower one is refused while MeshCom runs: stop it,
save, start it. A fresh node starts at 14 dBm. Set the power in LHPC, not on the node: a value outside the
radio's range (SX127x 2..17, 20 with the high-power grant), or above the panel's, leaves the node without a
radio. With emulator files older than LHPC's pin the node may refuse 18 and 19 dBm; the start then reports the
power as unverified. A console that never answers lets a start wait up to ~54 min (both windows).

## Build tooling

`lhpc build meshcom` (source channel) provisions everything inside the runtime root:

- **PlatformIO** (the version the manifest pins) in a managed venv `build/tools/platformio/.venv`, passed to the build
  scripts by absolute path (`PIO=`), with `PLATFORMIO_CORE_DIR=build/tools/platformio/core`.
- **qemu-system-xtensa from source** (`scripts/build-qemu.sh`) at the pinned Espressif tag
  `esp-develop-9.2.2-20261109` plus `patches/qemu/` of meshcom-qemu-raspi (the flash-cache fix of
  espressif/qemu#183) into `build/tool-cache/qemu-xtensa/…`: shallow clone without `roms/*`,
  headless (no display/audio back-ends), `--enable-gcrypt`, memory-aware `-j`
  ([maintenance](../maintenance.md#running-on-a-pi)), then the meshtasticd link gate and a smoke
  launch before the `.lhpc-qemu-built` marker. Build requires: `lhpc deps`; runtime: `libslirp0`.
- **Firmware**: `scripts/setup.sh --src <the meshcom-firmware remote> --ref {pin:src/MeshCom-Firmware}`
  fetches the firmware at the `meshcom-firmware` pin into `.work/` (in the manifest always the
  `{pin:…}` token, never a literal commit). The lanes `dev` and `stable` move the emulator and the bridge; the firmware
  that is built stays at the pin. An own address for it counts on every source lane, an own pin while the QEMU node is on
  the lane Manual; both are recorded beside the image, so a change reads "not built". So does a node built with another
  firmware than its build fetches now, on Known working and Manual only where LHPC can tell that the next update keeps
  the node's commit. A build takes the address and the pin that are saved when it starts. `apply-overlay.sh` copies the
  QEMU overlay's files (fails closed on a modified tracked file), `prepare-openeth.sh` resolves the ESP32 platform,
  `build.sh --env qemu-headless-extradio-gpsd` produces `flash.bin`.

## Position (GPS)

The global position ([GPS](../gps.md)) is served by the `meshcom-gps` feed on the QEMU node's
UART1 socket (lhpc is the client, QEMU the server). The feed starts before the node because
MeshCom's GPS init is one-shot at boot. `meshcom-gps-relay` replays a synthetic NMEA fixture — a
test facility, never started by a normal start (`lhpc stack start meshcom-gps-relay@<rid>` runs it).

## Notes

- **What normal looks like.** The emulated node boots in about a minute on a Pi 5 and 6 to 14
  minutes on a Pi Zero 2W; until then the web UI (`:18083` on r1) answers 502 and the callsign stays
  the placeholder, and the node reads *booting* in the console while the callsign push is still
  running. The QEMU process sits around 50 % CPU at steady state on a Pi.
- Box→peer texts leave on MeshCom's own TX scheduling (tens of seconds). At a noisy site the 433
  channel can read BUSY against the default `CADRSSI` and queued TX end in `CAD_TIMEOUT` — the
  threshold, not the TX mode, is the lever.
- Net-console commands end in CRLF; `::text` sends a message.
- Memory on a 512 MB Zero 2W: [maintenance](../maintenance.md#running-on-a-pi).
- An LHPC update that moves MeshCom's pins leaves the installed MeshCom as it is; to move it to the new pins
  (the node keeps its ID):

  ```
  lhpc stack stop meshcom@<rid> --yes
  lhpc update meshcom --yes
  lhpc stack start meshcom@<rid> --yes
  ```

  Do it before a build of MeshCom, a change of its HMAC password included: the build takes the new firmware,
  but only the update brings the emulator files that fit it; without them a new node's first start can fail
  after 20 minutes.
  On **Manual** with your own pin for the QEMU node the update brings the firmware, but not these files: before it,
  move that pin, or keep the firmware that fits it:

  ```
  lhpc pin meshcom-firmware <commit>
  ```
- **A new build once a year.** MeshCom as LHPC ships and builds it receives nothing by radio any more 365 days after
  its firmware was built (not installed), by the date it gets from the network or GPS, and its page takes no message,
  though its beacons still go out; the page warns in the last month. Stop, update and start it as above: that brings a
  newer package where one is published. Where none is, build it from source in place of the update:

  ```
  lhpc install meshcom --source pinned --yes && lhpc build meshcom --yes
  ```

  Already from source with unchanged pins, the build alone does it:

  ```
  lhpc build meshcom --yes
  ```
- Back on an older LHPC, MeshCom may not start with the newer firmware: stop it, bring its node to that LHPC's version
  there, then start it. Installed from source:

  ```
  lhpc update meshcom --source pinned --yes
  ```

  Installed as a binary: an older binary is not offered, so this builds MeshCom from source instead:

  ```
  lhpc install meshcom --source pinned --yes && lhpc build meshcom --yes
  ```

## Conflicts

- One app stack per radio ([kiss](kiss.md#notes)): not with kiss/graywolf, chat or voice on its radio,
  nor with meshtastic or reticulum holding it.
- `meshcom.uart1.feed`: the production feed and the fixture relay never run together.
