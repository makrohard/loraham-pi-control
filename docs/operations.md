# Operations & safety

Operational rules for `lhpc`. Internals and the safety model: [architecture.md](architecture.md).

## Contents

- [Not a supervisor](#not-a-supervisor)
- [Install channels](#install-channels)
- [TX safety](#tx-safety)
- [Secrets and passwords](#secrets-and-passwords)
- [Backup & restore](#backup--restore)
- [Operating the console](#operating-the-console)
- [Restart console](#restart-console)
- [Reboot / Shut down](#reboot--shut-down)
- [Network](#network)
- [Clock](#clock)
- [Identity drift on clean or uninstall](#identity-drift-on-clean-or-uninstall)

## Not a supervisor

`lhpc` does not stay running: closing the CLI or web server never stops a stack, and state is
reconstructed on every run, never read from a stale PID file
([probes](architecture.md#probes-and-status)). `lhpc` only stops a process whose full identity
still matches an LHPC ownership record; a manual or foreign process is never signalled — you get
a `kill` hint instead ([safety model](architecture.md#safety-model)).

**Boot restore** (Home → System → Autostart, or `lhpc autostart`; default on):
`lhpc-boot-restore.service` runs the driver once after a reboot and exits
([deployment.md](deployment.md)).

- It restores the stacks that were **LHPC-owned and never verifiably stopped** before the reboot —
  so a stack that crashed shortly before may come back too. Every restored start replays the
  **saved** configuration through the normal gated start path (hardware, band arbitration,
  callsign, firewall exposure, TX mode), as a web or CLI start does.
- It refuses to act unless the web console unit is enabled and byte-exact canonical (this
  version's, or another release's: `compatible`, which it names with the repair), and honours
  `[boot] restore` in `local.toml` (strictly boolean; anything else disables restore).
- A start cut short (a power loss, say) before LHPC recorded the launch is not restored: nothing
  records it as LHPC-owned. Start it again after the reboot.
- An explicit `lhpc stack stop` is the last word: the stack stays down across reboots even when
  the stop could not verify the process gone (except a radio's daemon, `daemon@rN`: it may then be
  started again); the next `stack start` makes it restorable again.
- An optional service that was started on its own (e.g. the MeshCore web UI without its
  "auto-start with the stack" tick) is started again after its stack; one that was stopped stays
  stopped.
- A failed restore is not retried: the banner on Home and `lhpc autostart` give the number of
  failed stacks and the command `lhpc stack start <stack>@<rid>`. Log: `logs/lhpc-boot-restore.log` (web: **Apps → LoRaHAM Pi Control → Logs**, boot-restore).
- Each stack that it skipped is named with the reason, in that log and by `lhpc autostart`.

## Install channels

A stack is installed from **source** (`pinned` / `dev` / `stable`, a git checkout lhpc adopts and
builds) or, for daemon, meshtastic and meshcom, from a **binary** artifact. The channel is a
per-install choice; `lhpc status --versions` shows the current one. Policy:
[provenance.md](provenance.md#the-binary-channel).

On the binary channel:

- **No source tree for what the binary covers**: host tests refuse; `build` refuses too, except for a backend's source
  part the binary does not cover ([Meshtastic's bridge](stacks/meshtastic.md#backends)); the bounded TX test works.
- **meshcom runs open auth** ([stacks/meshcom.md](stacks/meshcom.md)).
- **Every binary mutation needs the stack stopped** — install, update, retire, uninstall and
  clean recheck this under the operation locks.
- **A failed install keeps the previous one** — artifact, receipt and password setting are
  restored. While the install journal is open (mid-run, or after a power cut) the receipt is not
  authoritative: `lhpc doctor` names the stack, and the next binary operation recovers it.
- **Switching to source is transactional** — a dirty, foreign or wrong-remote checkout refuses the
  switch with the artifact untouched.
- **No binary rollback**: going back means installing from source.
- **The newest binary**: which entry lhpc installs, when an update offers it, and the refusal when none
  covers this box: [the binary channel](provenance.md#the-binary-channel).
- **A box without internet or DNS**: the console does not wait for download retries: Update/Install answers after
  one try ('could not read …'); Check for updates and the self-update check share one 45 s network budget per page
  request; the install or update itself, the CLI and the background check keep their retries.
- **meshcom keeps its clone at the binary's commit** (its run scripts live there), and **meshtastic provisions its
  CLI virtualenv locally** after extraction (it embeds absolute paths); lhpc owns that virtualenv
  as a whole directory.
- **A broken binary install is named by `lhpc doctor`**: if the artifact's files disappear,
  ordinary status shows a source state, so `doctor` reports the receipt as unsafe or superseded
  with the repair command. Re-installing is the repair; only an unreadable receipt refuses,
  because then lhpc cannot know what the old install owned.

Files you add to a source checkout survive an update; editing upstream files blocks it
([ownership records](provenance.md#ownership-records)).

### Keeping stacks current

What to run in each situation and what you will see. The channels themselves:
[provenance](provenance.md#selections).

| situation | run | what you see |
|---|---|---|
| first install | `lhpc install <stack> --yes`, then on the source channel `lhpc build <stack> --yes` (on the binary channel the stack's build refuses; a backend's source part the binary does not cover builds: [Meshtastic](stacks/meshtastic.md#backends)); or `lhpc auto-install --yes` for every stack (install and build) | the plan, then the install on the stack's [default channel](provenance.md#selections) |
| keep current on the installed lane | `lhpc self-update --apply`, then `lhpc update <stack> --yes` | each source stays on the lane it was installed from (`dev`, `stable`; on `pinned` the release's manifest pin, on `manual` your pin) — and the stack is built again when the new sources need it (in the console, as a build job with its live log); on `pinned` and `stable` a [Meshtastic from source](stacks/meshtastic.md#native-build) at that version is not fetched again. A binary-installed stack updates to the published binary; one already installed and intact is not downloaded again; a backend's source part it fetched stays on `manual` when it is there; from every other lane it moves to the release pin (a move records its selector as `pinned`; one already at the pin is kept as it is) |
| follow development | `lhpc update <stack> --source dev --yes` | the branch tip; when adopting it fails, the update retries once at the manifest pin and says *FELL BACK* |
| follow stable | `lhpc update <stack> --source stable --yes` | the latest GitHub release, unless a plain version tag on the component's branch comes after it; without releases that branch's newest version tag, else its tip; refused while the releases cannot be checked ([provenance](provenance.md#selections)) |
| binary where published | once: `lhpc install <stack> --source binary --yes`; afterwards `lhpc update <stack> --yes` stays on the binary | the newest published binary, offered only when newer than the installed one; none that covers this lhpc is refused, and `Next:` offers `lhpc self-update --apply` and the source install |
| a fetched release (graywolf) | `lhpc update graywolf --source stable --yes` for the newest release; `lhpc update graywolf --source binary --yes` for Known working, which its build fetches (also a bare update, unless it is on Manual; the newest release needs `--source stable` every time); `lhpc update graywolf --source manual --yes` for the version you pinned ([its lanes](stacks/graywolf.md)); `pinned`/`dev` are refused (no compiled lane) | the release fetched and checked against its checksums, then a restart if the stack was running |
| back to known-working after a failed update | [what happens when an update fails](#what-happens-when-an-update-fails) | *Update INCOMPLETE* with the failed source's line |
| an update was refused | the commands under `Next:`, or, where there is none, a *nothing to run here* line naming what has to be fixed on the box. That holds for every refusal `lhpc update`, `lhpc update graywolf --source stable`, `lhpc build`, `lhpc self-update` and `lhpc install` give straight away, but for one: while a settings file cannot be read, the first line names that file, to be repaired; where the step depends on a cause lhpc cannot tell apart, the line names each cause with its step. The same holds for a task refused because an uninstall, a self-update or a reboot is pending, the update state cannot be read or the disk refuses the task lock (every command), a failed build, a graywolf update whose restart failed, and the MeshCore plugin-manager refusal (`sudo reboot`). An *Update INCOMPLETE* result is not a refusal: its per-source lines say what failed | the cause on the first line. A running stack: `lhpc stack stop <stack>@<rid> --yes`. A left-over `src/.<name>.prev`: move it out of `src/`, then retry. A busy lock: wait for the operation it names, then run the same command again |
| the first start after a source update | nothing: the update built the stack. Only if that build failed or could not start (*needs-rebuild*): `lhpc build <stack> --yes` | while a build is due, `lhpc status --versions` marks the component *needs-rebuild* and `lhpc stack start` refuses it as *not built* or *sources changed since the last build*, naming `lhpc build <stack>`. A change to recorded build inputs alone (a pinned pip version, a packaged asset) also marks it *needs-rebuild*, offers a rebuild and still starts |

### What happens when an update fails

An update — `lhpc update <stack>`, `lhpc self-update --apply`, or the same from the console — ends
in exactly one of three ways, or — only where lhpc cannot prove what it finds is its own, or cannot
record what it did — *recovery-required* (below the table):

1. **Converged.** The stack is at the version its selector names (`pinned` unless you chose `dev`
   or `stable`) and built; lhpc itself is at its upstream with its venv synced and its units
   refreshed. The result says so. A binary update to the artifact already installed and intact
   downloads nothing — said only after an interrupted binary install has been recovered first.
2. **Nothing changed, the remedy named.** The previous version is still the active one: a refusal,
   a failed carry or activation (rolled back), or Ctrl-C, a full disk or an I/O error at any one
   step — and a power loss while a source update stages its copy (once the copy's identity is
   recorded) — rolled back or finished by the next lhpc source command (a binary install: by the
   next binary command, which runs that recovery first under its locks). The result names the
   cause and the command that resolves it or, where no command does, what to wait for or what has
   to be fixed on the box.
3. **A named state** — only where putting the previous version back is not one operation lhpc
   has. Each is recorded on disk, shown by `lhpc status` with its word, and resolved by one
   command:

| state | what happened | recorded in | shown by | resolved by |
|---|---|---|---|---|
| *needs-rebuild* | a build is missing, its sources changed, or its recorded build inputs changed. After `lhpc update` activated new sources, the stack's build failed or could not start (in the console: its build job was refused); the previous build went with the tree the update replaced, so the old version would need a build too. A change to recorded inputs alone offers a rebuild and still permits startup | the build marker in the source tree, which no longer matches its sources, or the recorded inputs beside the built artifact | `lhpc status --versions` | `lhpc build <stack> --yes` |
| *prior-in-use* | the new source is active; its archived prior `src/.<name>.prev` is kept because another process can still write into it ([which processes lhpc finds](provenance.md#ownership-records)) | the transaction journal under `state/source-txn/` | `lhpc status`, while that check still finds the process (once it has ended: *update-interrupted* — the next lhpc source command removes the prior, or keeps it as *prior-dirty* if it holds changes of yours); an `lhpc build`, `update`, `install` or `stack start` it refuses names the process too | `lhpc update <component> --yes` once that process has ended (any lhpc source command removes the prior then). If the line names a file or folder that *could not be checked*, it is not your user's (created with `sudo`, say) or its mode denies reading: give it back to your user (`sudo chown`) or make it readable (`chmod u+rX`), then the same command |
| *prior-dirty* | the new source is active; its archived prior is kept because it holds changes of yours, made while the update ran or while it was kept in use, and lhpc never deletes it | the transaction journal (`prior-dirty-retained`) | `lhpc status` | one command, the `mv` the result and `lhpc status` print, which moves the prior out of `src/` and keeps it: `lhpc status` then shows nothing, and the next lhpc source command clears the journal before anything else |
| *venv-unsynced* | `lhpc self-update` moved the checkout, and the venv sync failed | `state/selfupdate.incomplete` | `lhpc status` (the controller row) | `lhpc self-update --apply` (it finds the checkout current and runs the sync and the unit refresh it skipped) |
| *Apply needed* | `lhpc self-update` recorded a re-render of the stack proxies that has not completed: the update stopped before it, or the new release renders them differently and its Apply did not run (the saved webserver settings are not the applied ones) or failed | `state/webserver-render.pending` | every console page | *Webserver → Apply* (or `lhpc webserver apply`) |
| *units-stale* | `lhpc self-update` moved the checkout, and the refresh of the managed units failed or was cut off; a successful automatic or manual repair clears it. A later failed venv sync can replace it with *venv-unsynced*. Boot restore still runs on them while the web unit is `ok` or `compatible` and its own unit is `ok`, `compatible` or `modified_ours` (`lhpc doctor` names each unit's state); otherwise it is skipped until they are refreshed, and if the units could not be checked it may be skipped. The message says which | `state/selfupdate.incomplete` | `lhpc status` (the controller row) | `lhpc self-update --repair-integration` in a login shell of LHPC's user, not `sudo -iu` (where systemd does not run, it installs the files only) |

Besides these, lhpc keeps — never deletes — what it cannot prove is its own, and names it:
something outside lhpc changed a tree or a journal while an update ran, or a disk refused the
undo itself. The result, and every later operation of that kind, says *recovery-required* and
what to inspect; `lhpc status` shows an unfinished source transaction as *update-interrupted*. So
are: a staged copy whose identity was never recorded (a power loss between its creation and its
record) or that is not the one its record names — kept, the line saying *a staging directory this
run cannot prove as its own* with its path; a staged copy a power loss caught while your files
were being copied into it — kept with the old tree and the journal, its path named, and once you
have removed it the next lhpc source command puts the old tree back; a transaction journal that
could not record why an archived prior is kept; a self-update state record that cannot be read
(`lhpc status` shows *recovery-required* on the controller row with the steps by hand; no
self-update command clears or replaces it); a self-update whose state record cannot be written at all — it
may leave an earlier state or no state, so it fails *recovery-required* with the cause, where the checkout is, and what
to run: for a failed venv sync the sync and then `lhpc self-update --repair-integration` (the unit
refresh it skipped; `--apply` cannot resume it without the record), for stale units
`lhpc self-update --repair-integration`. These are resolved by hand.

The integration repair (after the venv sync, or for stale units):

```bash
lhpc self-update --repair-integration
```

Back to known-working from a broken `dev` or `stable` follow: `lhpc update <stack> --source pinned
--yes` for a source install — the manifest pin (`lhpc
install` keeps an installed source as it is and points there); a binary install goes back by
`lhpc install <stack> --source pinned --yes`.

## TX safety

- TX is never auto-enabled; a freshly installed/configured stack is RX-only.
- TX happens only through an explicit `test --tx` or a stack you start that transmits (e.g.
  Graywolf's beacons).
- `test --tx` shows band, parameters and expected RF effect, warns to use a **dummy load**, and
  confirms unless `--yes`. It sends one frame per band and verifies `TXOK` incremented. An app
  stack's TX test is refused, naming the stack, while another running stack uses one of its bands;
  it holds each band's radio claim from that check to the last frame, so a start cannot take the band
  in between.
- Read-only status/doctor/page loads never transmit and never initialise a radio.
- +20 dBm on an SX127x board is off by default and needs the radio's own switch and a restart of its daemon;
  its limits, and the LoRaHAM 433 caveat, are in [daemon](stacks/daemon.md#settings).

## Secrets and passwords

Callsign, passwords, HMAC keys and private keys live in git-ignored local config:
`config/local.toml`, `config/secrets.toml` (`0600`) and file secrets in `config/secrets/`
(`0600`, e.g. MeshCom's `xr_pw` and the web session key). None of it reaches tracked files;
a [backup](#backup--restore) holds all of it.

- No command prints a stored password, and none reaches a log, flash message or the JSON API (`/api/…`);
  from a shell on the Pi, read the file itself.
- The console shows a stored password only in the stack page's Password section, masked, with an
  eye to show it and a copy button (a file that is not `0600` shows a reason instead).
- A password you type (a backup's, a Wi-Fi's) is hidden; the eye in its field shows it, and sending the form hides it.
- A generic Settings save never changes a stack password: MeshCom's is renewed through the HMAC
  actions ([stacks/meshcom.md](stacks/meshcom.md)); an app's own password is edited in its file,
  with the command that section prints. Which file each stack uses is in its stack page.
- Uninstall keeps local config by default.

## Backup & restore

Your data lives under the runtime root (`$LHPC_RUNTIME_ROOT`, default `~/loraham-pi-control`).
Three things are not regenerable; a default `uninstall.sh` keeps them (plus `backups/` and the
`.lhpc-root` marker) and a reinstall reuses them. Everything else (`src/`, `build/`, `logs/`,
`systemd/`, the controller's own entries under `state/`) is regenerated by install/apply.

- **`config/`** — every setting: `local.toml`, `stacks/*.toml`, `secrets.toml` (`0600`),
  `secrets/`, and the webserver PKI (`tls/` — CAs, certificates, private keys, CRL).
  `local.toml.default` beside it is no setting: it shows what a valid `local.toml` looks like, for a
  repair by hand. LHPC refreshes it from its own `lhpc/data/defaults.toml` when it can and knows its copy by the
  first line; a file of your own with that name stays.
- **`profiles/`** — unused; safe to remove.
- **App data under `state/`** — the stacks' databases, identities and message stores:
  `state/graywolf state/meshcom state/meshcore state/meshcore-webui state/openhop state/meshtasticd
  state/reticulum state/nomadnet state/lxmd state/sideband state/meshchat` (the `APP_DATA` list in
  `install.sh`/`uninstall.sh`),
  and each instance's own under `state/<rid>/`: `graywolf`, `meshcom`, `meshcore`, `meshcore-webui`,
  `meshtasticd`, `openhop`.
  Never back up `state/` or a `state/<rid>/` wholesale — the other entries of `state/` are
  process ownership, jobs, locks and registries, those of `state/<rid>/` (`gps/`,
  `loraham_kiss`, `meshcore-cli.lock`) an instance's GPS feed state, KISS link and lock; none
  may be restored onto a different run.

`uninstall.sh` writes the `.lhpc-uninstalling` guard (no new tasks), refuses on active or
unprovable jobs or any UNKNOWN component, stops clients before the shared daemon and verifies
they stopped; if it cannot prove that, it removes the guard and deletes nothing. It stops and
removes only canonical units of the same root (this version's or another release's). What
`bootstrap-deps.sh` changed in the system stays: [undo it](install-pi.md#undo-the-system-changes).

**Whole box** (`lhpc backup` / `lhpc restore`, [synopsis](cli.md#backup)): one plain tar of the webserver PKI
(`config/tls/`), the secrets (`config/secrets/`, `config/secrets.toml`), the settings
(`config/local.toml`, `config/stacks/`, `config/radios.toml`), the radio logs (each RF log and its
previous segment under `logs/`) and each stack's declared state folder, a radio's own
(`state/<rid>/<name>`) included; a restore onto a box without that radio makes its `state/<rid>/` and
`logs/<rid>/`, and leaves an RF log that is not in the file as it is. Of an openHop plugin it holds
the settings, not the program ([reinstall after a restore](openhop-on-lhpc.md#backup-restore-purge)).
A socket file in a state folder is left out.
A setting you never changed is not stored, so after a restore on a newer LHPC it follows that LHPC's
default.

- `backup` writes it mode `0600`, in clear unless a password is given (it holds the PKI's private keys
  and the secrets: keep it `0600` and store it off the box only encrypted), to
  `~/lhpc-backup-<host>-<UTC time>.tar` or `<file>` — never over an existing file, never inside the
  runtime root — and refuses while any stack runs, the daemon too (its radio logs grow).
- With a password (`--password`, asked twice, or `--password-file F`, its first line; at most 1024
  bytes) the file is encrypted by `gpg` (AES256) and the default name ends in `.tar.gpg`; it needs
  twice the free space while it is written. `restore` asks for the password, or takes
  `--password-file`. A lost password cannot be recovered. The install brings `gpg` and `gpg-agent`
  (gpg refuses a password without its agent); an older install adds them with:

  ```bash
  sudo apt install gpg gpg-agent
  ```

  Any computer opens the file with:

  ```bash
  gpg -d <file> > backup.tar
  ```
- On the **Apps** page, the controller row's **Backup** panel sends the same file to the browser
  (**Create Backup**; a password is typed twice), refused like `backup`; below the panel a banner says
  "Creating backup..." and then "Backup successful" when the file is written. It is written first into
  the runtime root's `state/` as a file without a name, so no copy stays on the box. The download holds
  every key and secret of this box and is open to whoever can open the console in its access mode (see
  [webserver](webserver.md)).
- The same panel restores such a file (**Show restore plan**: the file, and its password if it has
  one; up to 1 GB, bigger files: `lhpc restore` on the box). The page shows the plan of `restore`;
  **Restore** with the word `overwrite` applies it, refused like `restore --overwrite`, while the
  console keeps running; restart it afterwards, and the browser then needs a client certificate of
  the restored box (your old one) where the console's access mode asks for one. The upload waits in
  `state/backup-upload` (mode `0600`) until Restore, Cancel, a new upload or a console restart; while
  it arrives, the managed console (`lhpc web --socket`) buffers it in unnamed files in `state/` as
  well, not in `/tmp`, so it needs free space on the runtime disk, not in memory.
- The `.p12` bundles' one-time passphrases are not in it; a device whose passphrase is lost gets
  a new certificate with `lhpc webserver cert reissue <label>`.
- `restore` on the command line needs the console stopped (`systemctl --user stop lhpc-web`, start it
  afterwards) and, for a full restore, every stack stopped, the daemon too. It checks the whole file,
  names the LHPC that made it and prints what it would overwrite, create and leave ([flags](cli.md#restore)).
  A file from LHPC 0.15.x or older is refused; one from an older
  LHPC than this one needs the CHANGELOG's "Upgrading from" steps since its version.
- A restore that fails part-way leaves a mixed state with no undo: back up this box first. After Ctrl-C or a lost SSH
  session in the middle of it, run the same restore again with `--overwrite` before you start anything.
- `--only pki` restores just the two CAs (`config/tls/server-ca`, `config/tls/client-ca`), to
  share them with another box (then `lhpc webserver tls-renew` and `lhpc webserver apply`); a full
  restore on another box would give two boxes the same node identities.

A new or reflashed box from the file: install LHPC (the same or a newer version), then, as the LHPC
user:

```bash
systemctl --user stop lhpc-web
lhpc restore <file>               # the plan; another hostname brings its other-box warning, expected here
lhpc restore <file> --overwrite   # bootstrap already wrote local.toml and secrets.toml
lhpc webserver apply
systemctl --user start lhpc-web
lhpc install <stack>              # for each stack whose source is missing
lhpc stack start <stack>@<rid>    # for each stack to run
```

A `.tgz` made with the manual `tar` recipe of earlier releases: restore it onto a bootstrapped
runtime root, stacks stopped, then re-adopt the sources with `lhpc install`:

```bash
systemctl --user stop lhpc-nginx.service lhpc-web.service   # if the managed console is running
cd ~/loraham-pi-control
tar -xzpf ~/lhpc-backup-YYYY-MM-DD.tgz
lhpc webserver apply                                        # regenerate nginx from the restored config
systemctl --user start lhpc-web.service lhpc-nginx.service
```

## Operating the console

The console runs every action through the same service layer as the `lhpc` verbs; serving and
exposure: [webserver.md](webserver.md).

- **Home** — one card per enabled radio (`<name> (<rid>, <band> MHz)`). Newly added radios appear first; existing
  radios retain their order. A card has a USB radio's stick (green when its stick is plugged in, its port on hover;
  red when a start would be refused for its stick, the reason on hover), the
  daemon monitor (RSSI/stats/CAD) with a *Radio settings* link, the daemon's state, Stop, config,
  logs and RF logs, each
  running stack's heading linking its RF log and each component with a working web UI linking to it, a start
  control for the installed stacks ("No stacks installed" when there is none); a daemon running without a listed
  radio gets its own card with Stop. In the monitor, **Last RX** is the RSSI and SNR of the last packet the radio
  received since its daemon started, read from the radio's RF log; a dash means none yet, that the daemon does not
  answer, that the RF log is off, was or may have been switched since the daemon's start or was just cleared or rolled
  over, or that the packet is far back behind sent ones. **RX ok / err** counts received packets and receive errors.
  Also on Home: the banners (*Needs attention* among them; a stack's opened row under *Apps* repeats the line on
  the offline daemon it needs), the Webserver box (what is not green and
  [why](webserver.md#verifying-effective-state)) and the System box; the radios' list is under *Apps › Daemon › Hardware*. Drag a card by its header into any order and rows (on a phone: press and hold the header; by
  keyboard: the card's **Move** button, then the arrow keys); this browser keeps the layout (a new radio's card then
  comes first in the first row), and **Reset layout** below the cards restores the default.
  The System box has four sections that fold, and the browser remembers each: **Health** (processor, memory, network
  traffic, disks, temperature, power supply), **Managed** (time, network, GNSS), **Autostart** and **Restart & shut
  down**. An open Health or Managed keeps its values up to date. On its folded line Health shows a yellow or red
  value, and Managed the pills of its rows; a folded System box shows the health value only, from a check that reads
  files. With everything folded the page asks less often. For the pills the console also asks chrony for
  its source and reads gpsd for up to 2.5 s; it never opens a GPS receiver for them, so the GNSS pill can stay plain
  until Managed is opened. A page in a background tab asks nothing.
- **Apps** (`/stacks`) — the controller row, then every installed stack (its source or binary is on the box, or it
  runs; **Auto-install** in the controller row installs the others) with Install / Build / Start / Stop /
  Test / Update / Uninstall / Clean. Interactive (TUI) apps show the command to run yourself
  ([adding-a-stack](adding-a-stack.md#run--readiness)). **Auto-install** installs (or updates),
  builds and optionally tests the ticked stacks in one run. While it runs, settings and hardware changes are refused
  until it ends; the console says why.
  Every row and every submenu in it, at any depth, also opens on its own page: **page ›** at the
  right of its header, same browser tab, with the breadcrumb on top
  (`/stacks/<stack or controller>/menu/<id>`). A form sent there comes back to that page.
  **All menus** at the start of the breadcrumb (`/stacks/menus`) lists every level.
  Each row ends with **Logs**: one entry per program that writes a log, then the stack's **RF log**
  (the Webserver and the Firewall end with theirs). A stack with a per-radio log groups them:
  **Per radio** (the radio switch, then the selected radio's program logs and RF log) and **Single**
  (logs without a radio). Opened, an entry shows the last 30 lines
  (**Reload** reads again); its **page ›** is the full, live log page.
- **Settings** (per stack, on the Apps page) — where a stack's own configuration changes: run
  params, config-file params and, for daemon clients, the daemon radio parameters. The console also
  changes it on the operator call sign, Hardware (incl. high power) and GPS pages and a stack's mode
  switch (`/operator/callsign`, `/hardware`, `/gps`, `/stacks/<id>/mode`)
  ([stacks/daemon.md](stacks/daemon.md)). A save is validated as a whole and patches only its own
  keys; an unsupported file structure refuses the save and leaves the file byte-for-byte.
  The console's settings forms keep what you typed until it is saved or you press **Discard changes**: after a save
  or an apply that failed, after a reload, and when the row is closed and opened again. The changed fields are marked
  and a line under the form says *Not saved*. The typed values live in that browser tab only; another tab shows the
  stored ones. A browser whose storage is blocked or full cannot keep them, and the line says so. A password, a key,
  the fixed position, a confirmation, a firewall rule's *Remove* tick and an *Allow direct access* tick are never
  kept, and the Reset buttons drop what was typed.
  The Apps page without a radio it can use (no `?radio=`, or one the stack cannot run on) shows each
  stack's Settings for one instance (the daemon's are global, no instance): the radio it runs on, else
  the first radio able to run it; its Save names that radio. Pick another with the page's radio selector
  (`?radio=rN`).
- **Controller row** (*Apps › LoRaHAM Pi Control*) — **Install** (**LHPC-Update**, **Install Stacks**,
  **Dependencies**), **Doctor** (the checks of [`lhpc doctor`](cli.md#doctor)), **Global operator callsign**,
  [**Network**](#network), **Webserver and mTLS proxy**, **Firewall**, **Position (GPS)**, [**Time**](#clock),
  **Backup**, **Logs**.
  **Doctor** (`/stacks/controller/menu/controller-doctor`) runs the checks when you open it, visit its page or press
  *Run again*; never when the Apps page loads. There a build, install or update fix is a button that starts that task
  (press *Run again* when it has finished), every other command is a copy box, and a fix that needs a settings page
  links to it. A client certificate marked for expiry gets a *Reissue* button; it opens the page that asks for
  the revocation and then shows the new certificate's passphrase and, where this browser may have it, its file
  ([certificates](webserver.md#certificates-and-the-two-ca-pki)). When boot restore would be skipped, *Repair* (after
  you confirm the unit rewrite) runs the integration repair there without restarting the console while the console can
  reach systemd; otherwise it names the shell command ([repair](deployment.md#self-update)).
- **Hardware** (`/hardware`, one radio: `/hardware/radio/<id>`) — the **Hardware** link at the bottom of a
  radio card on Home and the daemon row's **Hardware** level.

Lifecycle actions, power, Wi-Fi changes and self-update show their plan and need an **explicit confirm**; a routine Start
or Restart (below), a settings save and the *Apply* buttons of a running daemon's radio parameters (only `MODE=FSK`
asks) act at once. The confirm page of a TX test warns of real RF and names the dummy loads; Clean requires typing the
stack id. The daemon's live settings: [daemon control](architecture.md#daemon-control).

**Start means start.** Start or Restart runs the **saved** configuration
([config layers](architecture.md#manifest-and-config-layers)). The click names the instance,
`<stack>@<rid>` (its radio's band; a bare stack is refused as in the CLI), plans the run (hardware, band arbitration,
GPS, radio mode, firewall exposure, resource conflicts, identity), and then:

- **nothing consequential** → the start runs; you return with the result flashed;
- **a consequential choice** — another running stack owns the radio (*Stop owner(s) & start*) or
  a restart would take running dependents down (*Stop dependents & restart*) → a confirmation
  page with the plan and the consequence;
- **a missing or unusable identity** → nothing runs; the stack's Settings open with the offending
  row highlighted.

`lhpc stack start <stack>@<rid>` refuses exactly what the web refuses, printing the `lhpc config`
remedy, and asks where the console shows a confirmation page ([stack](cli.md#stack)).

**A web Start/Restart is detached**: the page returns at once and the start runs as a tracked job,
log `logs/web-start-<stack>[-<rid>].log` (`web-restart-…`), reachable from the *view →* of the task banner on Home,
Apps and an app's own pages. While it runs, the stack's row and card show *starting…*; when it ends and may have
changed something, the page reloads once (not while a field has the focus). The banner turns green (gone after a
minute, or with its ✕) or red (failed: stays until its ✕). An *unsafe* banner (the job could not be tracked) needs
*Recover*. A second Start while one runs is refused; a pending self-update, or another task starting at that moment,
refuses it before anything is spawned. The CLI and boot restore
start synchronously.

**A web Build on a small box builds one job at a time.** A stack's Build starts one detached job per
component. On a box with less than 1 GiB of RAM (`MemTotal`; a Pi Zero 2 W has 415 MiB) every
Build or Test job of the console's job runner (a stack's Build or Test, and the build an Update
starts) waits until no other one runs, across Builds too (its log says
`waiting: this box runs one build job at a time`); a box with more (a Pi 5) runs them side by side.
Work outside those jobs does not wait: auto-install
("Install and Build Stacks") and HMAC apply build in their own process, and the Meshtastic web
client's release fetch (its Update, and a binary Install of Meshtastic) runs inside that request or
install. Swap is not counted. The page still returns at once.

**Maintenance pass.** While the console runs, it does the box's housekeeping every 60 s (300 s on
a box without the access point and with no web-server Apply or PKI normalisation pending): it
asks for saved firewall changes that are not applied yet, finishes an Apply the firewall gate deferred, rebuilds the
client-CA CRL when [it is due](webserver.md#revocation), normalises certificates minted under an unverified clock, cuts the run
logs and the controller's own logs over their trigger and rolls the Meshtastic trace. Each task's last success and last failure (UTC
time and message) are kept in `state/maintenance.json`; `lhpc doctor` lists every task, and a task
whose last run failed is shown on Home until a later run succeeds. A record that cannot be
written is logged by the console at once and shown by `lhpc doctor` and Home as *stale*
once its newest pass is older than 900 s (three of the 300 s cadence); a change of the clock does not
count, and in the first 900 s after a boot it is not shown. No file yet reads
*never run*. **Log retention while the
console is stopped:** no log is cut on a schedule — a run log is cut only when its component
starts, the Meshtastic trace when it starts or its log page is read, and the controller's own logs
not at all, until the console's next pass. The trigger sizes: [logs](logs.md).

**RF logs** — one page for every stack's RF log: [logs → RF logs](logs.md#rf-logs).

## Restart console

**Restart console** in the System box's section *Restart & shut down*, before Reboot… / Shut down…, restarts only the
web console (`lhpc-web.service`); the box, the running stacks and their build and test jobs keep running. It runs at
once, with no confirm page, and shows the "Restarting" page; return to the console with its button. The self-update helper
unit stops and starts the console ([deployment.md](deployment.md#self-update)). The button shows only on the
managed web service; a click is refused while an update or restart request, a reboot or a shutdown is pending.
Each restart is one start of the web service, and systemd allows five starts in 60 seconds; past that it refuses the
start: start the console again with the [restart-limit recovery](deployment.md#run-it-under-systemd).

## Reboot / Shut down

The same section has **Reboot…** and **Shut down…** (each behind a confirm page).
They act through logind (`systemctl reboot|poweroff`), a graceful teardown; running stacks come
back via boot restore. While the box runs its access point, the Reboot page warns in red when a network with
**Auto-join** can come before it after the restart, and when it does not start then because its switch is off. A button
renders only when logind authorizes that action for the operator
(`CanReboot` / `CanPowerOff`, probed per button), because the rule file
`/etc/polkit-1/rules.d/49-lhpc-power.rules` is not readable by the operator on stock Debian.
Install it: [Pi install step 4](install-pi.md#4-install-dependencies); on an existing box the
System-dependencies panel and `lhpc doctor` show the command, as does a refusal at apply time.
Apply records a short-lived pending marker that refuses every new task until the trigger
fires (an unreadable marker is named in the refusal; delete it yourself — a stale one is removed
automatically); failures after
authorization land only in `logs/power-<kind>.log`. Before the trigger is spawned, LHPC tries to append
one line to `logs/power-actions.log` (time, action, the client certificate's name, `-` without one); a
failed write never blocks the action.

## Network

The **Network** panel: [wifi-access-point.md](wifi-access-point.md#the-network-panel). The stored networks and their
**Auto-join** are NetworkManager's: an uninstall leaves them as they are. An access point that the panel made
(`lhpc-hotspot`) stays stored too, but no longer starts by itself. If it is the only way to the box, switch that on
again before the next restart, with the command that the uninstall shows.

## Clock

A Pi has no battery-backed clock (only the Pi 5 has an RTC), so an offline box boots with the last
time it wrote, and every log line, certificate and receipt is wrong until something corrects it.
What the PKI does with an unverified clock: [the clock gate](webserver.md#the-clock-gate).

`bootstrap-deps.sh` installs, by default on a Pi and on a PC without a hardware clock (`/dev/rtc0`;
`--no-time-source` skips it). Install › Dependencies and `lhpc doctor` list it on the same machines, and on a PC
that already has LHPC's chrony file:

- **chrony** to discipline the clock. It **replaces systemd-timesyncd** (on Trixie both are
  `time-daemon` packages), which is why the opt-out exists.
- **gpsd** to feed it the receiver's time.
- **fake-hwclock**: saves the time hourly and at shutdown and restores it at boot, before chrony,
  so a box without NTP or GPS starts at most about an hour behind (plus the time it was off)
  instead of at the boot floor, where certificates and the CRL issued later read "not yet valid".
  `/etc/default/fake-hwclock` gets `FORCE=true`: the restore is **forward-only** and never steps a
  Pi 5's RTC time back.

**NTP wins when it is reachable.** Setup adds `prefer` to the NTP declarations in
`/etc/chrony/chrony.conf` and `/etc/chrony/sources.d/`, so any of them outranks GPS. GPS carries
the clock only when none is selectable — on an offline box it is then the only source, so its time
is accepted, not corroborated. This covers the declarations present when bootstrap ran; NTP servers
from DHCP (`/run/chrony-dhcp/`) and later additions take part in normal selection without that
guarantee. To make one authoritative, add `prefer` to it or re-run `bootstrap-deps.sh`.

**Apps › LoRaHAM Pi Control › Time** shows what holds the clock and the time each source has: NTP,
GNSS, the hardware clock, the saved time (fake-hwclock) and the phone or computer you look with. A
source without a usable time says why; all times are in the box's zone. *Time* in Home's System
panel links there and has the same pill. Yellow **manual**: the sync services are switched off and
the clock runs on by itself. For up to a minute after chrony starts, until a source has the clock,
the Internet row says *synchronising…*; while the switch is on, the open page updates itself when a
source has the clock.

- **Use NTP/GPS if available** switches the sync services on or off; off stays off over a reboot.
- **Use this** sets the clock once from that row, after a question, and switches NTP/GPS off so the
  time stays. On the Internet row it switches them on. A time set this way counts as unverified for
  the [clock gate](webserver.md#the-clock-gate).
- LHPC refuses a time at which its server certificate, a CA or a client certificate in use is not
  valid: a browser could not log in any more. The refusal names the certificate and the shell command.

After a far jump a login can be refused until LHPC has renewed its revocation list by itself, usually
within 5 minutes; reload other open pages. While the clock is set back, an expired client certificate
can work again: revoke what must end for good. Where fake-hwclock is installed, a set on the page saves
the time at once; if that save fails, the answer says so with `sudo fake-hwclock save force`. After any
other step back (a shell, NTP) that command saves it before fake-hwclock's hourly save; a power cut
before a save can bring back the previously saved time.

The buttons need `polkitd`, the rule `/etc/polkit-1/rules.d/49-lhpc-clock.rules` and the unit
`/etc/systemd/system/lhpc-clock-save.service`: the page, Dependencies and `lhpc doctor` show the
command while they are missing, and the page keeps it under Install or repair. With them, every
program that runs as LHPC's user can switch the sync, set the clock, save the current time for
fake-hwclock and, on Debian 13, change the time zone.

More detail in a shell:

```
chronyc sources        # every source, and which one is selected (^*)
chronyc tracking       # the selected source and the current error estimate
```

**GPS for position too:** the time source needs `[gps] source = gpsd`. With `source = nmea`, LHPC
reads the receiver directly, so bootstrap skips the time source rather than give gpsd the device
([gps](gps.md)), and Dependencies shows the reason in place of the command that installs gpsd. It does the same while
`[gps]` cannot be read or holds a wrong value.

**Boot floor.** `/usr/lib/clock-epoch` makes systemd advance a clock below that date at startup, so
a box that comes up in 1970 is plausible before the first certificate is written. systemd takes the
highest of its build time, this file and `/var/lib/systemd/timesync/clock` (written by timesyncd, so
stale under chrony). `/usr/lib/clock-epoch.ok` records that the **most recent** setup run
completed: removed before setup changes anything, written only if everything succeeded. The
Dependencies panel reads it, so after a failed run it keeps offering the repair command
(paste-lines there, or re-run `bootstrap-deps.sh`).

**Turning it off.** The Time page's switch stops chrony and leaves the setup in place (a later
`bootstrap-deps.sh` run starts it again until the next reboot). `--no-time-source` only skips future
setup. To take the GPS part out on a box that has it:

```
sudo rm -f /etc/chrony/conf.d/10-lhpc-gps.conf   # the refclock
sudo systemctl disable --now gpsd                # stop gpsd owning the receiver
```

and remove `prefer` from the lines bootstrap added it to. A full rollback also removes the
packages and restores timesyncd:

```
sudo apt purge gpsd chrony fake-hwclock && sudo apt install systemd-timesyncd
sudo rm -f /usr/lib/clock-epoch /usr/lib/clock-epoch.ok /etc/default/fake-hwclock
```

## Identity drift on clean or uninstall

A destructive command re-proves the source's ownership record first and refuses on drift
([ownership records](provenance.md#ownership-records)). Inspect the checkout
(`git -C src/<name> log -1`, `git remote -v`); if it is yours to drop, remove it and its record by
hand (`rm -rf src/<name> state/source-registry/<name>-*.json`) and reinstall.
