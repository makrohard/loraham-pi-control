# Stack: MeshCore (openHop)

MeshCore on 868 MHz — a chat (Companion) node, a repeater, or both in one process, per radio **through the LoRaHAM
daemon** (backend `daemon`, the default, any radio) or **driving an SX1262 radio itself** (backend `spi`):
[Backends](#backends).
[openHop Core](https://github.com/openhop-dev/openhop_core) provides the MeshCore protocol; LHPC's
host application `meshcore_host` connects it to the radio and owns identity, GPS, persistence, readiness and
lifecycle.

| | |
|---|---|
| Components | `meshcore-node` (main; chat node and/or repeater, by `mode`) · `meshcore-gps` (position feed, admitted by the global GPS plan) · `meshcore-webui` (optional browser GUI; starts with the stack in the chat modes unless unticked in that radio's Settings) · `meshcore-cli` (optional REPL) · `openhop-repeater-src` (library, build-time only) |
| Source / pin | `src/openhop-core` ← `openhop-dev/openhop_core`, built **pristine** (no LHPC patch, so any modification reads `dirty`); selector policy: [provenance](../provenance.md) · `src/openhop-repeater` ← `openhop-dev/openhop_repeater` · `src/meshcore-webui` ← `adradr/meshcore-webui` (+ `meshcore-webui-lhpc-guards.patch`, applied idempotently at build; a conflict fails the build; the declared patch never reads `dirty`) · `src/meshcore-cli` ← `meshcore-dev/meshcore-cli` |
| Build | `lhpc build meshcore`: `.venv` (`--system-site-packages`) → openHop Core → `meshcore_host` → the repeater's closure (`openhop-repeater-constraints.txt`) and checkout. Web UI: a backend venv from `meshcore-webui-constraints.txt`; the frontend is prebuilt package data (no npm). All headless |
| Run | `.venv/bin/python -m meshcore_host <runtime>/config/files/<rid>/meshcore.toml` — the same command in every mode |
| Config | `<runtime>/config/files/<rid>/meshcore.toml` (0600 — it carries the private key), rendered from `lhpc/data/bases/meshcore.toml` on every start |
| Identity | `<runtime>/config/secrets/<rid>/meshcore_identity.key` (0600) → the config's `[identity] key`; repeater: its key and dashboard password live in openHop's own file `state/<rid>/openhop/config.yaml` (0600), the dashboard's login-signing secret in `openhop_repeater_jwt.txt`. Updates and `uninstall` keep them; `lhpc clean meshcore --purge` removes them, so a reinstall is a new node |
| Endpoints | ports on r1, each + 133 per further radio: Companion TCP `:5000` (chat modes; binds loopback while `meshcore_allow` is a loopback address or network (inside 127.0.0.0/8), else `0.0.0.0` (IPv4); with its direct-access row ticked a LAN CIDR is restricted in secure-default and open in compatibility mode, `0.0.0.0/0` is open in both; unticked, the firewall drops it) · repeater dashboard `127.0.0.1:8000` (repeater modes) · Web UI backend `127.0.0.1:8788` — reached through the LHPC proxy or an [SSH tunnel](../ssh-tunnel.md) |
| Persistence | chat: `<runtime>/state/<rid>/meshcore/companion.db` (contacts, channels, routes, prefs, queued messages) · repeater modes: `<runtime>/state/<rid>/openhop/` (openHop's own `config.yaml` and `policy.yaml`, its SQLite/RRD, Glass certificates, plugins; the hosted Companion persists there) · Web UI: `<runtime>/state/<rid>/meshcore-webui/` (a display cache, never the identity) |
| Resources | `tcp.port.<port>` for 5000 / 8000 / 8788 (r1's; + 133 per further radio) exclusive · backend `daemon`: `loraham.daemon-socket.{radio:868}` consumer, `loraham.profile.868` requirement `MANAGED` · backend `spi`: `loraham.radio.{radio:868}` exclusive, on a HAT also `spi.bus.0` and `spi.bus.0.unlocked` exclusive · `meshcore.companion-client` exclusive, advisory (webui and cli) |
| Depends on | `meshcore-gps`; backend `daemon`: `loraham-daemon` (868, MANAGED); the hardware setup must serve 868 |
| System | backend `spi`, a HAT: the SPI device of the [SPI policy](../architecture.md#radios-bands-and-resource-claims) ([deps](../cli.md#deps)), `spi` + `gpio` groups, `python3-spidev`; a USB stick: libusb and the [USB access](../usb-radios.md) |
| Install channel | source only |

## Contents

- [Settings](#settings)
- [Backends](#backends)
- [Mode](#mode)
- [Position (GPS)](#position-gps)
- [Web UI](#web-ui)
- [Command-line client](#command-line-client)
- [Notes](#notes)
- [Conflicts](#conflicts)

## Settings

| param | default | notes |
|---|---|---|
| `backend` | `daemon` | how the node reaches the radio: [Backends](#backends); takes effect at the next start |
| `preset` | `eu_uk_narrow` | RF preset (`eu_uk_long` / `eu_uk_medium` / `eu_uk_narrow`); narrow = 869.618 MHz, BW 62.5 kHz, SF8, CR8 — the T-Deck MeshCore firmware default |
| `enable_tx` | on | off = RX only |
| `node_name` | *(empty)* | max 31 bytes; the node's own name, never the operator callsign; the start is refused until set ([architecture](../architecture.md#identity-and-callsigns)) |
| `meshcore_allow` | `127.0.0.1` | who may connect to TCP 5000 (no auth); drives the managed firewall; only the managed firewall in secure-default enforces it: without it, or in compatibility mode with direct access ticked, a non-loopback value opens the port to every network the box reaches |
| `spi_txpower` | 22 dBm | backend `spi`: TX power, -8 to 22, openHop's own default; LHPC sets no limit |
| `txpower`, `frequency` and the other radio values | the preset's, 14 dBm | backend `daemon` (on `spi` only `frequency`, on the Config page): set on the stack's **Daemon radio parameters** panel ([daemon](daemon.md#radio-parameters)), at most 20 dBm; a value saved there wins over the preset |
| `airtime` | 10 % | duty-cycle limit of the repeater modes, enforced by openHop over a 60 s window. Kept in openHop's file (below) |
| `use_gps` | on | use the global position source |
| `rf_log` | on | `logs/<rid>/rf-meshcore.log`, written by the host's radio adapter in every mode: frames received (RSSI/SNR) or sent (`ok` after `TX_RESULT_STATUS_OK`; `unconfirmed` when the result was never learned; a refused send writes nothing; backend `spi`: `ok`, or `unconfirmed` for every send that failed). Read at the next start; Decrypt: [logs](../logs.md#decrypt) |
| `mode` | `chat` | see [Mode](#mode) |
| `repeater_name` | *(empty)* | required in the repeater modes; the repeater's own name, never the operator callsign. Kept in openHop's file (below) |
| `repeater_mode` | `forward` | upstream's behaviour: `forward` relays, `monitor` listens and advertises without relaying, `no_tx` only receives. Kept in openHop's file (below) |
| `plugins` | on | the repeater's plugin manager — see *Plugins* under [Mode](#mode) |

Controller-owned, not settings rows: the chat node's private key, `db`, the GPS socket/coordinates, `state_dir`,
`presets_file`, and in the repeater modes the GPS file, the companion-slot lock and the restart command. The
daemon-side radio parameters live in [daemon](daemon.md).

**Kept in openHop's file (one store).** After the first repeater-mode start openHop's own
`state/<rid>/openhop/config.yaml` is authoritative for the repeater name, its behaviour, the duty cycle
(`airtime`), the dashboard password and the repeater's identity; where to change them, and when:
[openHop on LHPC](../openhop-on-lhpc.md#name-behaviour-password-identity-duty-cycle).

## Backends

| | `daemon` | `spi` |
|---|---|---|
| radios | any 868 radio | SX1262: the Waveshare HAT, the Meshstick, the PINE64 stick |
| the radio belongs to | the daemon | openHop's own driver; the daemon does not run on this radio |
| TX power | at most 20 dBm, 14 by default | up to 22 dBm, **22 by default**: lower `spi_txpower` before the first start if that is too much |
| radio values | **Daemon radio parameters** panel, also live | preset, frequency and power on the Config page, at the next start; CRC is always on, LDRO automatic |
| channel access | the daemon's managed TX and its listen-before-talk values | openHop's own listen-before-talk |
| other radios | share the SPI bus | a HAT needs the SPI bus alone; a stick shares nothing |

Backend `spi` is not yet proven on hardware: check with a second node that this one is heard.

- A save of `spi` is refused for an SX127x radio; a start while the stick is not plugged in or not accessible, on the
  Waveshare HAT with kernel chip selects (its CS is GPIO 21), and with a MeshCore built before this backend existed (run
  `lhpc build meshcore --yes`).
- LHPC looks up a stick's USB address at every start and openHop opens that one. When it is pulled out, the node stops.
- "this MeshCore build cannot drive a radio itself" in the log: for a HAT install `python3-spidev` when it is
  missing (`sudo apt install -y python3-spidev`), then run `lhpc build meshcore` once.
- "the chip does not answer" in the log: the HAT sits loose, or the [hardware list](daemon.md#the-hardware-list) names another board.

## Mode

`mode` (`[repeater] role` in the generated config) selects the program of the one openhop process:
stack page Mode switch, Settings → Repeater, or `lhpc config meshcore mode …`. It is a saved
setting, never a per-start override. A change flags the stack restart-required; `lhpc status
meshcore` prints the saved mode plus "restart to apply" while another one runs.

| mode | program | Companion (5000) | dashboard (8000) | Web UI / CLI | position |
|---|---|---|---|---|---|
| `chat` | `meshcore_host` Companion | yes | no | available | as configured |
| `chat+repeater` | upstream `openhop_repeater` hosting the same Companion | yes | yes | available | as configured |
| `repeater` | `openhop_repeater` alone | no — its identity is neither required nor minted | yes | refused | as configured (openHop's GPS, below) |

The chat node is the same node (name, key) in `chat` and `chat+repeater`; only the contact store
differs (`companion.db` vs the repeater's database under `state/<rid>/openhop/`), and nothing is copied
between them. The repeater is a distinct MeshCore node: its key, the dashboard password and the
dashboard's login-signing secret are minted on the first repeater-mode start and reused, so a
restart does not sign a dashboard login out. Its configuration lives in openHop's own file; what LHPC
owns there, what it refuses and how a restart from openHop runs: [openHop on LHPC](../openhop-on-lhpc.md).
Its dashboard shows the radio *ok* only while the daemon connection is up and, with TX enabled, the MANAGED-TX
handshake is complete; on backend `spi` once the radio started.

**Repeater dashboard** — `127.0.0.1:8000` on r1 (+ 133 per further radio), proxied as the page
`meshcore-meshcore-node@<rid>` (`lhpc webserver proxy meshcore-meshcore-node@<rid>`; the page `meshcore@<rid>` is the Web UI); in `chat` the
proxy answers 502 for it. Login `admin` + the minted password, shown in the stack page's Password
section (read from openHop's file once it exists). The proxy refuses only the setup wizard, the four CAD routes,
upstream's own update routes and the chat node's advert name/location (`proxy_deny_paths` on the 8000 endpoint),
with 200 and openHop's own error shape, `{"success": false, "error": "Managed by LoRaHAM Pi Control"}`, so the
dashboard keeps the login; everything else passes. The radio presets come from the pinned checkout and are copied
into `state/<rid>/openhop/` at each start (radio settings are LHPC's: Settings).

**Plugins** — the dashboard's *Plugins* page needs upstream's plugin manager
(`python -m repeater.plugins`), reached over a socket in the repeater's state directory. The host
starts it beside the repeater in the repeater modes, from the same venv, and stops it with the
stack. `plugins = off` turns it off; the dashboard then shows "Plugin manager is unavailable",
whose advice (`manage.sh upgrade`) is for native installs — do not follow it. The repeater's log
line *"Plugin-manager bootstrap skipped: venv not present"* is expected.

* A plugin is a **third-party wheel** from upstream's catalogue, downloaded and pip-installed at
  the operator's click into its own venv under `state/<rid>/openhop/plugins/<id>/`. The catalogue
  checksum covers the wheel, not the dependencies pip resolves — a plugin is **outside lhpc's
  pinned closure**.
* Plugins are **not sandboxed**: they run as the repeater's user and can reach everything that
  account can, the runtime state and the daemon's sockets included.
* Updates and `lhpc uninstall` keep them; **`lhpc clean meshcore --purge` removes them**.
* On a Zero 2 W run one plugin at a time (memory).

The manager stops with the stack, taking its plugins down, and is **not restarted** after a crash (the repeater keeps
running; the banner returns). If the manager stops uncleanly, plugins may keep running unseen. While
`state/<rid>/openhop/.lhpc-plugin-manager-active` remains from this boot, LHPC refuses a replacement manager, MeshCore
build, update, uninstall and clean, and controller uninstall. Reboot to recover. `plugins = off` cannot stop such
plugins.

## Position (GPS)

`lhpc gps` is the source; `use_gps` opts this node in or out. A **live** source is fed
continuously by the `meshcore-gps` bridge (line-JSON `{"fix": true, "lat": …, "lon": …}` /
`{"fix": false}` on a Unix socket), so the position follows the box.

| global source | MeshCore |
|---|---|
| `off`, or `use_gps off` | no bridge, no coordinates |
| `fixed` | the coordinates are written to the config; no bridge |
| `auto` | a bridge while a local gpsd listens, else nothing |
| `gpsd` | a bridge fed from that gpsd |
| `nmea` | a bridge that owns the receiver and republishes it — the node never reads the hardware |

With a feed running no `lat`/`lon` are written, so no start-time position survives a stale feed.
The node drops its position when the feed delivers no valid fix for the stale interval and
resumes by itself. Neither side logs coordinates. Model: [GPS](../gps.md).

In the repeater modes `use_gps on` makes the source of openHop's position LHPC's: openHop reads a file
of NMEA sentences on tmpfs (`/dev/shm/lhpc-meshcore-gps-<rid>.nmea`) that the host rewrites every 2 s
with the current fix (live) or the coordinates (fixed), and empties while there is none. A file
at that path that another account created refuses the repeater start. openHop
may still change the advertised position the upstream way. `use_gps off` leaves `gps` to openHop
(time sync stays off: the clock is LHPC's).

## Web UI

`meshcore-webui` is a Companion client (5000): a FastAPI/uvicorn backend plus a prebuilt SPA on loopback, published through the LHPC proxy ([webserver](../webserver.md#stack-web-ui-proxies)).
The proxy refuses (404) what LHPC owns — factory reset, radio/TX-power/tuning, position, device
name, admin reset (the component's `proxy_deny_paths`). The advert-location policy rides the
combined `POST /api/device/policy`, so the shipped patch rejects only its `adv_loc_policy` field.
The backend has no private-key import/export endpoint; messages, contacts, channels, TRACE and
adverts pass.

## Command-line client

`meshcore-cli` (`meshcli`, params `host`/`port`/`json`/`debug`) is interactive — you run it. The
node serves one Companion client at a time, and the Web UI, running by default, holds it unless unticked: the CLI wrapper holds `state/<rid>/meshcore-cli.lock` while
it runs and the Web UI waits on it instead of reconnecting. `<rid>` is the CLI's own radio; with `port` set to
another radio's Companion on this box, it is that radio. In `chat+repeater` a browser chat with
LHPC's chat node on the repeater dashboard (`/ws/companion_frame`, e.g. Waev Outpost) takes the
same lock (further companions set up in openHop take none); while
`meshcli` holds it the browser is refused with "Companion in use by meshcore-cli". A one-shot `meshcli` invocation evicts
the previous session and its pending confirmation, so it can report an error for work the node
did, and a read right after an arrival can return nothing — use the REPL for send-and-read; the
node log is the truth.

## Notes

- **Identity.** The private key *is* the node (adverts are signed with it). The host application never mints: a missing or malformed key is a hard startup
  failure, never replaced. When the selected mode needs the key, LHPC refuses a restart with an unusable key file before the stop. On the first run LHPC adopts a key found in the generated config's
  `[identity] key`, else mints one. The public key survives restart, rebuild, update and reinstall.
- Backend `daemon`: TX is allowed only after the connect handshake verified the daemon READY and MANAGED.
- The chat node keeps up to 512 messages that no client has fetched yet. After that, the oldest channel message makes
  room for a new one; when all of them are direct messages, the new one is dropped. Direct messages above 512 from an
  earlier version stay until a client has fetched them.
- A stop can take about a minute and a half on a Pi Zero 2 W; that is not a hang.

## Conflicts

- One app stack per radio ([kiss](kiss.md#notes)): not with meshtastic or reticulum on backend `spi` on its radio (they
  claim the radio exclusively), not with the daemon serving its radio for another client.
- Backend `spi`: the radio claimed **exclusively**, not with the daemon serving it. On a HAT not with any other user of the
  SPI bus: a daemon on another SPI radio, Reticulum or Meshtastic on backend `spi`.
- `meshcore.companion-client`: advisory — one Companion client at a time, see
  [Command-line client](#command-line-client).
