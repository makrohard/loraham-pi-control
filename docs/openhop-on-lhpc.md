# openHop on LHPC

How to use the openHop repeater when LHPC runs it: the MeshCore stack in mode `chat+repeater` or
`repeater` ([stack reference](stacks/meshcore.md)). openHop is upstream's software, used as
upstream ships it. LHPC keeps only what it must own: the radio, the network access, the files,
the clock and its own chat node. Everything else is set in openHop, the upstream way.

## Contents

- [Where the settings live](#where-the-settings-live)
- [Who owns what](#who-owns-what)
- [Name, behaviour, password, identity, duty cycle](#name-behaviour-password-identity-duty-cycle)
- [Policy rules](#policy-rules)
- [Automatic login](#automatic-login)
- [Position (GPS)](#position-gps)
- [MQTT](#mqtt)
- [Waev Outpost](#waev-outpost)
- [Waev companion](#waev-companion)
- [Glass](#glass)
- [Room servers and further companions](#room-servers-and-further-companions)
- [Restart](#restart)
- [The companion slot](#the-companion-slot)
- [What stays unavailable](#what-stays-unavailable)
- [Backup, restore, purge](#backup-restore-purge)

## Where the settings live

openHop keeps its configuration in its own file, one per instance:
`<runtime>/state/<rid>/openhop/config.yaml` (0600, in a 0700 directory). Its dashboard and Glass
save there as upstream does.
At every start LHPC reads that file with upstream's own loader, puts its values over the keys
it owns, and writes the file back with a block on top:

```yaml
lhpc_managed:
  note: Set by LoRaHAM Pi Control at every start. ...
  keys: [radio_type, radio, http.enabled, http.host, http.port, storage.storage_dir, ...]
  lhpc_one_store: [repeater.node_name, repeater.mode, ...]
```

`keys` lists what LHPC replaces at every start; `lhpc_one_store` lists what lives only in this
file (next section). Everything else in the file is yours. Edit the file by hand only while the
repeater is stopped: a running openHop rewrites the whole file on its next save.

## Who owns what

| setting | owner | change it in |
|---|---|---|
| radio (frequency, bandwidth, SF, CR, TX power, radio type); CAD | LHPC | LHPC Settings (MeshCore): the preset, and the Daemon radio parameters panel; on [backend `spi`](stacks/meshcore.md#backends) the preset, frequency and TX power on the Config page, CAD at openHop's own defaults. On backend `daemon` a value applied live on the Daemon page holds until the next start ([after a restart of the daemon: the last one MeshCore read](stacks/daemon.md#radio-parameters)); with daemon 1.5.0 or later a radio value, in FSK only `POWER` and `FREQ`, reaches openHop and the chat node within about 5 s; the radio text openHop sends over MQTT changes at its next start |
| HTTP bind (`127.0.0.1`, port 8000 on r1, + 133 per further radio; reached through LHPC's proxy), storage folder | LHPC | — |
| where the position comes from while `use_gps` is on; time sync (always off) | LHPC | LHPC GPS / Settings |
| LHPC's chat node (`chat+repeater`): its key, bind address, port, idle timeout (none), name, advert name and location | LHPC | LHPC Settings (MeshCore) |
| the dashboard's login-signing secret, how long a login lasts (12 h), first-run setup | LHPC | — |
| repeater name, behaviour (`forward`/`monitor`/`no_tx`), dashboard password, repeater identity, duty cycle | **one store** | openHop while running, LHPC Settings while stopped |
| mesh (region, flood policy, path hash, loop detection), delays, advert rate limits | you | openHop |
| policy engine, transport keys | you | openHop |
| MQTT brokers, Glass (except its certificate folder), sensors, web frontend, API tokens | you | openHop |
| room servers, further companions | you | openHop |
| position (`repeater.latitude/longitude`), owner info, guest password, intervals | you | openHop |
| GPS precision, "advertise GPS location", fallback to the set position; all of GPS while `use_gps` is off (time sync stays off) | you | openHop |
| how long the database keeps its data (`storage.retention`), web server limits (`http.thread_pool`, ...), the chat node's other settings (`max_contacts`, ...; a start in mode `repeater` drops them with its entry) | you | openHop's file |

openHop's log level (`logging.level`) is kept in its file, but LHPC's host logs at INFO
whatever it says.

A change of an LHPC-owned value made in openHop (dashboard, CLI, Glass, a config import) is
refused before openHop applies it. The API answer, the CLI and the dashboard's Terminal show
"Managed by LoRaHAM Pi Control: change it in LHPC Settings (MeshCore)."; openHop's Radio and
Repeater settings pages show only their own generic "Failed to update settings" (they do not
display an error's text). Sending an unchanged value passes, so those pages save normally. The CLI refuses `set radio`, `set freq`, `set tx`, `tempradio`, `http start` and
`http stop` by name.

## Name, behaviour, password, identity, duty cycle

openHop's file is authoritative for these five after the first repeater-mode start, and LHPC Settings shows
its values:

- **Repeater running:** change them in openHop. LHPC Settings shows the file's values and
  refuses a save with "the repeater is running: change it in openHop".
- **Repeater stopped:** LHPC Settings writes them into the file (exactly the changed key).
- **Before the first repeater-mode start** they stay in LHPC's settings and secret files; that
  start copies them into the file and, once the file is on disk and openHop can run with it, removes
  the copies in LHPC's settings; the secret files stay. A restart of a running chat
  node cannot be that first start: stop the stack, then start it.

LHPC's own rules apply to its writes: the name is required and should not be your callsign, the
password is 15-128 printable ASCII characters without spaces.
openHop's own rules differ (its password change asks for 8 characters; a shorter password in
the file still logs in). Newer openHop versions take no new password over 15 bytes, so 15 such
characters fit both rules. A password openHop stored hashed, or in a file of its own
(`repeater.security.credentials_file`), is kept; LHPC cannot show it, and you change it in openHop.

A repeater name equal to the operator callsign, or a plain-text dashboard password outside LHPC's rule,
set in openHop is kept, and the start shows it as a `[warning]` line, e.g. "Repeater name equals the
operator callsign (set in openHop)". A start is refused only when openHop could not run with it: an
empty name, an unknown behaviour, a password that is empty, or neither text nor openHop's hash, a duty
cycle per minute openHop's own airtime code cannot compute with, an identity that is not a key, or a
file openHop's own loader cannot read. openHop at its pinned version cannot run with these; LHPC
Settings asks for 1-100 % (its input range, not one of them).

**Duty cycle.** LHPC's `airtime` (%) is openHop's `duty_cycle.max_airtime_per_minute`
(10 % = 6000 ms per minute). openHop can turn the enforcement off; the repeater then transmits
without a duty-cycle limit, and keeping your band's legal duty cycle is up to you.

**Vanity key.** openHop's vanity key generator runs inside the repeater. Long prefixes can block
it; prefer one to four hex characters.

## Policy rules

A rule of openHop's policy with an empty `all` list, or with both `all` and `any`, matches no packet. With MeshCore
stopped, change such a rule in the file `state/<rid>/openhop/policy.yaml`, not in the table on openHop's page, which
shows only one of two lists. Take the `any` list out of a rule that has both. Then put this `all` list, which matches
every packet, in the place of each empty `all`, indented as it was; a rule written for an older openHop then does what
it did there:

```yaml
all:
- {field: payload_type, op: not_equals, value: -1}
```

## Automatic login

While the dashboard is running and proxied, its panel under the stack's Web Proxies has the link "Open it logged in". It
opens openHop as its `admin`, without the password: whoever can open the LHPC console can use it.

The link carries a ticket that works once and for 30 seconds. openHop's process checks it and issues its normal login. The
ticket stands behind the `#` of the address, which a browser does not send to a server. With a ticket that is used or too
old the login page appears, unless this browser is logged in already. When the login-signing secret is missing or
unusable, the console says so instead of opening openHop, and names its file: LHPC makes a new secret at a restart only
when that file is gone.

## Position (GPS)

With `use_gps` on, LHPC feeds openHop the box's position and openHop may still change the position it advertises
([MeshCore](stacks/meshcore.md#position-gps)). With `use_gps` off the `gps` section is yours; do not point it at the
receiver LHPC's GPS already uses (they would clash).

## MQTT

openHop's MC2MQTT observer, unchanged: Settings → MQTT in the dashboard, including the bundled
presets (Waev, LetsMesh, MeshCore.CA, MeshMapper, meshat.se, chimesh). It starts by itself once
a broker is set and publishes every packet the repeater hears, a retained status (name, radio,
statistics, position if known) and optionally its neighbours: **everything heard, other people's
packets included, goes to the chosen platform.** openHop has a position-precision setting.
Brokers that use JWT sign with the repeater identity and need a correct clock; after a boot
they connect once LHPC has set the time (NTP or GPS). Outbound connections are not blocked by
LHPC's firewall.

## Waev Outpost

A plugin from openHop's catalogue (dashboard → Plugins), served by the repeater under
`/plugins/waev.outpost/` and reachable through the same LHPC proxy page. It can be made the main
frontend (Settings → Web). It calls the same routes as the dashboard, so the same refusals and
notices apply. Its chat with LHPC's chat node uses the companion slot (below). Its guest door (a
port you choose, 8010 unless changed, off until you turn it on) is closed by LHPC's firewall in
secure-default mode until you add an [open port](firewall.md#open-ports) for it:

```
lhpc firewall open-port add Outpost 8010
```

Then run the [managed firewall](firewall.md#the-managed-firewall-one-command)'s command, only if `lhpc firewall`
asks for it.

## Waev companion

The Waev web companion (dashboard → Plugins) connects its page to the Waev engine on port 8792 over
plain `ws://`, and the engine checks your sign-in with openHop over plain http, so behind LHPC's https
proxy it does not work. Only on a network you trust: serve the openHop page over plain http and open port
8792 from the home network (`<lan-cidr>` below). openHop's login and the companion's token then cross that
network unencrypted. **Also set `repeater` → `port` in the plugin's settings (8000 by default) to the port in
the address of your openHop page** (LHPC suggests 8449 on r1, 8582 on r2) and restart the plugin.

```
lhpc webserver proxy meshcore-meshcore-node@r1 --mode lan --cidr <lan-cidr> --scheme http \
     --access-mode no-auth --confirm-phrase enable-remote-danger
lhpc webserver apply
lhpc firewall open-port add Waev 8792
```

Then run the [managed firewall](firewall.md#the-managed-firewall-one-command)'s command, only if `lhpc firewall`
asks for it.

The next two steps are written from the plugin's files and not tested yet:

1. Open the openHop page at its `http://` address and log in there: the login of the https page does not carry
   over. Then open `/plugins/waev.companion/` at the same address.
2. In Waev, Settings → Connection: choose the companion on this repeater. If it asks for an address, enter `127.0.0.1`
   and the Companion port of LHPC's chat node (5000 on r1, 5133 on r2; only in
   [mode](stacks/meshcore.md#mode) `chat+repeater`). [The companion slot](#the-companion-slot) takes one program at a
   time: stop the MeshCore Web UI and the CLI first.

Back to https:

```
lhpc webserver proxy meshcore-meshcore-node@r1 --mode lan --cidr <lan-cidr> --scheme https \
     --access-mode local-open-remote-auth --confirm-phrase enable-remote
lhpc webserver apply
lhpc firewall open-port remove Waev
```

Then run the [managed firewall](firewall.md#the-managed-firewall-one-command)'s command, only if `lhpc firewall`
asks for it.

## Glass

Enable Glass in openHop (dashboard or the file: `glass.enabled`, `base_url`, `api_token`,
`verify_tls`), the upstream way. LHPC owns only the certificate folder
(`state/<rid>/openhop/glass`). Glass may adopt the repeater, push transport keys and policies, change
the behaviour (`set_mode`), run diagnostics and renew certificates. A radio change or an update
of an LHPC-owned value is refused. **Glass's config export gives Glass the whole file, keys and
passwords included.**

## Room servers and further companions

Create them in openHop (dashboard → identities). They are yours, stored in openHop's file and
database. Give a room server an admin or guest password: openHop accepts one without, but skips it
at the next start. LHPC's chat node is the companion entry with LHPC's chat key; openHop cannot
change or delete it, and LHPC never touches the others. If another companion already uses the chat
node's name with a different key (an old entry after a chat key change, or a restored backup of
another box), the LHPC save and the start refuse: "An openHop companion already uses this name with
a different identity key; remove the old entry in openHop or choose another name."

openHop binds further companions to `0.0.0.0` by default. With LHPC's firewall in secure-default
mode they are reachable only on the box. In compatibility mode they are reachable from the LAN
(LHPC does not control who connects to them): set their `bind_address` to `127.0.0.1` unless you
need that.

## Restart

openHop's restart (dashboard, CLI `reboot`, Glass) runs LHPC's own `lhpc stack restart meshcore@<rid>`,
so a "restart to apply" works and LHPC's view of the stack stays right. With an unusable openHop file or login-signing
secret the restart is refused before its stop: the node keeps running, and the message says what is wrong.

## The companion slot

LHPC's chat node serves one Companion client at a time: `meshcli`, the MeshCore Web UI and a browser chat in the
dashboard or Outpost share one lock; further companions are not part of it
([MeshCore](stacks/meshcore.md#command-line-client)).

## What stays unavailable

| feature | why |
|---|---|
| setup wizard | LHPC completes the first-run setup |
| CAD settings and calibration | channel access is the daemon's job; on backend `spi` openHop runs with its own defaults |
| openHop's own updates (check, install, channel) | LHPC installs and updates the stack |
| chat node advert name and location in the dashboard | LHPC owns its chat node (Settings, GPS) |
| radio settings | LHPC owns the radio (Settings) |

These answer "Managed by LoRaHAM Pi Control" (the API answer; the pages that call them show
their own error handling). Updates come with LHPC: a stack
update rebuilds openHop's environment, and packages a sensor installed there by itself are
expected to be gone afterwards.

## Backup, restore, purge

The backup (`lhpc backup`) includes `state/openhop` and each listed instance's `state/<rid>/openhop`: the
config file with the identity and passwords, `policy.yaml`, Glass certificates and the databases; of each plugin
its settings (`state.json`: version, on/off; its own `data/`), not its program. After a restore reinstall each
plugin from the catalogue (dashboard → Plugins): its settings and on/off come back. The GPS file is on tmpfs and
is not in it. `lhpc clean meshcore --purge` removes the folder; a reinstall is then a new repeater.
