# LoRaHAM Pi Control — local web deployment

Running the console persistently and updating it. The console serves a protected Unix socket or
loopback TCP, never a public address; remote access is the opt-in nginx + mTLS front end
([webserver.md](webserver.md)). The console process never runs `systemctl` (its unit blocks the
user bus), and lhpc never runs `sudo`: `install.sh` writes the user units, `bootstrap-deps.sh` the
polkit rules ([operations.md](operations.md#reboot--shut-down),
[wifi-access-point.md](wifi-access-point.md)).

## Contents

- [Serving model](#serving-model)
- [Self-hosted deployment layout](#self-hosted-deployment-layout)
- [Self-update](#self-update)
- [Run it under systemd](#run-it-under-systemd)
- [Controller status & updates on the web console](#controller-status--updates-on-the-web-console)

## Serving model

`lhpc web` serves through **waitress** (a declared dependency): one process, multi-threaded, no
debug, no reloader.

- **Productive** (`lhpc web --socket`, what the managed unit runs): a Unix socket at
  `state/run/lhpc-web.sock`, mode `0600`, no TCP listener. Without waitress the console **fails
  closed**.
- **Interactive** (`lhpc web`): loopback TCP (default `:8770`); without waitress it falls back to
  Flask's development server, with a warning.

The other web-layer guarantees (loopback-only bind, trusted-host check, CSRF, headers):
[safety model](architecture.md#safety-model).

Run **one** process: per-request state and CSRF handling are only safe single-process.

## Self-hosted deployment layout

The layout is [the runtime root](architecture.md#the-runtime-root). The unit sets
`LHPC_RUNTIME_ROOT=~/loraham-pi-control` explicitly, runs `venv/lhpc/bin/lhpc web --socket`, and works from
`src/loraham-pi-control`. The venv sits outside the checkout so self-update's `git clean` cannot
reach it.
The runtime root and the stacks' source roots are on local block storage: FUSE and network filesystems there
are out of scope (the post-start waits read their logs there with no timeout of their own), and so is a log
rewritten in place within one mtime tick, rewritten and grown during or right after a read, or truncated and regrown on every pass.
A post-start `log_wait` reads only a file that resolves, symlinks followed, inside the runtime or a source root (else
it times out), and needs `/proc/self/fd`; a `tcp_wait`/`tcp_send` host is an IP address in canonical form (no names,
no leading zeros); a `tcp_send` with a `schedule` or `interval` starts no new attempt after the schedule's end, its
last slot plus that slot's own interval.

`lhpc status` shows a `[controller]` row with its cached version / update / identity state; the
identity verdicts: [controller identity](architecture.md#controller-identity--self-update).

## Self-update

Back up `config/`, `profiles/` and the app data under `state/` first
([backup & restore](operations.md#backup--restore)).

Self-update follows the checkout's `origin`; status and the console say where updates come from,
naming the official repo when it is another one.

- **One-click (normal path).** "Update & restart now" checks every gate, answers with the
  "Restarting" page, and about 1 s after that response was closed (time for any remaining output to
  flush) writes an exclusively-created request marker (`state/selfupdate.request`, payload
  `normal`|`overwrite`); the `lhpc-selfupdate.path` unit starts the sandboxed
  `lhpc-selfupdate.service`, which claims it (rename to `state/selfupdate.inflight` with process
  identity), applies (exclusive lock, live identity check, dirty refusal), syncs the venv, and
  records the outcome. Console stop/restart is declarative (`Conflicts`/`After` +
  `OnSuccess`/`OnFailure=lhpc-web.service`). The "Restarting" page does not reload itself; its
  button returns to the console.
- **Canonical units are the contract.** One-click is offered only when the console is the managed
  unit (`INVOCATION_ID`) and the units are byte-for-byte canonical; a foreign, drop-in or masked
  unit is left for manual resolution (a drop-in anywhere systemd reads one counts, including
  `systemctl --user set-property` overrides and the `service.d/` / `lhpc-.service.d/` folders). To repair the integration, run
  `lhpc self-update --repair-integration` from a shell — it restores the exact canonical set on an
  existing or `--no-service` deployment (the console's *Repair & update* and the Doctor page's *Repair*, which
  does not restart the console, do the same while the console still has bus access).
  Units of another release read `compatible`: boot restore runs on them
  and `lhpc status` and `lhpc doctor` name them; only the shell repair rewrites them to this
  version's ([maintenance](maintenance.md), *Changing a unit*).
- **Manual path.** `lhpc self-update --apply` from an operator shell (refused inside a managed
  unit): if the console is running it stops `lhpc-web`, applies, syncs the venv, then starts the
  console again.
- **Dirty checkout** blocks apply unless you choose `--overwrite`.
- **Venv sync and unit refresh** run after a real advance on both paths. If one fails, the
  checkout has moved and the update is reported failed in a named state, shown by `lhpc status`
  on the controller row: *venv-unsynced* (resolve with `lhpc self-update --apply`, which then runs
  the sync and the refresh it skipped) or *units-stale* (resolve with `lhpc self-update
  --repair-integration`, which clears only that state) — see [what happens when an update
  fails](operations.md#what-happens-when-an-update-fails). If that record cannot be written, the
  update fails *recovery-required* with the cause and the command to run instead; a record that cannot be read shows as
  *recovery-required*.
- **Stack proxies re-rendered.** Before the checkout moves the update records
  `state/webserver-render.pending`; after the unit refresh the new checkout renders the nginx config
  and compares it with the deployed one. A difference (a stack's deny list, say) is applied as
  *Webserver → Apply* would; the applied listener policy stays. When the saved webserver settings
  are not the applied ones, or that Apply fails, every console page shows *Apply needed:* with the
  reason until a Webserver Apply succeeds.
- **Updating from 0.12.10 or older:** that release runs the update and syncs the venv without
  `requirements.lock`. After `lhpc self-update --repair-integration`, sync it to the lock once,
  from the runtime root (`cd ~/loraham-pi-control`):
  `venv/lhpc/bin/python -m pip install --require-hashes --no-deps --force-reinstall -r src/loraham-pi-control/requirements.lock && venv/lhpc/bin/python -m pip install --no-deps --no-build-isolation -e src/loraham-pi-control`
  A running console keeps the packages it loaded until it restarts: `systemctl --user restart lhpc-web`.

### Recovery

- **Identity mismatch** (`self-update blocked: unsafe controller identity …`): fix what the
  message names — a stray symlink in the chain, wrong ownership/mode (`chmod 700`, `chown` to
  yourself), a detached/renamed branch (`git -C … checkout main`), or a missing `origin` — then
  re-check.
- **Stuck one-click request** (`update recovery required` in the console): run
  `lhpc self-update --recover-request`. It clears a never-claimed request outright, and an
  in-flight record only after proving the helper process has stopped (a missing/unreadable
  identity is never auto-cleared; the command says what to check). One-click is blocked until
  then. After a reboot, boot restore clears a dead helper's in-flight record itself (the same
  proof, the update recorded as interrupted) before it restores; `--recover-request` remains for
  a stuck record without a reboot, a pending request and a malformed record.

## Run it under systemd

`install.sh` writes all **seven canonical user units**, refusing if any of them, or a drop-in folder for one, already
exists:

- `lhpc-web.service` — the console;
- `lhpc-selfupdate.service` / `.path` — the self-update helper and its watcher;
- `lhpc-nginx.service` — the TLS front end, enabled when nginx is installed and started once
  `lhpc webserver start-service` has generated its config;
- `lhpc-nginx-restart.service` / `.path` — its restart helper and watcher;
- `lhpc-boot-restore.service` — a oneshot, enabled but not started at install (it runs at the
  next boot).

It then runs `daemon-reload`, enables the units, and turns on lingering so the console autostarts
at boot. `--no-service` skips all of this. The units match the shipped `deploy/`
templates except for `%h` vs resolved paths; their bytes are frozen
([backlog](backlog.md#two-stage-unit-template-migration)).

The four hidden commands the units run (`self-update --run-service`,
`webserver --run-restart-service`, `webserver --firewall-boot-gate`, `autostart --run-service`)
refuse when the systemd marker `INVOCATION_ID` is absent (e.g. run by hand), naming the command
to use instead.

They are **user** units, no root. To install the console unit by hand:

```bash
mkdir -p ~/.config/systemd/user
cp ~/loraham-pi-control/src/loraham-pi-control/deploy/lhpc-web.service ~/.config/systemd/user/
# adjust the paths in the copy if your layout differs
systemctl --user daemon-reload
systemctl --user enable --now lhpc-web.service
loginctl enable-linger "$USER"     # keep running after logout
```

- **Logs:** `tail -f ~/loraham-pi-control/logs/lhpc-web.log` (`journalctl --user -u lhpc-web` shows only systemd's own messages)
- **Stop:** `systemctl --user stop lhpc-web`
- **Disable:** `systemctl --user disable --now lhpc-web`
- **Recovery** (after the restart limit trips): `systemctl --user reset-failed lhpc-web && systemctl --user restart lhpc-web`

### Why these unit settings

| Directive | Why |
|---|---|
| `Restart=on-failure`, `RestartSec=3`, `StartLimitBurst=5` / `StartLimitIntervalSec=60` | recovers from a crash, stops flapping instead of looping |
| `StandardOutput=append:` / `StandardError=append:` → `logs/lhpc-web.log`, `SyslogIdentifier=lhpc-web` | the file carries the app output; the journal only systemd's unit messages |
| `NoNewPrivileges`, `ProtectSystem=strict`, `ProtectHome=read-only`, `RestrictNamespaces`, `ProtectKernel*`, `ProtectControlGroups`, `RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX AF_NETLINK AF_BLUETOOTH` | least privilege; writable only `ReadWritePaths=%h/loraham-pi-control /tmp` |
| `InaccessiblePaths=%t/bus %t/systemd/private` | the console cannot reach the user bus, so it cannot run `systemctl --user` |
| `KillMode=process` on `lhpc-web.service` and `lhpc-boot-restore.service` | the stacks and detached jobs LHPC starts live in the unit's control group; the default `control-group` would kill them on every web restart, self-update, or (for the oneshot) stop, restart or start timeout. Controller uninstall stops them explicitly |
| `PLATFORMIO_CORE_DIR`, `IDF_TOOLS_PATH`, `XDG_CACHE_HOME`, `PIP_CACHE_DIR` → `build/tool-cache/` | build and QEMU toolchain caches stay under the runtime root, not in `~/.platformio`, `~/.espressif` or `~/.cache`; a `PLATFORMIO_BUILD_CACHE_DIR` set for LHPC reaches every build too (PlatformIO's own build cache; unset: none) (install the ESP QEMU/toolchain into `IDF_TOOLS_PATH`) |
| `MemoryDenyWriteExecute` omitted | QEMU's TCG JIT (the meshcom emulator) needs writable-executable memory |
| `PrivateTmp=false` | the console must see the daemon's shared sockets in `/tmp`, one set per radio (`/tmp/loraconf-<rid>.sock`, `/tmp/lora-<rid>.sock`, `/tmp/loraf-<rid>.sock`) |

## Controller status & updates on the web console

The controller row (first entry on **Apps**/`/stacks`) and the footer version indicator render
only the cache ([controller identity](architecture.md#controller-identity--self-update)); a
missing or stale cache shows "unchecked/unknown". The footer version is a link to the
controller's update section on **Apps**.

- **Background check:** the console refreshes the cache at startup and then every
  `update_check_hours` (`config/local.toml`, `[web]`; default 12, clamped 1–168, `0` disables).
- **"Check for updates"** (controller row) does the same on demand — `git fetch` against upstream
  and a fresh identity check.
- **"Update now"** runs the [one-click path](#self-update).
