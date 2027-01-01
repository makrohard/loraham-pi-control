# Production webserver (HTTPS + mTLS)

```
Browser → HTTPS on <bind>:8443 → Nginx (TLS boundary, mTLS, source-CIDR gate)
        → Waitress over a protected Unix socket → LHPC Flask app
```

What listens and what does not is the [serving model](deployment.md#serving-model); before nginx
is up, use the CLI or a bare `lhpc web`. Desired configuration lives in
`config/local.toml [webserver]`; the Monitor view renders only the cached, proven evidence in
`state/webserver.json` and never probes the network during a page load. Operating the console
itself: [operations](operations.md).

## Contents

- [Default behaviour](#default-behaviour)
- [First-time bootstrap](#first-time-bootstrap)
- [Access modes](#access-modes)
- [Remote exposure runbook](#remote-exposure-runbook)
- [Stack web-UI proxies](#stack-web-ui-proxies)
- [Certificates and the two-CA PKI](#certificates-and-the-two-ca-pki)
- [Verifying effective state](#verifying-effective-state)
- [Applying changes and recovery](#applying-changes-and-recovery)
- [Local dependencies](#local-dependencies)

## Default behaviour

`bind = 127.0.0.1`, `port = 8443`, HTTPS, loopback clients need no client certificate, remote
exposure off. Change the port with `lhpc webserver configure --port <n>` (`1024–65535`:
nginx runs without root rights, so a lower one is refused unless the box's
`net.ipv4.ip_unprivileged_port_start` allows it). This page uses `8443`. An address typed with `http://`
is sent on to `https://`, for the console and for each stack web UI on HTTPS. LHPC sets no HSTS policy:
a browser would apply it to every port of the box's name, also to the plain-http pages of other
programs. A rule that a browser kept from an older LHPC ends when it next opens the console by that
name over `https://` without a certificate warning. Nginx compresses the answers under `/static/` (scripts, styles and a missing file's error
page); pages and data go out uncompressed.

## First-time bootstrap

`install.sh` does this. By hand, from an interactive operator shell (not the web process):

```
sudo apt install -y nginx
sudo systemctl disable --now nginx.service        # keep the package, disable the ROOT service
lhpc webserver init --dns pi.local --ip 192.168.0.10   # two CAs + server cert; SANs are persisted
lhpc webserver start-service                      # generate + validate config, enable + start nginx
```

The Debian package starts a root `nginx.service`; `bootstrap-deps.sh` disables it (LHPC uses the
binary only, through the rootless `lhpc-nginx` user unit). `start-service` starts
nginx the first time (it uses `systemctl --user` and refuses to run from a managed unit). The console
is then at `https://127.0.0.1:8443/`; until then, [`lhpc web`](cli.md#web) serves it.

## Access modes

Authentication is **browser client certificate (mTLS) only**: no accounts, passwords or roles.
Every valid, unrevoked client certificate (a named device credential) has full access.

| Mode | Loopback | Remote |
|------|----------|--------|
| `local-open-remote-auth` (default) | open (no cert) | requires a valid client cert |
| `auth-everywhere` | requires a client cert | requires a client cert |
| `no-auth` | open | open (**dangerous**) |

`/webserver/ca.crt` (the server CA certificate, public, no key) answers without a client certificate in
`local-open-remote-auth` and `no-auth`; the allowed-source list still applies, and every other path keeps the mode's
rule (in `auth-everywhere` the TLS handshake itself needs a client certificate).

Decisions use the real TCP peer (`$remote_addr`); nginx blanks client-supplied
`X-Forwarded-For` / `Forwarded` and overwrites `X-LHPC-Peer` / `X-LHPC-Client-Verify` with its own
values.

Remote exposure needs a bind of `0.0.0.0`, at least one allowed source CIDR and a confirm
phrase: `enable-remote-danger` for a public range (`0.0.0.0/0`), `no-auth` or plain `http`,
`enable-remote` for the rest. `lhpc webserver configure` asks for `enable-remote-danger` when its change,
of the access mode or of the bind, newly opens the console to the network with `no-auth`. IPv6 CIDRs are rejected; `::1`
counts for local access only.

The Monitor shows a listener reachable from other machines by its worst point:

- **red**: plain `http`, or `no-auth` (one exception below);
- **yellow**: `no-auth` over https when the verified firewall limits it to an allowed range that is not public;
  a public range with client certificates over https.

With the managed firewall in use, exposure (`apply` and the boot-time bind) is gated on its live
receipt ([the three status dimensions](firewall.md#the-three-status-dimensions-and-why-green-is-strict)).

## Remote exposure runbook

Reach the console from another machine with a client certificate. Run every `lhpc` command from
an operator shell on the Pi. Replace `192.168.0.0/24` with your LAN range and `192.168.0.10`
with the Pi's LAN address. `10.42.0.1` / `10.42.0.0/24` is the box's own
[access point](wifi-access-point.md): where it exists, include it, because it is the way back
into a box that has lost its known networks and without it the console answers `403` there.
Flags: [CLI](cli.md#webserver).

1. **Name every address in the server certificate.** `configure` REPLACES each list, so repeat
   the loopback entries; then re-issue the server certificate under the unchanged CAs:
   ```
   lhpc webserver configure --dns localhost --dns pi.local \
                            --ip 127.0.0.1 --ip 192.168.0.10 --ip 10.42.0.1
   lhpc webserver tls-renew
   ```
   Adding an address later needs **both lines**: `lhpc webserver apply` never re-issues the
   certificate (the console's Apply does only to add the box's own LAN address, and stops there if that
   fails), so a SAN without `tls-renew` is saved but not served (the browser reports a name mismatch while status reports
   the config as applied). The command only writes the new certificate and the next `apply` serves
   it; the console's **Renew server certificate** also requests an nginx reload. Installed client credentials keep
   working; only `init` recreates the CAs. **Never re-run `init` on a box with a PKI**, except to
   replace [stolen CAs](#certificates-and-the-two-ca-pki): it voids every client certificate.
2. **Turn on remote access.** `--cidr` is repeatable and REPLACES the allowed list; the default
   access mode already requires a client cert off-loopback:
   ```
   lhpc webserver expose --cidr 192.168.0.0/24 --cidr 10.42.0.0/24 --confirm-phrase enable-remote
   lhpc webserver apply
   ```
   The bind change makes `apply` restart nginx ([applying changes](#applying-changes-and-recovery)).
3. **Issue a device certificate** and write its bundle to a file:
   ```
   lhpc webserver cert issue lhpc-laptop-<hostname>       # prints a ONE-TIME passphrase; record it
   lhpc webserver cert export lhpc-laptop-<hostname> ~/lhpc-laptop-<hostname>.p12   # encrypted, 0600
   ```
   The label is what the device's certificate chooser shows; prefix it with `lhpc-` and end it
   with the box's name, so a browser that knows two boxes tells their certificates apart. The
   console's **Webserver and mTLS proxy → Certificates** panel offers **Download .p12** in a
   browser on the box, and in a remote one that has a valid device certificate already.
4. **Copy the bundle and the server CA to the remote machine**, one file per `scp` (the panel
   shows equivalent commands with the box's current address, fetching the `.p12` straight from
   `config/tls/exports/`; `ca.crt` is also a plain download there,
   the path phones use):
   ```
   scp <user>@<host>:lhpc-laptop-<hostname>.p12 .
   scp <user>@<host>:loraham-pi-control/config/tls/server-ca/ca.crt .
   ```
   **Never** `scp host:{a,b}`: the last argument is the destination, so the first file
   overwrites your CA certificate. A good `ca.crt` is a few hundred bytes starting with
   `-----BEGIN CERTIFICATE-----`.
5. **Import both in the remote browser** (the CA clears the trust warning, the `.p12` is the
   credential and asks for the passphrase):
   [per-platform steps](#install-the-client-certificate-in-a-browser).
6. **Firewall.** On a box with the access point, enable its AP rules first
   ([scenarios](firewall.md#scenarios)); then run the
   [managed firewall](firewall.md#the-managed-firewall-one-command)'s command if `lhpc firewall` asks for it, or
   open `8443` in your own.
7. **Prove it:** `lhpc webserver verify`, browse to `https://192.168.0.10:8443/` from the remote
   machine and pick the `lhpc-laptop-<hostname>` certificate. Then delete the bundle on the Pi:
   `lhpc webserver cert discard-export lhpc-laptop-<hostname> && rm ~/lhpc-laptop-<hostname>.p12`
   (the certificate stays valid).

Back to loopback: `lhpc webserver disable-remote && lhpc webserver apply`, then `verify`. That is the console; an open
stack page stays open and the answer names it: `lhpc webserver proxy <page> --mode local`, then the `apply`, closes it.

**Public, no client authentication** (a trusted test rig or LAN only): `lhpc webserver expose
--cidr 0.0.0.0/0 --access-mode no-auth --confirm-phrase enable-remote-danger`, then `apply` and
`verify`. Anyone who can route to the host then reaches `https://<host-ip>:8443/` (the browser
warns about the box's own server CA).

## Stack web-UI proxies

Stack web UIs range from loopback with a login (graywolf) to all interfaces with none
(meshtasticd `:9443`) — [what actually listens](firewall.md#what-actually-listens). `lhpc`
fronts each with its own nginx listener carrying the console's mTLS + source-CIDR gate; keep the
native port firewalled and use the proxy port:

```
lhpc webserver proxy meshtastic@r2 --mode lan --port 8450 --access-mode local-open-remote-auth \
     --cidr 192.168.0.0/24 --cidr 10.42.0.0/24 --confirm-phrase enable-remote
lhpc webserver apply
```

- `--mode`: `local` (loopback only), `lan` (only `--cidr` ranges pass) or `public`
  (like `lan`; `--cidr 0.0.0.0/0` admits everyone). `local` needs no confirm phrase, even with
  `no-auth` or `http`. Non-`local` needs `--confirm-phrase enable-remote`; there a public range,
  `no-auth` or an `http` `--scheme` need `enable-remote-danger`.
- `--port`: `0` = not proxied (omitted: the saved port is kept). A page's **Settings** open on what is saved, so a
  proxy switched off shows `0`: enter a port to switch it on. An unsaved page `<page>@rN` is suggested
  8444 + its kind's index + 133 × (N − 1), the kinds graywolf 0, meshcom 1, meshcore 2, meshtastic 3, reticulum 4,
  meshcore-meshcore-node 5 (meshtastic@r2: 8444 + 3 + 133 = `8580`); a taken port moves it to the next free one,
  and none free is refused by name. While a stack's settings file does not read, no port is suggested and a save
  is refused, naming the file. A saved port never moves; any free port ≥ 1024 works.
- `--access-mode` (alias `--auth`) takes the console's values and the same client certificates.
  Pass it explicitly: a page whose stored policy is `no-auth` otherwise refuses with *elevated
  confirmation required*.
- Pages come from the manifests: every component with a client http/https web endpoint is a page
  with its own port, policy and listener. A stack's first page is addressed by `<stack>@<rid>`,
  further pages by `<stack>-<component>@<rid>`. Pages: graywolf, meshcom, meshtastic, reticulum
  (MeshChat) and meshcore (`meshcore@<rid>` = MeshCore Web UI, `meshcore-meshcore-node@<rid>` = openHop
  repeater dashboard); daemon, kiss, chat and voice have none. A new page is configured only when
  you save its panel or the bulk form. Reticulum's one page keeps its settings on whichever radio the node runs.
  Of settings saved on several radios it uses an enabled one first, then the lowest radio's; the next save leaves one.
- One port, one owner: a page's port and a stack's port setting (e.g. kiss `kiss_port`) are checked
  against every TCP listener LHPC would run, the console's port included. A save that would share a
  port, or leave 1024..65535, is refused and names the other owner. The MeshCom bridge's port 0 is
  refused too: it must equal the firmware's `XR_PORT`.

**Webserver and mTLS proxy → Web Proxies All Stacks** applies one policy (access, scheme, access mode, CIDRs) to
**every** page in one confirmed action (**LHPC Webserver** is the console's own). Existing ports
are kept; a page without one gets its suggested default. The whole set is validated first, and
any problem (confirmation, CIDRs, http + cert-auth, a port that cannot be assigned) refuses the
whole action. Activation is one Webserver Apply, behind the firewall gate. Per-stack panels still take
individual exceptions; a later bulk Apply overwrites the shared fields again.

## Certificates and the two-CA PKI

Two independent CAs (private keys under `config/tls/`, 0600; `lhpc backup` copies them into its file):

- **Server TLS CA** signs the HTTPS server certificate (DNS + IP SANs; `0.0.0.0` is never a
  SAN). `tls-renew` stays under the same CA.
- **Client-auth CA** signs device certificates and the CRL. A client CA created on the box carries
  the box's name (`LHPC Client Auth CA <hostname>`); an existing one keeps its name.

Same CAs on a second box (one device certificate for both): `lhpc backup` on the first,
`lhpc restore <file> --only pki` on the second ([cli](cli.md#restore)).

```
lhpc webserver init --dns pi.local --ip 192.168.0.10     # once; --confirm-recreate to redo
lhpc webserver cert issue lhpc-laptop-<hostname>                    # one-time .p12 passphrase
lhpc webserver cert reissue lhpc-laptop-<hostname>                  # rotate + new passphrase
lhpc webserver cert list
lhpc webserver cert export lhpc-laptop-<hostname> <path> [--force]  # write the .p12 (0600; --force overwrites)
lhpc webserver cert discard-export lhpc-laptop-<hostname>           # delete the stored .p12 (certificate kept)
lhpc webserver cert revoke lhpc-laptop-<hostname> --confirm-label lhpc-laptop-<hostname>
lhpc webserver tls-renew                                 # new server cert, same CAs
```

Each device certificate is an encrypted PKCS#12 `.p12` under `config/tls/exports/` (0600); the
private key exists only inside it. **The passphrase is shown once and never stored**; lost, it
cannot be recovered — `reissue` makes a new bundle and passphrase for the label. A bundle in the
wrong hands is withdrawn with `revoke`, then issue a fresh one. The Certificates panel's fetch
commands (user, paths, labels; `.p12` only for active certificates) show in every serving mode.

**Lifetimes.** Server and client certificates default to **825 days** (`server_cert_days` /
`client_cert_days` in `[webserver]`), with **no auto-renewal**: rotate with `tls-renew` /
`cert reissue`. The server certificate's whole span (one-day backdate included) is capped at
825 × 86,400 − 1 s, Apple's limit, whatever `server_cert_days` says; one over the cap (an older
issue, or a provisional one — see [the clock gate](#the-clock-gate)) is flagged; upgrading LHPC
does not replace it, `tls-renew` then `apply` under a verified clock does. End dates show:

- server: the Webserver panel, `lhpc webserver status` and `lhpc doctor`, with the renewal
  commands from 30 days before the end; an expired one makes `lhpc doctor` non-OK;
- client: marked in the console list and `cert list` from 60 days before expiry (active ones),
  with a `lhpc doctor` line; `cert reissue <label>`, or **Renew** in the console, and install
  the new bundle.

**Renew** stands in each active row of the client certificate table; *Reissue* on the web Doctor
page opens the same page. It asks for a confirmation, then the answer shows the new passphrase
once. Where this browser may download it, the same answer holds the `.p12`: the old certificate
may stop working immediately, so save both before you leave the page. If the answer never arrives (the
Wi-Fi drops), run `lhpc webserver cert reissue <label>` in a shell on the box.

**Who can download a `.p12` in the console:** a browser on the box, and a remote one whose device
certificate nginx has verified. In `no-auth` mode a remote one cannot, but it sees the
passphrase of a certificate it issues or renews. The [backup](operations.md#backup--restore) has no such
limit: whoever can open the console can download the private keys of both CAs in it and sign
certificates that no revoke reaches. After an incident, recreate the CAs from a shell on the Pi:

```
lhpc webserver init --confirm-recreate
lhpc webserver apply
```

No old certificate opens the console now. Issue every device a new one and install it there together
with the new `ca.crt` ([runbook](#remote-exposure-runbook), steps 3 to 5), and change the stored
passwords. Do this on every box that shares the CAs, and do not restore an older backup.

### The clock gate

A Pi has no battery-backed clock, so a box in 1970, or one whose GPS gave it a rolled-back date,
would mint material that is already expired (a clock running ahead: "not yet valid") and lock you
out.

**Gated:** `tls-renew`, `cert issue`, `cert reissue`, `cert revoke`, and `expose` when it
re-issues the server certificate (a WLAN join under an unverified clock skips the re-issue instead). The check runs before anything is written (for
`reissue`, before the old certificate is revoked). The clock counts as verified when the kernel
reports it synchronised, its estimated error is at most 1 s, and it reads no earlier than
2025-01-01 (compiled in). On a PC whose hardware clock keeps local time, the kernel never reports
that with systemd-timesyncd; there timesyncd's own mark of a good sync counts. Otherwise:

```
ERR   refusing to reissue the certificate for 'phone': the clock is not synchronised
      (no time source has set it yet). Nothing was changed. Fix the clock (see `lhpc doctor`),
      or accept the risk with --accept-unverified-clock
```

`lhpc doctor`'s `clock:` line gives the same verdict; time sources: [Clock](operations.md#clock).
`--accept-unverified-clock` proceeds for that one command only (never stored) and is separate
from `--confirm-recreate` / `--confirm-label`.

**The provisional window.** `webserver init` is not gated (firstboot runs it before the console
exists; a Lite box has no RTC and, on its AP, no NTP). Under an unverified clock it writes the
marker `config/tls/unverified-clock`, then gives the PKI a fixed validity of 2025-01-01 to
2049-12-31 instead of clock dates. While that marker is set and the clock unverified, an
`expose` or WLAN join that must add an address re-issues the server certificate in the same
window rather than refusing; with a verified clock that re-issue is clock-dated. Exposure whose address
is already a SAN changes no dates and is never gated. Within a minute of the clock becoming
verified, the console's watchdog **normalises** the server certificate and CRL (same key,
ordinary dates, nginx reloaded); the CAs keep the window, since replacing the client CA would
void every installed client certificate. `verify` and the Certificates panel show `provisional`
until then.

### Install the client certificate in a browser

Two imports on the remote machine: the **server TLS CA** (`config/tls/server-ca/ca.crt`, without
it: a trust warning) and the **`.p12`** (without it, cert-requiring modes reject the browser).

- **Firefox** (its own store): `about:preferences#privacy` → **Certificates** → *View
  Certificates*. **Your Certificates** → *Import…* the `.p12`; **Authorities** → *Import…* the
  CA, tick "Trust this CA to identify websites".
- **Chrome / Chromium / Edge** (the OS store): Settings → Privacy and security → Security →
  *Manage certificates*, or the OS tool. **Linux**: `certutil -d sql:$HOME/.pki/nssdb -A` for
  the CA and import the `.p12` into the same NSS DB. **macOS**: add both to *Keychain Access*,
  mark the CA trusted. **Windows**: *certmgr.msc* → Trusted Root (CA) and Personal (the `.p12`).
- **Android**: Settings → Security → *Encryption & credentials* → *Install a certificate*: the
  CA under "CA certificate", the `.p12` under "VPN & app user certificate".
- **iOS / iPadOS**: AirDrop or mail both files, install each profile (Settings → *Profile
  Downloaded*), finish under Settings → General → *VPN & Device Management*; for the CA also
  Settings → General → About → *Certificate Trust Settings* → enable full trust.

`400 Bad Request` with `The SSL certificate error`: the box did not accept the certificate this browser
sent (nginx shows this page for every failed client-certificate check). A browser that holds
certificates of several boxes: pick the one labelled for this box.

### Revocation

`revoke` writes the CRL first, then the inventory. A failed CRL write leaves the certificate
**active**; a failed inventory commit after it shows **`revocation-pending`** (never active);
re-running the revoke reconciles it. A damaged inventory (`config/tls/client-ca/client-index.json`
unreadable or not valid) is never overwritten: issue and revoke refuse until it is restored from a
backup or the PKI is recreated (`lhpc webserver init --confirm-recreate`); the console and
`lhpc doctor` say it needs repair. Meanwhile the CRL refresh re-signs the current CRL's revocations
unchanged, so no valid client is locked out and nothing revoked comes back; with no readable current
CRL it refuses.

`revoke` and `reissue` reload nginx: NEW connections with the old certificate are refused; one
already established may finish. If the reload fails, the command fails (exit 1, red in the
console), the revocation stays recorded and the console retries the reload on its next pass (the
message says if that retry could not be scheduled). Do not revoke again: run
`lhpc webserver apply`. `verify` does not test revocation.

**The CRL** is valid for 30 days. The console's watchdog (every 60 s on a box with the Wi-Fi
feature or with work pending, else every 300 s) rebuilds it a week before `nextUpdate` (under an
unverified clock: once it has passed) or when `lastUpdate` is in the future, keeping the CA and every revoked serial, and reloads nginx.
Under an unverified clock the rebuild uses the provisional window and is normalised later.
Without the console running, nothing rebuilds it and after 30 days nginx refuses **every**
client certificate ("400 The SSL certificate error").

**The access log** (`logs/nginx-access.log`) records every non-2xx/3xx request and, on the console
and on the stack web UIs, the first request of each TLS connection with a full handshake and a
verified client certificate, with its subject (`CN=<label>`) as the user in nginx's `combined` layout.
The query of an address is logged as `?...`: it can hold a login token (openHop's dashboard sends one).
For the same reason `logs/nginx-error.log` leaves out nginx's `[error]` lines for requests to a stack web
UI; the access log has a failed request with its status. A line of level `crit` or higher is still written and can
quote the address.

## Verifying effective state

```
lhpc webserver verify     # runs the proof checklist and persists state/webserver.json
lhpc webserver status     # renders the cached evidence (read-only)
```

The checklist covers config validity, dependencies, whether `lhpc-web` (the Waitress backend) is
active, `nginx -t`, PKI presence and the effective listeners. The presented certificate, mTLS
behaviour and revocation enforcement are proven only by the live tests with real client material;
verify does not claim them.

**Verify activates nothing.** The evidence file also keeps the *applied snapshot*: the console's
and every enabled proxy's bind/port/scheme/access mode/CIDRs as nginx last loaded them
successfully. The security pills colour a live listener from that snapshot, never from a saved
policy; a live exposed listener with no snapshot reads red (auth `unknown`) until one `apply`. It also
names the settings of every enabled saved page, its radio on or off: those the operator has applied.

**Home's Webserver box** has the worst colour of what it lists. A click on its word shows or hides one line for each
page or port that is not green, the worst first, with a link to the setting that helps; three or more of a kind share a
line. The box lists the console and the running stacks under *Running*, by radio, and under *Stopped* the installed
stopped ones that have a page or a port, with what they would open. A closed group names in red what is open without a
password, also a port that still listens although its stack is stopped.
The panels (the console's Monitor, a stack page's Info) and, for the console, `lhpc webserver status` use the same
words, and never say that remote access is closed while the listeners can't be read. A page that only this box can
reach is green, also with plain http. A page that nothing serves does not count, and its row says *proxy not active*. A
page that nginx still serves for a radio that is no longer in use links to the console's Apply, which closes it. While the listeners or the firewall can't be read, or the console is
opened through nginx and the record of the last Apply is lost, the box is never green, and a line says so (for a lost
record press Apply). The ports' own colours: [firewall](firewall.md#the-three-status-dimensions-and-why-green-is-strict).

## Applying changes and recovery

`lhpc webserver apply` (or the console's **Apply**) regenerates the nginx config and validates it
with `nginx -t` **before activating**; a failed validation leaves the previous configuration
active. It then reloads (or, for a bind change, restarts) the running LHPC-owned nginx and reports
success only once the listeners match the desired exposure.

- **Port in use**: when another program listens on the console's port or on a stack page's port
  (on the same address, or on all addresses on either side), `apply` and `start-service` refuse and
  name the port and, if there is one within 20 ports, the next free one; nginx keeps what it runs. "May be in use"
  means that the program listens on all IPv6 addresses, which can take IPv4 too. The console's
  **Use 8445** button (with that free port) saves the port and applies it. For a listener
  that is open to the network it puts the port into the listener's own form: type the confirmation there and press
  **Apply**; after an Apply from another form the message names the port to set there. From the console, a program of
  LHPC's own user on a port that nginx's settings already name is taken for nginx; `lhpc webserver apply` in a shell
  tells them apart.
- **Bind change** (loopback ↔ `0.0.0.0`, console or proxy): a reload cannot rebind a held
  socket, so `apply` restarts `lhpc-nginx` (it may log `bind() … failed` lines first). If the
  console does not come back:
  `systemctl --user restart lhpc-nginx lhpc-web` from an operator shell.
- **Apply in the console** (LHPC Webserver, Web Proxies All Stacks, a stack's own proxy, Firewall): when nginx must
  restart, the console answers with the "Restarting" page first and restarts nginx about 1 s later. After three
  such restarts within a minute, the next one waits; the old listener stays until then. The
  page does not reload itself; its button opens the console with the result of the Apply. When the console's scheme or
  port changes, or it closes to loopback while the browser is not on the box, the page links the new address, which
  shows the result too; it also does when LHPC does not know the address of the last Apply. Until the restart is done,
  the button stays on the old address: if the console still opens there, it shows the result, and why if the change is
  not in force. From HTTPS to HTTP on the same host it takes the new address already during the restart, but only when
  LHPC knows the port of the last Apply and the new port is the same; that address opens the console whether the change
  is in force or not. After a move that worked, the old address no longer opens the console, except after a change from
  HTTP to HTTPS on the same port: there it leads to the new one.
- **A radio change in the console**: Disable, Enable and Remove on the Hardware page apply the change of the radio's web
  pages themselves, through the same checks, when it changes nginx's config. They do so only when every saved webserver
  setting was in an earlier Apply and the console did not restart nginx three times in the last minute; else nginx stays
  as it is and the message says to press Apply. Enable names each page that is open again without a login, and its
  networks. On the command line `lhpc hardware remove` names `lhpc webserver apply` as the next step while nginx may
  still have a page of the radio.
- **Renew server certificate in the console**: it also requests an immediate reload of a running nginx, for the new
  certificate. Saved settings that wait for an Apply keep waiting. If the reload command fails, the message says so;
  press Apply then.
- **nginx not running**: `apply` reports **"the nginx service is not active — repair it from a shell"** and starts
  nothing; start it from an operator shell with `lhpc webserver start-service` (or
  `systemctl --user enable --now lhpc-nginx.service`).

`lhpc webserver reset-defaults` sets desired config back to loopback:8443 /
https / `local-open-remote-auth` / remote off, clears the CIDRs and disables every stack proxy (port
cleared, mode/CIDRs kept). It never deletes CA keys, certificates, the CRL, revocation history,
`.p12` exports or the session secret. While another program holds 8443, the console keeps its port.
When nginx refuses that config, nothing changes. If the server certificate is missing or damaged, run
`lhpc webserver tls-renew` on a box that has its CAs, `lhpc webserver init` on one without, then reset again.
A reload cannot move a console nginx holds on `0.0.0.0` back to loopback, so from an operator shell
reset then restarts `lhpc-nginx`; from the console it says so, and Apply completes it. `verify` then
proves the remote listener is gone. A box that came up loopback-only:
[the firewall's boot gate](firewall.md#the-three-status-dimensions-and-why-green-is-strict).

## Local dependencies

- `waitress` and `cryptography` are installed into the venv with LHPC.
- `nginx` is a system package; the installer/repair path installs it or says how, in operator
  context, never from the web service. After a manual `apt install nginx`, disable the root
  service as in [first-time bootstrap](#first-time-bootstrap).
- `lhpc-nginx.service` is one of the managed user units
  ([deployment](deployment.md#run-it-under-systemd)).
