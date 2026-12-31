# Logs

Where LHPC's logs are, how they are kept bounded, and the RF log page.

## Contents

- [Job logs](#job-logs)
- [Run-log cap](#run-log-cap)
- [RF logs](#rf-logs)
- [Decrypt](#decrypt)

## Job logs

Build and host-test logs are `logs/build-<comp>.log` (single step) or
`logs/build-<comp>-<N>.log` (multi-step), host tests `test-<comp>…`; run logs are
`start-<comp>[-<band>][-<rid>].log`. `lhpc logs <comp>` resolves to the newest matching file; each job
announces its path at start. A job log is recreated per run; a run log is appended to by every
start. When a build or console job runs, the pruner deletes the oldest counted logs while they
exceed 200 files or 64 MiB. It neither deletes nor counts: the registered RF logs, the controller's
own logs, an active job's log, the log of a failed, unsafe or incomplete job whose result is still
shown, and the logs of a live auto-install run or a live or unsafe HMAC-apply run; `logs/` as a
whole can exceed those figures.

## Run-log cap

A run log is checked when its component starts and at each console maintenance
pass (every 60 s on a box with the access point or while a web-server Apply or PKI normalisation is
pending, else every 300 s). Above 8 MiB its last 1 MiB, from just after the first newline in it, is
written to `start-<comp>[-<band>][-<rid>].prev.log` (replacing the previous one) and the run log is
emptied; the running process keeps writing to it. A window that starts on a line start loses that
line; a last line without a newline is kept; a 1 MiB window without a newline keeps nothing. Lines
written during the cut can be lost. A failed cut (a full disk, say) leaves the run log unchanged,
and at a start LHPC appends one line saying the cut was skipped; a log another cut holds is left
for the next check. The 8 MiB is a trigger, not a maximum: a log grows by what is written between
checks, and without a running console only the cut at start applies. RF logs and job logs are not
cut this way. The cut relies on the process writing through LHPC's append-mode descriptor; a
custom launcher that re-opens its run log without append mode writes at its old offset, so the
file grows holes and is cut again later.

**The controller's own logs** are checked the same way at each console pass (not at a start):
`lhpc-web.log`, `lhpc-selfupdate.log`, `lhpc-boot-restore.log`, `lhpc-nginx-restart.log` (written by
their units) and `nginx-error.log`, `nginx-access.log`. Their older part is `<name>.prev.log`; with
the console stopped nothing cuts them.

## RF logs

The RF logs are per radio: what a stack's radio heard and sent, one line per frame (Meshtastic differs, see below),
written by the stack's own process at its radio boundary, kept across restarts. Meshtastic's node logs what it
receives: a frame it sent shows only when a neighbour repeats it, and a frame it opens gets a second line with
the content. The daemon's file is
`logs/<rid>/rf-daemon.log`, an instance's `logs/<rid>/rf-<stack>.log`. The registry in
`lhpc/core/rflog.py` (six stacks) is the **only** authorization for the log page, its rows,
switches and Clear: a file absent from it is never an RF log, whatever its name. `rf_log` is each
instance's own switch (`config/stacks/<stack>@<rid>.toml`) in the owner's Settings (group *RF-Logs*;
the daemon has no Settings form), read at the writer's next start; the log page and the CLI set it
on every instance of the stack at once. Graywolf uses the kiss TNC's switch.

Retention, per job: the writer copy-truncates at 5 MB into `<job>.1` (the inode never changes, so
Clear — truncate in place, delete `.1` — is safe under a running writer), keeping at most ~10 MB
per file. The viewer reads `.1` + the live file as one. RF logs are outside
the job-log pruning; a roll or Clear holds a per-job lock in `state/locks/`. **Meshtastic** is the
exception: its log is meshtasticd's own `TraceFile` (per-packet JSON; a `develop` build, the pinned one or the dev
lane, also writes the node's other trace lines, [Meshtastic](stacks/meshtastic.md#settings)), which the node only
appends to, so lhpc rolls it when over the cap (keeping the last ~5 MB in `.1`) at stack start,
when a page read finds it over, and at each console pass; a failed roll is retried at the next
check. Between checks it grows by what the node writes.

**The log page** (`/logs/<writer>?job=<file>[&radio=<rid>]`) serves every RF log. Each radio card on Home
links it under the daemon control: the radio's daemon log, then *RF log:* the radio's daemon file and
the file of each registered stack on that radio. Under the header, a radio row lists every enabled
radio (a pill opens that radio's own file); a stack row lists the shown radio's RF logs (its
daemon's file, then every stack whose components declare the radio's band, in registry order). The
shown radio is the `radio` query arg, else the file's own radio, else one the stack runs on. A `band`
query arg is refused by name (400, "use radio=<rid>"); a `radio` that is no radio of the hardware
list is a 404. The table shows one row per frame, oldest first;
a header tap sorts, a second reverses. Columns are per browser (default *dir*, *ascii*,
*decoded*); *Raw* shows the file as the CLI prints it; a row tap expands its payload. Rows come from
`GET /api/rflog/<writer>?job=…` (parsed by `rflog.parse_line`; an unknown line is still a row with
its raw text). Column and sort choices live in the browser's `localStorage`
(`lhpc.rflog2.<file>`); Decrypt is never remembered. At the bottom, in this order: **Stack RF
Logging** (saves the shown stack's switch on its config owner, the key Settings saves; "restart
required" while the writer runs), **Clear stack RF log** (empties the file, removes its `.1`),
**Global RF Logging** (every stack's switch; reads *on*, *off* or *mixed*), **Clear all RF logs**
(every registered file and every radio's own `<rid>/` file, each under its own lock; a radio
directory it cannot read is named as not cleared; run logs untouched). CLI:
[`lhpc rflog`](cli.md#rflog).

## Decrypt

For meshtastic, meshcore and reticulum the log page has a **Decrypt** toggle below the
stack row; the CLI has `lhpc rflog <stack>@<rid> --decrypt [--follow]`. Both run a decoder
(`lhpc/data/rfdecode/`) under the stack's own interpreter, with this box's keys:

- **meshtastic** (the managed CLI venv): channel traffic with the PSKs in
  `state/<rid>/meshtasticd/prefs/channels.proto` (LongFast's is public) and the node's AES-CTR; public-key
  direct messages to and from this node with its key in `prefs/config.proto` and the peer's in
  `prefs/nodes.proto` (X25519 → SHA-256 → AES-256-CCM, the firmware's nonce). meshtasticd saves `nodes.proto` with
  a delay (a key learned within a minute of the last save waits for the next), so a direct message can show `no-key`
  while `lhpc meshtastic --nodes` already lists the key.
- **meshcore** (openHop's venv): the identity seed in `config/secrets/<rid>/`, contacts and channel keys
  in `state/<rid>/meshcore/companion.db` (or the repeater's store in `state/<rid>/openhop/`, by `mode`;
  the Public channel key is built in). Opens adverts, channel text and data, and every pairwise frame this node is one end of
  (direct messages, requests, responses, path returns, anonymous requests to it; a login shows as a
  login, never its password).
- **reticulum** (LXMF's venv, or the RNS venv before `lxmd` is built): the LoRa interface's IFAC in
  `state/reticulum/config` and MeshChat's identity and ratchets in `state/meshchat/`. Opens
  announces, path requests and single packets to this box; link traffic and relayed packets are
  undecryptable and say so.

What this node's own secrets can open is opened; a frame between two other nodes stays closed. A
frame the keys cannot open is `no-key`, one nobody could open `undecryptable`, a non-frame
`malformed`; every row keeps its raw line.

No key is copied or passed on argv or in the environment (the decoder opens the files itself, as
`lhpc`; reading a SQLite store touches its `-wal`/`-shm` files). No decoded text is written
(`logs/`, `state/`; the access log has the path only; `Cache-Control: no-store`). The console keeps
at most 2000 decoded records per job in memory, gone with a restart; a `no-key` frame is retried
after 30 s, so a key that appears later is picked up. The decoder is bounded (10 s wall clock,
1 MB of accepted output, one run at a time per job; concurrent polls share it) and its protocol is
checked line for line (N frames in, N results out, keys matching), so a broken decoder is one typed
error on the page and the terminal; so is an unbuilt stack.
