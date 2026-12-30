# Firewalling the host

`lhpc` gates its **own** console (bind + source CIDR + client certificate), but some stacks open
ports on **all interfaces** with no authentication. Either let `lhpc` render an nftables ruleset
in its own `table inet lhpc` and install it with **one sudo command** (the managed firewall), or
lift the raw `nft` rules into your own firewall. `bootstrap-deps.sh` installs nftables.

## Contents

- [What actually listens](#what-actually-listens)
- [The managed firewall: one command](#the-managed-firewall-one-command)
- [How it protects your existing configuration](#how-it-protects-your-existing-configuration)
- [Modes](#modes)
- [Open ports](#open-ports)
- [The three status dimensions (and why green is strict)](#the-three-status-dimensions-and-why-green-is-strict)
- [Scenarios](#scenarios)
- [Reset / undo](#reset--undo)
- [Doing it entirely by hand](#doing-it-entirely-by-hand)
- [Scope and deliberate limitations](#scope-and-deliberate-limitations)

## What actually listens

| Port | Who | Bind | Auth | Managed-firewall row |
|---|---|---|---|---|
| 4403 | meshtasticd API | all interfaces | **none** | **deny-default** (checkbox to allow, with warning) |
| 9443 | meshtasticd web UI | all interfaces | **none** | **deny-default** (reach it via its proxy page, `meshtastic@<rid>`) |
| 24380 | Meshtastic bridge (backend `daemon`) | loopback hardcoded | **none** | **deny-default** |
| 8001 | KISS/TCP TNC | loopback default | source allow-list | direct-access row |
| 5000 | MeshCore companion | loopback default | source allow-list | direct-access row |
| 8000 | openHop repeater dashboard (MeshCore repeater modes) | loopback hardcoded | password (JWT) | already safe (reach it via its `meshcore-meshcore-node@<rid>` proxy page) |
| 7000 | MeshCom bridge | loopback default | password<sup>†</sup> | direct-access row |
| 8080 | Graywolf web UI | loopback hardcoded | password | already safe (reach it via its `graywolf@<rid>` proxy page) |
| 8788 | MeshCore Web UI | loopback hardcoded | **none** | already safe (reach it via its `meshcore@<rid>` proxy page) |
| 8790 | MeshChat (reticulum) | loopback hardcoded | **none** | already safe (reach it via its `reticulum@<rid>` proxy page) |
| 37428/37429 | Reticulum shared instance / instance control | loopback hardcoded | **none** | already safe |
| 4242 | Reticulum client access | loopback (bind locked) | source allow-list (`rns_allow`), no app auth | already safe (bind locked to loopback) |
| 18083/12323 | MeshCom QEMU | loopback hardcoded | — | already safe |
| 8443 | lhpc console (nginx) | loopback until exposed | mTLS | proxy ingress (auto-allowed when exposed) |
| one per proxied page `<page>@rN` ([port rule](webserver.md#stack-web-ui-proxies)) | stack proxy pages | loopback until exposed | mTLS | proxy ingress (auto-allowed when exposed) |

Each instance port above is r1's; on rN it moves by 133 × (N − 1). Fixed: 37428, 37429, 4242 and 8790 (one
Reticulum node) and the console's 8443.

<sup>†</sup> `auth: none` while meshcom is installed from the [binary channel](provenance.md)
([why](stacks/meshcom.md)); the direct-access checkbox then carries the unauthenticated-exposure
warning.

meshtastic 4403/9443 have no upstream option to bind to loopback; the managed firewall blocks
them by default, and the web UI's sanctioned path is its mTLS-gated
[proxy page](webserver.md#stack-web-ui-proxies).

## The managed firewall: one command

On the **Apps** page, open the controller row's **Firewall** panel (the Home page's Firewall
line links there; CLI: `lhpc firewall`). Pick a mode and tick any direct-access exceptions. Unless the
panel or `lhpc firewall` says not to run the apply command, run the two shown commands once — the first writes
the root script and runs it, the Webserver Apply then activates the listeners the firewall was gating:

```bash
lhpc firewall --script > /dev/null && sudo bash ~/loraham-pi-control/config/files/firewall/firewall-apply.sh
lhpc webserver apply
```

The script (rendered by `lhpc`, run by you) installs a root-owned helper and five systemd
units, applies the ruleset and runs a live check. **Until you run it, nothing is filtered**, and
`lhpc firewall` and the Home page say *setup required*.

**After that LHPC applies its own changes**: it sends the saved settings to the root helper when you save the
firewall settings, before a start or a Webserver Apply goes on, after a change in the console, and in the
console's [maintenance pass](operations.md). The helper checks them as it does for the command. The Firewall panel and
`lhpc firewall` say whether LHPC applies changes itself or why it did not. While the live rules are not verified or a
cleanup is pending, the Home page says the same; Home and `lhpc firewall` show the command only when it is needed.
**Apply & commands** on that panel has a button below each of the two commands above. **Apply** asks the helper at once
for what is not applied yet, also for what it refused before, and shows the result or why not; where it is missing, the
page says why.
**Apply web server** does what `lhpc webserver apply` does. You need the firewall command again:

- after an LHPC update that changed the firewall helper;
- when the live rules are not the ones applied last.

**Transition cleanup.** After a change, for example when you removed a radio, an old port that a program still uses
stays open or blocked as before: *Transition cleanup pending*, and `TRANSITIONAL` in what the apply command prints. LHPC
ends that itself when it can establish that none of the old ports is still in use, normally within 5 minutes; a web
page leaves its old port with a Webserver Apply. If the cleanup stays pending, or where LHPC does not apply its own
changes yet, check that no program uses the old ports, then run the cleanup command on the Firewall page.

**Switch it off and on** on the panel or with `lhpc firewall off` and `lhpc firewall on`. Off: LHPC no longer
filters incoming connections; other firewalls and network restrictions may still apply. Your settings are kept.

To verify on demand:

```bash
sudo systemctl start lhpc-firewall-check.service
```

The Home page's Firewall line then reads, for example:

- `Firewall: Active — Secure default · Config ✓ · Boot ✓ · Live ✓`
- `Firewall: Active — Compatibility · unwanted stack ports blocked · Config ✓ · Boot ✓ · Live ✓`
- `Firewall: Active — Secure default · allows unauthenticated 4403 · Config ✓ · Boot ✓ · Live ✓`
- `Firewall: Transition cleanup pending · Secure default`
- `Firewall: Update required — re-apply the firewall after the update · Config ✓ · Boot ✓ · Live ?`
- `Firewall: Changes pending · Config ✗ · Boot ✓ · Live ?`
- `Firewall: Off — LHPC blocks nothing`
- `Firewall: Still off — LHPC blocks nothing; switching on is not applied yet`
- `Firewall: Verification unavailable — setup required`
- `Firewall: Operation incomplete — check again in a minute`
- `Firewall: Live rules missing or mismatched — LHPC protection unverified · Live ✗`

Its **logs** link (the Firewall row's **Log** panel) shows the firewall helper's log,
`/run/lhpc-firewall/firewall.log`: the last 200 lines, emptied at each boot.

## How it protects your existing configuration

`lhpc` **never edits, overwrites, renames or deletes** `/etc/nftables.conf`, anything under
`/etc/nftables.d/`, foreign tables/chains, or their service enabled-state. It uses only:

- its own `table inet lhpc` (flushing or deleting it cannot touch your tables);
- its request socket `/run/lhpc-firewall/request.sock`, which only root and the user LHPC runs as can use;
- root-owned files under `/etc/lhpc/` with an ownership record: a random installation ID stored
  in metadata **and** as the table's comment. Before replacing, rolling back or deleting the
  live table it reads that comment back; a table it cannot prove is its own is refused
  (`not-owned`) and left alone;
- its own `lhpc-firewall.service` loader, ordered **after** any `nftables.service` (whose
  `flush ruleset` therefore runs first), which it never enables or modifies.

**Through that socket** LHPC, and every program that runs as its user, can change the firewall without sudo. It can open
ports and switch the firewall off. It can also close SSH, end open SSH logins, on port 22 too, and block DHCP replies
(UDP 68 and 546), so that the box can lose its network address. Root does not check the [confirm for SSH](#open-ports):
it protects against a mistake, not against such a program. The sure way back is the box's screen and keyboard.

**Any base chain's `drop` beats another table's `accept`.** In secure-default mode the lhpc input
chain has `policy drop`, so an accept in *your* table cannot open a port lhpc does not allow;
with a custom firewall prefer compatibility mode. The apply records the foreign tables it
detects (`lhpc firewall` and the Home page name them) and changes none of them. A table whose base
chains are all forward chains or postrouting NAT chains (policy accept) that only rewrite addresses (e.g.
NetworkManager's `nm-shared-<iface>` for the Wi-Fi access point) is not counted as foreign. Conversely, an lhpc allow cannot guarantee reachability past a foreign drop.

## Modes

Secure-default is default-deny (it fails closed: a new listener stays dropped); compatibility drops only the
known stack listeners (it fails open: a new listener is exposed).

- **Secure-default** (a dedicated box): `policy drop` input chain. Allows the switched-on
  [open ports](#open-ports) (SSH is one), the console/proxy ingress you exposed, the endpoints you ticked, and the baseline (loopback,
  conntrack, ICMP/ICMPv6, DHCPv4 `67→68` and, with IPv6, DHCPv6 `547→546` client replies on any
  interface, mDNS). Everything else is dropped.
- **Compatibility** (a foreign firewall exists): no default drop; only lhpc-owned non-loopback
  drops for every unselected direct stack listener. Ticking an endpoint suppresses its drop.

**Access-point** server rules (DHCP `68→67` on the AP interface, DNS on UDP+TCP 53) are opt-in and
need an explicit interface and CIDR.

## Open ports

`[firewall] open_ports` in `config/local.toml` is the one list of ports the secure-default firewall
lets in beyond the console, the pages and the ticked endpoints (compatibility mode drops nothing
else, so the rows change nothing there). A row has a name, a port or a range (`8000-8010`), `tcp`
or `udp`, a source and an on/off switch; a switched-off row lets nothing in.

| Source | Lets in |
|---|---|
| `home` | the home network: `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `fc00::/7`, `fe80::/10` |
| `anywhere` | every IPv4 and IPv6 address |
| CIDRs | a comma list, such as `192.168.1.0/24,2001:db8::/32` |

**SSH is a row** like the others: `SSH`, tcp 22 from anywhere, on. To limit who can log in, put `home` or the CIDRs of
your own networks in its `From` (secure-default mode). Once the list is written, the rules follow the row, not sshd:
after you move sshd to another port, change the row.

A change after which the rows let less in over SSH than before is not saved until you confirm it: a row,
switching on, the mode or the recommended settings. Off and compatibility mode count as everyone let in. LHPC looks
at the `Port` lines of `sshd_config` and `sshd_config.d/*.conf` (22 when there is none) and at the ports of the
switched-on rows whose name starts with `SSH`. The warning looks at the rows only: if SSH's port is open only because
LHPC opened it for a web page, closing it there gives no warning.

A stack's port and SSH's must differ: the firewall can block the port of a stack others can reach, for open logins
too, at the latest when the stack leaves it. After you change such a port, restart the stack. LHPC keeps the block
while a program of its own user, or one whose user it cannot read, still listens there for others, and while another
old port of the same change is or may be in use. After that it asks for the removal in a maintenance pass, normally
the next one. If SSH stays blocked, check that the stack has left the port, then run the cleanup command on the
Firewall page.

LHPC warns and asks for a confirm when you save such a port for a stack. It does not when you edit the settings by hand
or reset them, add an SSH row on a stack's port, or move sshd there. Root does not refuse it either.

**Use recommended settings** switches the firewall on, keeps the switched-on SSH rows and removes every other row.
The access point rules are on afterwards if the box's own access point is on or may start by itself (its autoconnect),
and always with `lhpc-ap`, which comes back at the next restart; else off. When NetworkManager does not answer, they
stay as they are. The status line names the switched-on rows
other than SSH (`· open: Waev 8792 (home network)`) and `· SSH off`; a row other than SSH open from
anywhere turns it to a warning.

Web: **Firewall › Policy** and **Configure** list the ports in three groups: **Always** (the console, SSH, your open
ports, the access point), **Running** and **Stopped**, by stack and radio. A stopped stack's rules count all the same.
The headline of Running and Stopped names in red what is open there without a password, also while the group is
closed.

**Firewall › Configure**, the **Open ports** table; its last row adds one, **Remove** drops a
row at **Save firewall settings**, and **Yes, limit or close SSH** is the confirm, also beside **Switch on** and
**Use recommended settings**. A switched-on row other
than SSH that is open from anywhere is marked red (`open to anywhere`) in the table and the Policy
view, and in secure-default mode next to the status. CLI: `lhpc firewall open-port`
([cli](cli.md#firewall)).

## The three status dimensions (and why green is strict)

`lhpc` runs unprivileged and cannot read the live ruleset. A root-owned checker (a 60 s timer,
plus a run after apply and after boot) compares the **live** `table inet lhpc` semantically with
the accepted model and writes a receipt to `/run/lhpc-firewall/check.json`, which the Home page
reads after checking it is root-owned. Three independent dimensions:

- **Config**: your saved firewall intent matches what was applied.
- **Boot**: the loader + check timer are installed and enabled.
- **Live**: the checker verified the kernel table **this boot**, recently.

**Green requires Live**: after a reboot or a config change, state is unverified until the next
check. Freshness uses the boot id plus `CLOCK_BOOTTIME`, so a clock change or suspend cannot fake
it.

**With the managed firewall in use, exposure is gated on a valid current-boot receipt.** A webserver
or proxy Apply that would expose something the firewall has not applied, and LHPC could not apply
itself, is refused with *Firewall changes pending* and the command to run; that refused Apply completes
automatically once Config and Live are verified (a later edit needs its own Apply). At boot, nginx binds
a remote port only once the firewall is verified. Otherwise it starts **loopback-only**, or not at all if
that configuration can't be prepared; a loopback-only one opens again by itself once Config and Live are
verified, when no other webserver settings await an Apply. To verify it, or to press Apply, use an [SSH tunnel](ssh-tunnel.md)
(the SSH open port must be on).

**Port colours.** On the Home page's webserver card, a live port that answers without
authentication reads *local* (loopback only), *LAN* (warn: the firewall limits it to listed
networks), *blocked by firewall* (ok: the firewall drops it) or *public* (red: reachable). While the
firewall is absent, off, not verified or has changes not yet applied, a reachable port reads
*public · firewall not verified*. A port with no listener reads *listener absent*, one whose live
port cannot be read *port unverified*. A port that another program holds reads *held by another
process*: yellow when it can be reached from outside this box or when the stack's own bind is wider than
loopback, else green. That program may keep the stack from starting. While a transition cleanup is
pending, a dropped port that no other program holds still reads *blocked by firewall*; a LAN limit is not
proven until the cleanup ends.

## Scenarios

Each is a choice in the Firewall panel that regenerates the ruleset. Exposing the console itself
is the [remote exposure runbook](webserver.md#remote-exposure-runbook).

**Local only** (default): nothing exposed; use an [SSH tunnel](ssh-tunnel.md) (the SSH open port
must be on).

**Your LAN**: expose the console to a CIDR; the firewall follows. The rule mirrors the CIDR
(`ip saddr 192.168.0.0/24 tcp dport 8443 accept`); with the AP rules enabled the console and stack proxy rules are
unscoped (`meta nfproto ipv4 tcp dport 8443 accept`) and nginx's allow-list keeps the CIDR.

**Public internet**: forward only 8443 at your router (the exposure needs the elevated confirm
phrase). Never forward 4403/9443/8001/5000/7000/8000.

**Pi Wi-Fi AP + phone**: switch on the [AP rules](wifi-access-point.md#creating-lhpc-ap-by-hand) and have them applied
BEFORE the radio becomes an AP, or, while the firewall is on, the phone gets no DHCP lease and cannot reach the console.

## Reset / undo

```bash
sudo bash ~/loraham-pi-control/config/files/firewall/firewall-reset.sh
```

Removes **only** lhpc-owned artifacts (the `table inet lhpc`, the five units, the named files
under `/etc/lhpc/`, then `rmdir /etc/lhpc`, which keeps any unexpected file). The checks run in
the installed root helper: if it is missing, a symlink, not root-owned or not executable, the
reset **refuses** (exit 13) until you run the apply command above again. Controller uninstall refuses
while any firewall residual (helper, candidate, metadata, snapshot, journal, transition record
or unit) remains and points here.

## Doing it entirely by hand

`lhpc firewall --script` prints the apply script (`--reset-script` the undo); lift the `nft` rules
you want. The shape of the lhpc table (secure-default):

```
table inet lhpc {
    chain input {
        type filter hook input priority filter; policy drop;
        iif "lo" accept
        tcp dport 4403 drop                        # meshtasticd — unauthenticated
        tcp dport 9443 drop
        ct state invalid drop
        ip saddr 192.168.178.0/24 tcp dport 8001 accept  # a stack narrowed to one network
        tcp dport 8001 drop
        ct state established,related accept
        meta l4proto ipv6-icmp accept              # NDP — mandatory for IPv6
        ip protocol icmp accept
        meta nfproto ipv4 udp sport 67 udp dport 68 accept   # DHCPv4 client
        meta nfproto ipv6 udp sport 547 udp dport 546 accept # DHCPv6 client
        ip daddr 224.0.0.251 udp dport 5353 accept # mDNS (v4)
        ip6 daddr ff02::fb udp dport 5353 accept   # mDNS (v6)
        # ... your exposed console/proxy/endpoint allows ...
        meta nfproto ipv4 tcp dport 22 accept      # the SSH open port (anywhere)
        meta nfproto ipv6 tcp dport 22 accept
    }
}
```

## Scope and deliberate limitations

The gate covers the console, each stack proxy **and stack starts/restarts**, whatever the install
channel. It decides on the **applied** firewall (the helper's snapshot, vouched for by the live
receipt of this boot). A start passes when its listener has an applied row with the same protocol,
address family, bind address, port and band; a Webserver Apply (and the boot gate) when the console
and every exposed page have one. Source CIDRs and the direct-access tick follow the applied firewall:
a narrowing, widening, tick or untick takes effect once it is applied, normally by LHPC itself, and the
Home page says *Changes pending* until then. Narrowing to other networks also blocks further traffic on
connections already open from the removed networks (unless an open-port row, a proxy page or another row on
the same port allows them); narrowing to the box only takes full effect when the stack restarts.
While the firewall is off and applied, it refuses nothing. Refused when LHPC could not apply the saved settings itself:

- a mode change, an open-ports edit or an invalid saved configuration: *"Firewall changes
  pending — the listener was NOT started. Apply the firewall first, then start '<target>' again."*
- a listener with no applied row (a newly added radio's, a changed bind address, family or port, a
  loopback listener bound to the network): *"The saved listener is not covered by the applied
  firewall — apply the firewall, then start."*

A removed radio keeps its rows until the next apply, normally LHPC's own.

**Pages.** While the console is remote, the firewall pre-opens every page's port (the port its
Settings suggest) to the console's networks, so after a radio's apply, exposing any of its pages
to them is one click. With other networks the Webserver Apply passes and the next firewall apply
sets them. A page saved on a port another page held keeps that page's networks in the firewall
until the next apply; nginx admits only the new page's. A pre-opened port has no listener until
its page is exposed. Without the AP rules no page port is pre-opened unless at least one of the
console's networks is an IPv4 range narrower than `/0`; a page port that is not one page's alone is never pre-opened, and the
Firewall panel names it. While a stack's settings file does not read, no page port is pre-opened and the
Firewall panel names the file. Where the applied firewall holds pre-opened rows that this drops, it
reads changes pending, and an apply in that state closes those ports (an exposed page keeps its row).
If the rules need that file (a port or an address in it), LHPC applies no change until it reads, and the
panel shows neither the policy nor the form.

A restart refused by the gate says *restart was not performed; the running stack was left up* with
the same reason; the dry run (`lhpc stack start <stack>@<rid>` / `lhpc stack restart <stack>@<rid>` without `--yes`)
shows the same refusal.

A non-loopback TCP listener with no firewall metadata is treated as exposed and gated.

**Across updates.** After an update replaces the firewall helper, LHPC applies no changes itself until you run
the command. When the Home page, `lhpc doctor` or `lhpc firewall` says to re-apply the firewall, do it **before you
reboot**, with the commands shown there: until then a reboot starts an exposed console loopback-only,
and it opens again once the firewall is verified, as above.
A self-update that would let remote web come up ungated (a foreign nginx unit while remote access is configured)
stops first and directs you to `lhpc self-update --repair-integration`.

Out of scope:

- **Open ports are not bound to an address**: a row lets its sources in on every address of the
  box, and the SSH rule follows its row, not sshd's `Port` or `ListenAddress`.
- **SSH ports LHPC cannot see**: one given only in a `ListenAddress` line, on sshd's command line or in a systemd
  socket, the port sshd still listens on after its configuration names another, until sshd is restarted, and an SSH
  server other than OpenSSH on another port than 22. A change that limits such a port gives no warning.
- **Hostname binds** are treated as wildcard.
- **DHCP client replies** are accepted on any interface unless an earlier stack rule blocks them.
- **Foreign-firewall detection** comes from the root receipt, so the "Compatibility recommended"
  hint appears only after the first apply.
