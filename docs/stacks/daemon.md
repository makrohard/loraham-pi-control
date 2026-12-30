# Stack: LoRaHAM daemon

The radio owner behind every daemon-backed stack (kiss, graywolf, chat, voice, meshcom; meshcore, meshtastic and
reticulum on `backend = daemon`): one `loraham_daemon` process per enabled radio of the hardware list (433/868 MHz).
It never transmits on its own.

| | |
|---|---|
| Components | `loraham-daemon` (main) · `radiolib` — the RadioLib static library, a build-time dependency (`build_requires`), never started · `libch341` — the CH341 library (the project's fork of pine64's), which the daemon's build turns into `lib/libloraham-ch341.so` for the [USB radios](../usb-radios.md); an optional build input (source checkout), adopted by default; never started |
| Source / pin | `src/loraham-daemon` ← `makrohard/LoRaHAM_Daemon` · `src/RadioLib` ← `jgromes/RadioLib` · `src/libch341-spi-userspace` ← `makrohard/libch341-spi-userspace`, the fork carrying the serial/port selection fix, at the commit in the daemon's `.github/ci/libpinedio.lock` |
| Run | `loraham_daemon/loraham_daemon --radio <band> --hw <preset> --tx-mode managed\|direct --cad-monitor off\|on --cad-rssi <dBm> [--high-power] --ocp <mA> --rflog on\|off --rflog-path <runtime>/logs/<rid>/rf-daemon.log --id <rid> [--usb-port <port>]` — one process per radio; lhpc computes every value at spawn |
| Sockets (per radio) | in `<runtime>/state/loraham` (mode 0700, `LORAHAM_SOCKET_DIR`): `loraconf-<rid>.sock` (CONF / status), `loraf-<rid>.sock` (framed), `lora-<rid>.sock` (raw); the path of `<runtime>` may have at most 75 bytes (a socket path holds 107); lhpc (CONF, raw) and the MeshCore host use `/run/loraham/<name>.sock` instead when that exists |
| State | `<runtime>/state/loraham` (mode 0700, `LORAHAM_RUNTIME_DIR`) — the lock files, including `spi0.lock` |
| Hardware | the SPI device of the [SPI policy](../architecture.md#radios-bands-and-resource-claims) ([deps](../cli.md#deps)) + GPIO (`/dev/gpiochip0`); the `--hw` preset comes from `lhpc hardware` |
| Resources | `spi.bus.0` cooperative · `loraham.radio.{radio:<band>}` / `loraham.daemon-socket.{radio:<band>}` provider, resolved to a radio through the hardware list |
| Install channel | **binary** by default (`lhpc install daemon`: a prebuilt replacing the daemon + RadioLib builds); `--source pinned\|dev\|stable` clones the sources and `lhpc build daemon` runs `loraham_daemon/build.sh` (needs `cmake`, `liblgpio-dev` on a Pi, `build-essential`, `libusb-1.0-0-dev`). The binary carries `loraham_daemon/lib/libloraham-ch341.so` beside the daemon, which loads it from there for the USB radios; running it needs `libusb-1.0-0`. A source build without the library clone has no USB radio support until `lhpc install daemon --source <lane>` adopts it; with the clone it needs `libusb-1.0-0-dev`, and the build stops naming it when the headers are missing. Policy: [provenance](../provenance.md#the-binary-channel); operator consequences: [operations](../operations.md#install-channels) |

## Contents

- [The hardware list](#the-hardware-list)
- [Settings](#settings)
- [Radio parameters](#radio-parameters)
- [Position (GPS)](#position-gps)
- [Notes](#notes)
- [Conflicts](#conflicts)

## The hardware list

The hardware list, `config/radios.toml`, names each radio and its band. A daemon is started for
each enabled radio of the list on a band the board setup serves (`lhpc hardware <setup>`, saved in
`config/local.toml`), one process per radio, with its own sockets (`loraconf-<rid>.sock`, `lora-<rid>.sock`, `loraf-<rid>.sock`), its
`--id <rid>` and its RF log `logs/<rid>/rf-daemon.log`. `lhpc stack start|stop|restart daemon@rN` acts on
radio rN's daemon alone (`--radio rN` stays for scripts). A radio on a band the
setup does not serve is not started.

- **No list:** no daemon starts and the console shows a banner. `lhpc hardware <setup>` writes the list for the
  setup (one radio per band) when there is none; an existing list is never changed by it.
- **USB radios:** the console's Hardware page (*Apps › Daemon › Hardware*, `/hardware`) lists each radio with its
  own daemon's state; *Add Hardware* adds a listed USB stick or a HAT as a new radio, a radio's detail page re-binds
  it to a stick, and the page offers the one-time USB setup as one command
  ([USB radios](../usb-radios.md)).
- **Two radios on one band:** two radios on one band each run their own daemon: address one by its radio id
  (`lhpc stack stop daemon@rN`). A client starts its own radio's daemon; a stop of `daemon@rN` stops that radio's
  clients first, then its daemon.

### The list file

`config/radios.toml` holds the `[[radio]]` rows. The console and `lhpc hardware` write it; a hand edit is
checked whole at every read. A list that cannot be read, is not valid TOML, or breaks any rule below is
*invalid*, and no daemon starts until it is fixed (the reasons name their row).

| field | required | value |
|---|---|---|
| `id` | yes | `r1` … `r99`; the lowest number without old data ([hardware remove](../cli.md#hardware-remove)), never renamed |
| `name` | yes | 1–12 letters, digits, space `.` `_` `-`; unique, case ignored |
| `model` | yes | a model of the model table (`lhpc/data/radio_models.toml`), e.g. `loraham`, `meshstick-1262` |
| `band` | yes | `433` or `868`, one the model has |
| `enabled` | no | `true` (default) / `false` |
| `ce` | for a model with more than one variant on that band | the variant key (Uputronics: `ce0` / `ce1`) |
| `usb_serial` | a USB stick with a serial | 8–64 characters, bytes 0x21–0x7E without `{` `}`; unique in its first 8 (the daemon compares 8) |
| `usb_port` | a USB stick without a serial, only then | the sysfs bus-port, like `1-1.3`; at most one such stick |
| `high_power` | no | `true` / `false`; only on a model with a high-power switch |
| `high_power_band` | no | the band the `high_power` grant was given on; written with the grant |
| `txmode` · `cadmon` · `cadrssi` | no | `managed`/`direct` · `off`/`on` · an integer −130…0 |
| `ocp_ma` | no | `"auto"` or a value the chip represents ([settings](#settings)) |
| `dp_<PARAM>` | no | a [radio parameter](#radio-parameters) for this radio's daemon, as a string; an integer without a leading zero or `+` |

Types are exact: `enabled = "true"` or `cadrssi = "-90"` is refused. The pins of every SPI row (enabled or
not) must not overlap.

**A field left out is not set** and is resolved at the daemon's start:
- `txmode`, `cadmon`, `cadrssi` and `high_power` take the default; no old per-band setting (`tx_<band>`,
  `hipower_<band>`, …) is read.
- `ocp_ma` takes `auto`.
- A `dp_<PARAM>` left out is not sent at the start; a client stack's own values are its instance's (below).

A field that is set wins, `false` included. The row's `dp_` values reach that radio's daemon after READY and on
every Apply. Nothing is written back to the file at a start.

## Settings

**Hardware setup** — `lhpc hardware <setup>`, or the **Board setup** form on the console's *Add Hardware*
page, sets the served band(s) and `--hw` preset; the console also adds radios on *Add Hardware*
([cli](../cli.md#hardware)). A single-radio setup blocks stacks
needing the absent band (`meshcore`: 868). A fresh install is `unset`; the daemon refuses to start
until a setup is chosen.

**Radio settings** — per radio, in its row of `config/radios.toml` ([the list file](#the-list-file)), read at that
radio's daemon start. `lhpc config daemon` exposes none of them. The +20 dBm permission is set with the daemon
Settings' +20 dBm switch of that radio or with `lhpc hardware --high-power <rid> on|off`, the OCP with
`lhpc hardware --ocp <rid> auto|<mA>`; `txmode`, `cadmon` and `cadrssi` only in the file (live: `lhpc daemon <rid> --set`,
below). A saved value restarts nothing.

| row field | default | meaning |
|---|---|---|
| `txmode` | `managed` | TX mode. `MANAGED` = bounded CAD/LBT, a busy channel returns `CHANNEL_BUSY`; `DIRECT` = immediate TX, no CAD |
| `cadmon` | `off` | continuous channel-activity monitor |
| `cadrssi` | `-90` | channel-busy RSSI threshold, dBm (−130…0) |
| `high_power` | `false` | +20 dBm permission: `true` adds `--high-power` at the radio's next daemon start, admitting exactly `POWER=20` on SX127x and `21`–`22` on the Meshstick (inert on the other SX1262 models); only on a model with a high-power switch. The grant keeps the band it was given on (`high_power_band`): a radio moved to another band by hand loses it until it is granted again. Saving marks that radio's daemon restart-required and restarts nothing; a running daemon keeps the permission it started with. Limits: [Notes](#notes) |
| `ocp_ma` | `auto` | PA over-current limit, `auto` or mA; every start passes `--ocp`. `auto` = 140 mA with the radio's high-power permission, else 100 mA. A value must be one the radio's chip represents (SX127x: 0 = off, 45..120 in steps of 5, 130..240 in steps of 10; SX1262: 5..140 in steps of 5) — `lhpc hardware --ocp <rid> auto\|<mA>` refuses others, and a hand-edited one blocks that radio's start. Saving marks that radio's daemon restart-required and restarts nothing |

**Stack param** — `rf_log`, each radio's own (`config/stacks/daemon@<rid>.toml`); the daemon's log page and
`lhpc rflog` set it on every radio at once:

| param | default | meaning |
|---|---|---|
| `rf_log` | `on` | RF log, one file per radio (`logs/<rid>/rf-daemon.log`): every frame received (RSSI/SNR) or sent (after `transmit()` returned OK — a CAD-refused send writes nothing), raw hex + ASCII. Switch semantics: [logs](../logs.md#rf-logs) |

Each client stack's `requires_daemon_tx` (DIRECT for voice, MANAGED for the rest) is applied live
when it starts. Live change without a restart ([daemon control](../architecture.md#daemon-control)): `lhpc daemon
<rid> --set TXMODE=DIRECT`; accepted keys are TXMODE, TXQUEUE, TXRESULT, CAD*, GETRSSI and the
radio params. `lhpc daemon <rid> --feed` shows recent RX/TX activity.

## Radio parameters

Each daemon client (chat, kiss, voice, meshcom, meshcore, meshtastic, reticulum) and the daemon carry a default
profile per band (`lhpc/core/daemon_params.py`). An instance starts from the profile of its radio's band; the
listen-before-talk values and the `POWER` saved for the radio go over it (not a greyed one; MeshCore and Voice keep their own `POWER`), then
the instance's own set (below), so two radios on one band, or two instances, can differ. The result is applied **once** after the daemon reports READY and before the stack's components start.
Meshtastic and reticulum differ: see below.

| group | params | ranges |
|---|---|---|
| radio | `MODE`, `FREQ`, `SF`, `BW`, `CR`, `CRC`, `LDRO`, `PREAMBLE`, `SYNC`, `POWER` | LORA/FSK · 150–960 MHz · 7–12 · 7.8–500 kHz · 5–8 · 0/1 · AUTO/0/1 · 6–65535 symbols · hex byte · **2–17 dBm on SX127x, 0–20 on SX1262** |
| listen-before-talk | `TXMODE`, `TXQUEUE`, `CADMONITOR`, `CADRSSI`, `CADWAIT`, `CADIDLE`, `CADTXAFTERTIMEOUT` | MANAGED/DIRECT · 0/1 · 0/1 · −130…0 dBm · 50–5000 ms · 0–2000 ms · 0/1 |

**`POWER`** (ranges above): below 2 dBm the SX127x driver uses the RFO pin instead of the
antenna's PA_BOOST pin. On that pin the daemon takes 2–17 and exactly 20 (it refuses 18 and 19); 20 needs the
radio's `high_power` permission and its daemon restarted with it. Saved values are validated against
the radio's board (its model in the hardware list) plus its saved permission; **live** requests against the running
daemon's `STATUS` (`CHIPFAMILY=`, `HIGHPOWER=`) — a daemon reporting neither gets only 2–17. On SX127x a saved
`POWER=20` applies only while the switch is on (off, the stack's default power is used, but
MeshCore and Voice keep the 20 and their start is refused); with the
switch on but the running daemon lacking the permission, the stack start is refused.
The start reads `POWER` back: its line says `confirmed by the daemon`, or `sent` when the daemon accepted the SET but its
read-back could not confirm it (an older daemon, no complete read-back, or the radio not READY).

What a stack's own program or node sets is greyed in the panel and never saved: MeshCom's and Meshtastic's radio rows
but `POWER`, MeshCom's `TXMODE` and `TXQUEUE`, MeshCore's `MODE` and `TXMODE`, KISS's `MODE`, Reticulum's `PREAMBLE`,
and Chat's `SF`, `BW`, `CR`, `CRC`, `LDRO`, `PREAMBLE` and `SYNC`. Every other row is the operator's and counts from the
stack's start: LHPC sends it to the daemon, and writes the radio values the stack takes into its config file or start
command. KISS sends its radio rows again at every reconnect and frequency switch, Chat its `FREQ` at every message, so
on their own panel these take effect at the next start.
A daemon started again while a stack still runs on its radio gets that stack's `TXMODE` and listen-before-talk rows; the
radio rows come from the stack itself when it connects (Reticulum: all rows). Chat's and Voice's come from LHPC, and
neither connects again until it is restarted. When LHPC cannot tell on which radio of the band a stack runs, it sends no
radio rows and says so.
`FREQ` of KISS and Chat is both directions; a different TX frequency is set on the Config page. MeshCore's preset, also
there, gives the panel's starting values; a value saved on the panel wins over it.
Reticulum's rows but `PREAMBLE` are operator-owned and Save-only: its interface sends the values it started
with at every (re)connect (no LHPC `SET`, no *Apply*); its panel inherits the radio row's `POWER` alone, at most the
band value (14 dBm on 868), and none of the row's other values. While the node runs, *Save* checks the section first; a
joined radio reloads it, the node's own radio is marked restart required. Its interface calculates `PREAMBLE` from `SF`
and `BW` ([RNode framing](reticulum.md), else 8).
Meshtastic's radio rows (`backend = daemon`) are its bridge's: it sets them from Meshtastic's region and preset (and
again after a daemon reconnect), so LHPC sends only `TXMODE` and the LBT rows, once at the start (no *Apply*); its
`POWER` is the bridge's TX power ceiling, from the bridge's next start: 1–17 dBm (2–17 on an SX127x). Save refuses
another value, and an emptied one when the radio's own is outside; the start refuses one saved earlier or taken over
from the radio's row.
A profile is the app's default, not a legal ceiling; the licence-free stacks sit inside the SRD
limits in [reticulum](reticulum.md#band-limits). Defaults (17 dBm is 14 on a USB
stick):

| stack | 433 | 868 | both bands |
|---|---|---|---|
| daemon (base) | 433.175 MHz | 869.525 MHz | MANAGED, SF12, BW125, CR5, CRC on, preamble 8, sync 0x12, 17 dBm |
| chat, kiss | 433.775 MHz | 869.525 MHz (kiss) | the LoRaHAM amateur profile: MANAGED, SF12, BW125, CR5, CRC on, preamble 8, sync 0x12, 17 dBm |
| voice | DIRECT, 434.700, SF7, BW125, CR5, CRC on, LDRO AUTO, preamble 8, sync 0x12, 17 dBm | — | — |
| meshcom | 433.175, SF11, BW250, CR6, 17 dBm | — | MANAGED, CRC on, LDRO off, preamble 8, sync 0x2B, CADIDLE 28 ms |
| meshcore (preset `eu_uk_narrow`) | — | MANAGED, 869.618, SF8, BW62.5, CR8, CRC on, LDRO off, preamble 16, sync 0x12, 14 dBm | — |
| meshtastic (`backend = daemon`) | 433.875 MHz | 869.525 MHz | Meshtastic LongFast: LORA, MANAGED, SF11, BW250, CR5, CRC on, LDRO AUTO, preamble 16, sync 0x2B, 17 dBm; CADWAIT 1000 ms, CADTXAFTERTIMEOUT 1 (meshtasticd does not resend a frame the daemon refused) |
| reticulum (`backend = daemon`, 868 only) | — | 868.500, 14 dBm | LORA only, MANAGED, SF8, BW125, CR5, CRC on, LDRO AUTO, preamble from the interface (RNode framing), sync 0x12, TXQUEUE 1, CADIDLE 50 ms, CADTXAFTERTIMEOUT 0 |
| base LBT (every stack) | | | CADWAIT 1500 ms, CADIDLE 250 ms, TXQUEUE 1, CADMONITOR 0, CADRSSI −90, CADTXAFTERTIMEOUT 0 |

Set them in the **Daemon radio parameters** panel of each stack's Settings (*Save* persists,
*Apply* pushes live, *Reset* restores defaults) or with the CLI (`<stack>` may be `daemon`). The daemon's own
panel is per radio (`?radio=rN`) and shows the values the radio uses now; its *Apply live* sends what you changed, the
*Apply* beside a value that one (`TXRESULT`, `GETRSSI` and `CADPOLL` have this button alone); both send at once and save nothing.
A live value can be refused as busy while a stack starts or stops on that radio, or while Reticulum connects, reloads or
disconnects it: send it again.
While Reticulum runs with RNode framing, `SF` and `BW` set live, here or with `lhpc daemon <rid> --set`, take the `PREAMBLE`
for them along in the same `SET`, if the radio reports its `SF` and `BW`; a `PREAMBLE` you apply together with them stands.
While they run, MeshCom, Reticulum and Meshtastic put their own radio values back, `POWER` too, when they connect to the
radio again, the last two after every USB replug. MeshCore puts `TXMODE` and `TXRESULT` back; the radio values set here
stay until it is started again. A daemon that had to start anew gets the last ones MeshCore read while the radio was
READY: it reads every 5 s, from daemon 1.5.0 on, in FSK `POWER` and `FREQ` alone. To keep a `POWER`, save it in the
stack's own Settings and restart the stack (Reticulum: at most 14 dBm; MeshCom: stop it before you save). Meshtastic's
`POWER` is the TX power set in the node (0: the highest allowed), at most the saved `POWER` and the region's limit. Below
the radio's minimum it does not transmit and sends no `POWER`.
*Save (global)* stores what you changed or applied there as that radio's
`dp_<PARAM>` in its row of `config/radios.toml` ([the list file](#the-list-file)), as
`lhpc config daemon@r3 --daemon-param …` does for r3. The button beside it names the stack that runs there (*Save KISS*) and
stores the shown values as that stack's own, without those the stack sets itself: `POWER` and a value the radio does not
report only when you changed or applied it, `FREQ` not while the stack has two different frequencies; the result names what
it left out. *Daemon defaults* clears the radio's saved values and fills in the daemon's defaults. *Stack defaults* does what
*Reset to defaults* on the running stack's own panel does, without a reload of a joined Reticulum radio, and fills in what that
stack starts with; the result names the radio's saved `POWER` when it differs from the stack's default, and the values it
does not fill in, as the stack sets them itself. Both send nothing. Without live values (no
daemon, one before 1.5.0, a radio that is not ready) the panel shows the saved ones; *Apply live* is then grey, and both
*Save* buttons too while a stack runs there; the *Apply* beside a value works while the daemon answers. A client stack's panel
and `lhpc config chat@r3 --daemon-param …` save chat@r3's own set (`config/stacks/chat@r3.toml`), which chat@r3's start uses. *Save* changes
only what differs from what the panel shows; a changed value equal to what the stack would get anyway clears. *Reset* gives
the stack's defaults back, with the `POWER` saved for the radio (MeshCore and Voice: their own default); the reset of the stack's
Settings leaves the panel's values, except KISS's and Chat's `FREQ`, which the Config page shows too. A changed radio value, but not a listen-before-talk one, marks a running stack restart required (Reticulum: see above). The CLI:

```
lhpc config <stack>@<rid> --daemon-param KEY=VALUE [--daemon-param ...]   # persist
lhpc config <stack>@<rid> --apply-daemon     # push live (an app instance: while it runs there, alone on its radio)
lhpc config <stack>@<rid> --reset-daemon
```

Values are validated server-side (`daemon_control.validate_set`). An apply is `ok` only when every
SET landed: a SET the daemon answers `ERR` (or does not answer) fails with its reason; radio params
a daemon before 1.5.0 accepted with `OK` are echoed by no `GET`, so they report *sent*, not confirmed. An app
stack's apply is refused, naming the stack, on a radio another running stack uses; the radio's
claim is held from that check to the last SET, so a start cannot take the radio in between. `MODE=FSK`
switches LoRa off and breaks every stack. A SET of `MODE` puts the radio on the daemon's start values (`POWER` 10), so
LHPC sends the values in effect in the same SET: all the radio reports when the mode stays the same, `POWER` and `FREQ`
alone when it changes. It does not send `MODE` while the radio does not report them (a daemon before 1.5.0 never does, and
gets `MODE` without them), and after a `MODE` that failed it sends no other radio value.

## Position (GPS)

The daemon reads no position; the stacks that do are listed in [GPS](../gps.md).

## Notes

- **Readiness** is a read-only `GET STATUS` on the CONF socket →
  `STATUS RADIO=READY|FAILED|UNINITIALIZED … TXMODE=…`. Only `READY` counts; a reachable socket
  alone does not. No side effects, no TX.
- TX is never enabled by lhpc itself — [TX safety](../operations.md#tx-safety).
- **+20 dBm** (`high_power`): datasheet limits duty cycle ≤ 1 %, VSWR ≤ 3:1, VDD 2.4–3.7 V; nothing measures or
  enforces them. Keep the chip cooled, **warranty void if disregarded**. LoRaHAM 433 RFM98PW: no sustained +20 dBm
  (unvalidated with the module's external PA).
- The daemon runs without `-d` (no double fork), so it stays an LHPC-owned process —
  [identity-verified stopping](../architecture.md#safety-model).

## Conflicts

- A **direct-SPI radio owner** (meshtastic, reticulum or meshcore on backend `spi`) claims its radio exclusively:
  not while the daemon serves that radio, and vice versa. Per-radio model, the SPI bus lock and who
  does not take it: [architecture](../architecture.md#radios-bands-and-resource-claims).
- Client stacks obey **one app stack per radio** — see [kiss](kiss.md#notes).
