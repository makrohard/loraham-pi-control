# Stack: Reticulum (RNS)

A [Reticulum](https://reticulum.network) node on its radio's 868 MHz band (Reticulum runs on 868 only), reaching the radio through
the LoRaHAM daemon (`backend = daemon`, the default, any radio) or driving an SPI radio directly (`backend =
spi`). No rnoded, no RNode firmware, no KISS layer: one LoRa packet is one RNS packet. The interfaces are
[loraham-rns-interface](https://github.com/makrohard/loraham-rns-interface)'s. One node per box; further 868 radios
join it — [Radios of one node](#radios-of-one-node).

| | |
|---|---|
| Components | `rns` (main — owns the radio and the shared instance; runs `loraham-rns-node`) · `rns-lora-interface` (library, build-time: the direct-SPI driver, RNS interface and service runner) · `nomadnet` (optional, interactive) · `lxmd` (optional; propagation **off** by default) · `sideband` (optional desktop GUI, `--with-gui` only) · `meshchat` (optional browser GUI) |
| Source / pin | `src/reticulum` ← `markqvist/Reticulum` · `src/loraham-rns-interface` ← `makrohard/loraham-rns-interface` · `src/nomadnet` · `src/lxmf` · `src/sideband` (installed as `sbapp` from PyPI, the version the manifest pins — a source install drops every `.kv` layout) · `src/meshchat` ← `liamcottle/reticulum-meshchat` |
| Build | a venv with `--system-site-packages` (SPI/GPIO bindings from the `python3-libgpiod` + `python3-spidev` packages, so the node needs no compiler); Reticulum + the driver; both interfaces copied to `state/reticulum/interfaces/` (`LoRaDaemonInterface.py` for the default `daemon` backend, `LoRaSPIInterface.py` for `spi`); an import probe before the marker |
| Run | `.venv/bin/loraham-rns-node --config <runtime>/state/reticulum --interface "LoRa <rid>" --ready-file <runtime>/state/reticulum/ready --client-allow <allow-list>` — it exits rather than staying up without a radio |
| Endpoints | shared instance `127.0.0.1:37428` · instance control `:37429` · client access `:4242` · optional outbound TCP to an internet peer (no listener) · MeshChat `127.0.0.1:8790` (via the LHPC proxy) · readiness = the `ready` file, written only after the node owns the instance **and** the radio is online |
| Config | `<runtime>/state/reticulum/config` (0400) from `lhpc/data/bases/reticulum.conf`, regenerated on every start — change it through lhpc. Read-only even to its owner, so a client that offers to edit interfaces cannot; lhpc replaces it by rename |
| Resources | `tcp.port.37428` / `.37429` / `.4242` / `.8790` exclusive; `daemon`: `loraham.daemon-socket.<radio>` consumer; `spi`: `loraham.radio.{radio:868}` exclusive · `spi.bus.0` cooperative · `spi.bus.0.unlocked` exclusive |
| System | with `backend = spi`: the SPI device of the [SPI policy](../architecture.md#radios-bands-and-resource-claims) ([deps](../cli.md#deps)); `spi` + `gpio` groups; `python3-libgpiod`, `python3-spidev` |
| State | `state/reticulum` (transport identity, path tables, config), `state/meshchat`, `state/nomadnet`, `state/lxmd`, `state/sideband` (their LXMF identities = the addresses contacts know). Updates and `uninstall` keep them; `lhpc clean reticulum --purge` removes them, so a reinstall gets new addresses |
| Install channel | source only |

## Contents

- [Settings](#settings)
- [Radios of one node](#radios-of-one-node)
- [Hardware](#hardware)
- [Position (GPS)](#position-gps)
- [Clients](#clients)
- [A copy of MeshChat's data](#a-copy-of-meshchats-data)
- [Internet and transport](#internet-and-transport)
- [Band limits](#band-limits)
- [Notes](#notes)
- [Conflicts](#conflicts)

## Settings

`lhpc config reticulum` or the stack's Settings panel:

| setting | default | notes |
|---|---|---|
| `backend` | `daemon` | per radio: `daemon` (through the LoRaHAM daemon, any radio) or `spi` (the direct driver, SPI radios only); a save is refused while that radio's interface runs and for `spi` on a USB radio; it takes effect at the next start |
| `frequency` | 868 500 000 Hz | `backend = spi` only (these four rows): with `backend = daemon` the radio's values are on its **Daemon radio parameters** panel ([daemon](daemon.md)); see [Band limits](#band-limits) |
| `bandwidth` · `spreadingfactor` · `codingrate` | 125 000 Hz · 8 · 5 | BW 62.5–500 kHz, SF 7–12 (SF6 needs implicit-header mode, unsupported), CR 4/5–4/8 |
| `txpower` | 14 dBm | the driver refuses anything above the band policy: 14 dBm on 868 |
| `rnode_framing` | yes | the RNode firmware's air format, so LHPC boxes and RNode devices hear each other: the driver adds the RNode header byte to every frame, splits packets at 254 bytes and programs the RNode preamble for the SF/BW (18 at SF8/BW125, 24 at SF7/BW125; measured: with 18 instead of 24 an SX1262 heard 2 of 56 frames, with 8 instead of 18 an SX127x none), at every start anew. A framed box and a bare box cannot hear each other: every box of a link uses the same setting. If the built driver predates rnode_framing, start refuses before stopping anything; update and rebuild the driver ([Notes](#notes)). In the RF log a split packet is two lines; Decrypt strips and reassembles them |
| `airtime_limit_short` / `airtime_limit_long` | 33 % (15 s) / 1 % (1 h) | advanced — the short window is a burst guard (Reticulum's RNode example value); the long one is the legal duty cycle (German and EU rules), which goes by the frequency ([Band limits](#band-limits)): the interface refuses more than its segment allows. A number above 0 up to 100 (`0.5`); a start refuses a saved text that is none and names it |
| `rns_allow` | `127.0.0.1` | client-access allow-list; drives the managed firewall |
| `enable_transport` | `No` | relay OTHER nodes' traffic between this node's interfaces — see [Internet and transport](#internet-and-transport) |
| `rf_log` | on | `logs/<rid>/rf-reticulum.log`, one per radio of the node (MeshChat's and relayed traffic included; no separate MeshChat log): every packet received (RSSI/SNR) or sent (`ok` on the radio's TX-done; `unconfirmed` when the window elapsed — the airtime was charged and it may have gone out; a duty-dropped packet writes nothing). Raw Reticulum packets: sizes, timing and signal, not contents. Read at the next start; Decrypt: [logs](../logs.md#decrypt) |
| `lora_announce_relay` | `internal` | whether the public mesh's announces may go out over the radio; `gateway` relays them. Advanced, and only read while transport is on |
| `internet_enabled` | `no` | the optional `[[Internet]]` TCP interface |
| `internet_announces` | `all` | `contacted` holds back the announces of unknown internet stations that nobody here asked for — see [Internet and transport](#internet-and-transport) |
| `internet_host` / `internet_port` | unset | its endpoint; both are required once it is enabled |
| `internet_ifac_netname` | unset | its **own** IFAC — empty for a public hub (see the table below) |
| `rns_bind` | `127.0.0.1` | the only offered value — see [Clients](#clients) |
| `ifac_netname` | unset | the LoRa interface's IFAC network name, written as RNS's `networkname` |
| `use_gps` | on | Sideband's position switch |

The IFAC passphrase lives only in `<runtime>/config/secrets.toml` (`[reticulum] ifac_netkey`),
written as RNS's `passphrase`; lhpc refuses to load that file with any group/other permission
bit (`install -m 0600 /dev/null <runtime>/config/secrets.toml` before editing), and then refuses to start
or restart the node, before it stops anything. A client (MeshChat, NomadNet, lxmd, Sideband) is then refused only
when its start would bring up the node, or with the Internet interface on. Set **both** the
network name and the passphrase, or neither — a half-configured IFAC fails the start ("interface
… was not registered"); a missing key never becomes an empty key. Pins, chip type, TCXO and PA
come from `lhpc hardware`, not settings: a wrong PA or TCXO value can damage the module.

## Radios of one node

The radio Reticulum is started on owns the node (`[[LoRa <rid>]]` in its config). A Start on another 868 radio while
the node runs asks to connect it instead — live, no restart: `lhpc stack start reticulum@<rid> --join --yes`, or
Connect on the radio's card (it runs in the background: follow it in the banner). Its card then says "Connected to the Reticulum node on <owner>"; its Stop
(Disconnect) detaches it and the node keeps running. A radio that should be connected and is not says "Not
connected — <why>" with Connect and Remove. A member's saved settings (Config or panel) reload its interface live; the owner's panel values take effect at
the node's restart. The owner's Stop
ends the node and its memberships; a restart of the owner restarts the node once and connects its radios again.
Stopping a radio's daemon takes that radio out of the node first (a member leaves; on the owner's radio the node
stops), and the confirm says so; a daemon restart keeps the node as it is (the radio's interface is back once its
daemon is ready).
MeshChat lists a newly connected radio after its own restart ([Clients](#clients)).

## Hardware

The direct driver's (`backend = spi`) boards; with `backend = daemon` the radio is the daemon's.

| `lhpc hardware` | bands | chip | driver profile |
|---|---|---|---|
| `loraham` | 868 (its 433 module: not usable for Reticulum) | SX1278 / SX1276 | RESET wired (GPIO 5 / 6); tested on the air |
| `uputronics` (and `-868`) | 868 (433 modules and `-433`: not usable for Reticulum) | SX127x | no RESET line — soft reset; tested on the air |
| `waveshare-433` | 433: not usable for Reticulum | SX1262 | |
| `waveshare-868` | 868 | SX1262 | the same pins and profile as `waveshare-433` |

**SX1262 (Waveshare LoRaWAN Node HAT).** The LF and HF boards are pin-identical (CS 21, IRQ 16,
RESET 18, BUSY 20, TXEN 6) and both carry an SX1262 — 433 does not imply an SX1268. DIO2 drives the
RF switch. The profile hints a 1.8 V TCXO on DIO3 and the driver **probes** it: a board without a
TCXO reports `XOSC_START_ERR`, so the driver falls back to the crystal and logs one notice. A BUSY
line stuck high for 1 s is a radio error.

## Position (GPS)

Only Sideband reads position: its location plugin (`lhpc_location.py` from the driver, enabled at
Sideband's start, unless you set another folder or switched it off there) reads `LHPC_LOCATION_CONF` →
`<runtime>/state/sideband/location.conf`, generated at stack start from the global plan
(controller-owned; `max_age` 30 s is the one advanced setting), so an `lhpc gps` change applies at
the next start. A start without Sideband brings up no feed. Model: [GPS](../gps.md).

## Clients

**NomadNet** is an ncurses browser: lhpc shows the command on Home and you run it in a terminal, wrapped in
`loraham-rns-client --configdir <state/reticulum> --wait 10 -- .venv/bin/nomadnet …`, a guard that
proves an authenticated shared instance exists (exit 3 otherwise); `lxmd`, Sideband and MeshChat
launch through the same guard. Never run `.venv/bin/nomadnet` directly against the owner's config:
with `rns` absent, the first process becomes the shared-instance owner and would take the radio
outside lhpc's arbitration. While it is open your node serves its pages and files.

**Client access (TCP 4242)** is for EXTERNAL clients — Sideband on your laptop, another RNS node
of yours. MeshChat joins the shared instance directly (`LocalInterface[37428]`) instead. 4242 is
loopback-only: the setting offers no other value, because the port has no authentication of its own.
From another machine use an [SSH tunnel](../ssh-tunnel.md); add IFAC keys to authenticate the interface itself.

**Sideband** is best run off the Pi (~277 MB resident, needs a display), pointed at the
client-access port. On-box it is installed only where `--with-gui` has run ([cli](../cli.md#deps)) —
gated by `python3-dev` (`sbapp` pulls `materialyoucolor`, a C++ extension without an aarch64 wheel)
and `libx11-dev` (the `--with-gui` marker; Kivy vendors its own SDL2); without `--with-gui` it is
skipped, never a build error.

**MeshChat** is an optional browser client for the same node, selected to start by default:
`lhpc stack start reticulum@<rid>` selects the node and MeshChat unless MeshChat is unticked on the
stack's Settings (per radio; the tick is saved only where it differs from the default). After an
update a radio keeps its saved choice; one with none takes the new default. A radio that joins
another radio's node starts no MeshChat. Selected is not started: a MeshChat whose build is missing
or older than its sources is `[blocked]` with the remedy LHPC prints on that line (e.g. `rebuild
first (lhpc build reticulum)`), and the stack start reports failure although the node is up — run
the printed remedy, or untick MeshChat. Start it on its own with `lhpc stack start meshchat@<rid>` or its
console row. An aiohttp
backend on `127.0.0.1:8790` plus a prebuilt frontend, with no authentication of its own, published
through the LHPC proxy ([webserver](../webserver.md#stack-web-ui-proxies)). Its venv is built
**without** system site-packages, so it cannot import the SPI driver.

At every MeshChat start LHPC sends **one announce**, the same call as MeshChat's Announce button
(`GET /api/v1/announce` on loopback), about 3 s after MeshChat answers, so the box is
discoverable on the air without anyone pressing it; a failed announce is logged in the post-start log and the start stands. LHPC writes nothing into
MeshChat: its own auto-announce setting stays yours.

MeshChat reads the interface list **once, at startup**: after an interface change, restart it
(`lhpc stack restart meshchat@<rid>`), or its Interfaces page shows the old list next to live counters
(e.g. `Disabled` with `Connected`).

A member radio (connected live to the node) shows `Disabled` next to `Connected` in MeshChat: it is
attached live and kept disabled in the config on purpose; connect or disconnect it on its LHPC card,
not in MeshChat.

*Interfaces and transport stay LHPC-owned* (rendered from `bases/reticulum.conf` on every start).
The `0400` config refuses a MeshChat edit, and the proxy refuses (404) the seven routes that
attempt it — the component's `proxy_deny_paths`; re-audit that list at every version bump.
Reading works: the Interfaces page lists what lhpc configured.

The frontend is **shipped prebuilt** as package data (no npm on the box), built from the pinned commit with
MeshChat's own frontend build. A pin move that changes `src/frontend`, another script or HTML file under `src/`,
`package.json`, `package-lock.json` or a build configuration replaces `lhpc/data/meshchat-dist` with the
new `public/`. The backend is installed from `meshchat-constraints.txt`, an exact closure re-checked at
each bump. Its `rns` is the node's wheel (below); its `lxmf` is MeshChat's own pin in its own venv,
re-checked against the node's shared instance at each bump.

MeshChat starts through LHPC's `lhpc/data/scripts/meshchat.py`, which changes three things in LXMF and then runs
MeshChat's own `meshchat.py`; the source stays unchanged. MeshChat's settings load with LXMF 1.3.0 and newer. And a
message that needs a stamp with a cost above 26, for a contact or a propagation node, fails: each step up doubles the
work. With a ticket from the contact, a message needs no stamp for that contact. For the same reason MeshChat's own
propagation node, if on, passes no messages on to a node that it has no key for yet, if that node asks for more or has
LXMF before 1.3.1, which does not take a new key. MeshChat's node asks its senders for 22.5, LXMF's default, which is
much work for a sender with LXMF 1.2.1.

A contact with LXMF before 1.3.0 and a propagation node with LXMF before 1.3.1 take only stamps of an older form,
which is slow to make. MeshChat makes that form when the last announce shows such a version, or when it has kept none,
up to a cost of 20; a message that needs more fails. The announce is all it has to go by, so a program that announces
in another way may get the form it does not take. A contact with LXMF 1.3.0 and a Reticulum before 1.6.2 takes only
the older form too, but its announce does not show it: if it insists on stamps, it drops the message, though MeshChat
shows it as delivered. The LXMF of an earlier build makes only the older form, so the limit is 20 for all contacts and
nodes until MeshChat is built again.

**Versions.** lxmd, nomadnet, Sideband and MeshChat install RNS from the `src/reticulum` checkout, so they run
the node's Reticulum; a moved pin marks them for a rebuild. They install the wheel the node
builds from its checkout, and their own installs (and the node's later one) are held to that wheel
file (a pip configuration may still move where pip installs; the build then fails at the step after
its final pip install, which checks that the venv runs that wheel from the venv): nomadnet and Sideband take
the LXMF version pip resolves under the node's RNS constraint, and lxmd runs the `src/lxmf` checkout.
MeshChat installs its own pinned LXMF from `meshchat-constraints.txt`. That LXMF needs Reticulum 1.6.2 or newer; with an
older one as the node's Manual Pin, MeshChat's build stops.
`lhpc status --versions` shows each client's `rns`/`lxmf` and names a package they run in more than one
version. For `lxmf` that can happen: nomadnet and Sideband take the newest that fits at each build.

**Your own Sideband version.** Sideband's Manual Pin is the version number of its program on PyPI (`sbapp`), not a commit.
On the lane `manual` an update looks that version up, and the build that follows installs it; pip checks the download
against PyPI's own checksum. A version that is gone changes nothing. The checkout `src/sideband` stays at Known working.

MeshChat's own **propagation-node** switch (off by default) lives in its SQLite settings and is
reachable over its WebSocket, so no proxy rule covers it. On while `lxmd` runs, the node has two
propagation nodes — duplicate storage and announces.

## A copy of MeshChat's data

Before a build that brings another LXMF, copy MeshChat's data, for the case that MeshChat does not work with it
afterwards. Stop MeshChat (`lhpc stack stop meshchat@<rid> --yes`), run this, then start it. It copies the data to
`~/meshchat-before`, then builds MeshChat. If `~/meshchat-before` is there from an earlier time, rename it first. With
LHPC in another folder than `~/loraham-pi-control`, change that path here and below. If there is no
`~/loraham-pi-control/state/meshchat`, MeshChat has no data yet, as its first start makes that folder: run only the last
line.

```bash
mkdir -m 700 ~/meshchat-before &&
cp -a ~/loraham-pi-control/state/meshchat ~/meshchat-before/part && sync &&
mv -T ~/meshchat-before/part ~/meshchat-before/meshchat &&
lhpc build meshchat --yes
```

If it breaks off and there is no `~/meshchat-before/meshchat`, the copy is not complete: remove `~/meshchat-before` and
run all of it again (on a full disk, make room first). If it is there, the copy is good: run only the last line again.
After a power cut or restart of the box, stop MeshChat again first, here and below: the box can start it by itself.

**Put it back.** Stop MeshChat, run this once, then start it. Messages and contacts that came after the copy are not in
it; what MeshChat had until then stays in `~/meshchat-after`:

```bash
ls -d ~/meshchat-before/meshchat &&
mv -T ~/loraham-pi-control/state/meshchat ~/meshchat-after &&
mv -T ~/meshchat-before/meshchat ~/loraham-pi-control/state/meshchat
```

If `~/loraham-pi-control/state/meshchat` is not there, run only the last line. Else, if `~/meshchat-after` is there
already, rename it and run this again.

**Back on an LHPC with an older LXMF**, stop MeshChat, build it there, then start it. Without that, its settings do not
load:

```bash
lhpc build meshchat --yes
```

The older LXMF does not see what the newer one stored: tickets, lists of received messages, most stamp costs, and most
messages that MeshChat's own propagation node took in. Until a contact announces again, a message to it can read
"delivered" though the contact dropped it.

## Internet and transport

Two independent switches, both **off** by default: an internet link for *your own* traffic, and
relaying *other people's*.

| state | what it means |
|---|---|
| `internet_enabled = yes`, `enable_transport = No` | **this node** reaches the wider Reticulum network through the TCP interface. Nothing is relayed. |
| `enable_transport = Yes` | third-party traffic may cross **between** this node's interfaces — radio ↔ internet, and to clients on `:4242`. |

**The Internet interface** is an outbound `TCPClientInterface` to a public hub or to another node
of yours: set `internet_host` and `internet_port`, then enable it. It opens no listener and needs
no firewall rule.

From the CLI ([config](../cli.md#config)) set the endpoint before enabling it:

```bash
lhpc config reticulum internet_host <host>
lhpc config reticulum internet_port <port>
lhpc config reticulum internet_enabled yes
lhpc stack restart reticulum@<rid> --yes
```

The stack restart restarts the node and a MeshChat that was running or is selected, so MeshChat
shows the new state after its own restart. It does not bring MeshChat up where it is unticked (and
was not running), on a radio that joins another radio's node, or when it is `[blocked]` (not built);
then start it with `lhpc stack start meshchat@<rid>` or its card, after the printed remedy if blocked.

Enabling it without a complete endpoint is refused on save (an unreachable target is tolerated,
`panic_on_interface_error = No`). Once connected, your announces reach the internet-side mesh and
theirs reach you.

**Fewer writes to the SD card:** a public hub passes on thousands of announces an hour, and MeshChat writes
each one to its database. `internet_announces = contacted` holds back the announces of internet stations that
Reticulum does not know and nobody here asked for, so MeshChat does not write them:

- Such stations do not appear by themselves in MeshChat, NomadNet and Sideband once the limit has begun: when three of
  their announces come within about 10 seconds. On a public hub that is at once, so the first few still appear; on a
  quiet link, such as one to another node of yours, many or all do. Stations heard by radio appear as before.
- Stations already in MeshChat's list stay there; an internet one is refreshed again once you write to it.
- An address you type in, or have already, is found, and messages go both ways. Its announces are taken in
  again until a message to it fails or, with transport off, until Reticulum restarts.
- A message that failed because an internet station was offline may not go out again by itself: send it again.
- When a stranger on the internet writes to you first, the message arrives and you can answer, but MeshChat
  shows "Anonymous Peer" in place of the name.
- With transport on, the devices behind this box do not hear of the held-back stations either, also with
  `lora_announce_relay = gateway`.
- The first start with `contacted` deletes Reticulum's saved path list once, as every station in it counts as
  known. With transport on, all paths then have to be learned again, the radio ones too, also while the
  Internet interface is off.

**IFAC on that interface is its own**, never the radio's:

| the interface points at | IFAC |
|---|---|
| a public hub or testnet | **none** — the hub does not have your passphrase, and an IFAC'd link would pass nothing |
| another node of yours | shared with that peer; legitimately the same value as LoRa if you treat them as one private network |

Set `internet_ifac_netname` **and** `[reticulum] internet_ifac_netkey` in `config/secrets.toml`,
or neither: lhpc refuses to generate a half-configured link and blocks the start (upstream would
accept either half alone). Two peers whose pair differs drop every packet, silently on both ends.

**Interface modes are LHPC's** — client access `gateway`, the internet side `boundary`.
With transport on, stations this node already knows are found from the internet; by default a request
from there for an unknown station is not sent over the radio. Requests from the radio and from this box
still go out. The one setting is the radio's mode, `lora_announce_relay`, read only while transport is on:

| `lora_announce_relay` | what goes out over the radio |
|---|---|
| `internal` *(default)* | your own announces, your clients', and those heard on the radio — **not** the public mesh's; paths to internet nodes still resolve on demand |
| `gateway` | those too, so radio peers discover internet-side nodes by themselves (not those that `internet_announces` holds back) — and the internet's requests for unknown stations |

Relayed traffic cannot bypass the airtime limiter: `airtime_limit_short`/`_long` are enforced and
persisted by the LoRa interface, so it is queued or dropped at the limit.

## Band limits

| band | default | limit | licence |
|---|---|---|---|
| 868 | 868.500 MHz | 25 mW ERP (14 dBm), duty per sub-band | none (SRD) |

25 mW is ERP, antenna gain included: with a gain antenna turn the power down.

**Permitted segments** (driver `PERMITTED_SEGMENTS`, BNetzA Vfg. 91/2025 / ERC 70-03). The driver
refuses anything else; an operator limit may only tighten a ceiling:

| segment | hourly duty ceiling |
|---|---|
| 863.0–865.0 MHz | 0.1 % |
| 865.0–868.6 MHz | 1 % |
| 868.6–868.7 MHz | *alarm systems only — refused* |
| 868.7–869.2 MHz | 0.1 % |
| 869.2–869.4 MHz | *alarm systems only — refused* |
| 869.4–869.65 MHz | 10 % |
| 869.65–869.7 MHz | *alarm systems only — refused* |
| 869.7–870.0 MHz | 1 % |
| 433.050–434.790 MHz | 10 % |

The **whole occupied bandwidth** must fit inside one segment: 869.500 MHz is legal at 125 kHz but
not at 500 kHz, which spills outside the 250 kHz-wide 10 % segment. A channel that matches no
segment is refused, never defaulted.

**Duty cycle.** Airtime is reserved *before* transmitting and written to disk, so a restart or
crash loop cannot wipe the hour's accounting; an unconfirmed transmission stays charged. Corrupt
accounting state blocks transmit, never receive.

## Notes

| symptom | cause |
|---|---|
| start fails, "another Reticulum shared instance already owns this configuration" | a stray `rnsd`/node is running; stop it |
| start fails, "interface … was not registered" | the radio or the SPI lock failed — the log above it names which |
| "SPI bus lock not acquired within 2s" | a peer holding `spi0.lock` is wedged (usually a stuck daemon) |
| TX seems to stall | the airtime limiter may be holding packets: one not sent within 120 s is dropped, and its line in the node's log (`dropped … bytes`) names the last airtime limit seen while it waited, if there was one: check the airtime limits |
| another Reticulum device does not appear, though the RF log shows its packets | possibly its Reticulum: older than 1.6.1, it sends announces and path requests without a stamp, and from 1.6.2 on (LHPC's is) Reticulum drops them; at LHPC's log level the node's log does not say so. Update that device |

- A start refused because the built driver predates `rnode_framing`: update and rebuild the driver.

  ```
  lhpc update reticulum --source pinned --yes
  lhpc build reticulum --yes
  ```
- `rnstatus` interface counters are the RX/TX evidence; `Valid announce` is not logged at the
  default log level, so grepping the node log proves nothing.
- With `backend = spi`, a frame with a bad CRC is logged with a running count (the daemon backend drops it inside
  the daemon).

## Conflicts

- `backend = daemon`: a client of its radio's daemon, as every daemon stack (one app stack per radio).
- `backend = spi`: the radio claimed **exclusively** — not with the daemon serving that radio (and so not with its
  clients), not with meshtastic there; another radio's daemon coexists (the 433 daemon and Reticulum on 868).
- `spi.bus.0.unlocked` (`backend = spi`): `meshtastic + reticulum` is refused on any band pair
  ([architecture](../architecture.md#radios-bands-and-resource-claims)).
