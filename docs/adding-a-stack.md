# Adding & maintaining a stack

Every stack is declared in **one manifest** (`lhpc/data/manifest.example.toml`, shipped as
package data); the CLI and web derive install / build / test / start / stop / update from it.
Worked example: the **MeshCom (QEMU)** stack.

## Contents

- [Mental model](#mental-model)
- [Anatomy of a stack (MeshCom)](#anatomy-of-a-stack-meshcom)
- [The lifecycle](#the-lifecycle)
- [Add a new stack](#add-a-new-stack)
- [Maintain an existing stack](#maintain-an-existing-stack)
- [Validate your change](#validate-your-change)

## Mental model

- A **stack** is one app plus its dependency **components**, in a start order; its **`main`**
  component is the app itself.
- A component with a `source` is adopted into the runtime root at its **pinned commit**, built
  there, run by LHPC and verified by **readiness** ([architecture.md](architecture.md)).

The MeshCom components, start order and sources: [stacks/meshcom.md](stacks/meshcom.md).

## Anatomy of a stack (MeshCom)

### Stack header

```toml
[[stack]]
id = "meshcom"
name = "MeshCom (QEMU)"
summary = "MeshCom firmware under QEMU, bridged to the daemon. 433 MHz, daemon MANAGED. Order: daemon -> bridge -> GPS -> QEMU."
main = "meshcom-qemu"          # the app; the others are its dependencies
# radio_access = "spi"         # drives the radio itself over SPI: offered and started on SPI radios only (default "daemon")
lane_note = "Development and Latest stable move …"   # optional: a sentence that ends the legend under the app's lane lists
```

### A component

```toml
  [[stack.component]]
  id = "meshcom-bridge"
  name = "MeshCom <-> LoRaHAM bridge"
  kind = "service"
  band = "433"
  depends_on = ["loraham-daemon"]   # runtime dependency (resolved across stacks)
  requires_daemon_tx = "MANAGED"    # the daemon TX mode this component needs
  start_order = 1                   # lower starts first within the stack
```

### Source (what gets cloned)

`lhpc install` adopts this into `src/meshcom-loraham-bridge` at the pinned commit. One source path
is **one checkout with one remote**: every component declaring the same `path` must declare the
identical source spec (checked at load), and a remote override
([provenance.md](provenance.md#remote-overrides)) applies to all of them, and diverging effective
remotes fail destructive operations closed.

```toml
    [stack.component.source]
    path = "src/meshcom-loraham-bridge"   # runtime-root-relative
    pin_commit = "<40-char commit>"   # the manifest carries the real pin
    remote = "https://github.com/makrohard/meshcom-loraham-bridge.git"
    branch = "main"
```

`branch` is the release line: the pin must be on it, and the stable lane follows its releases and tags. An optional
`dev_branch` names the branch the `dev` selector clones and follows instead (default: `branch`).

### Commands: two forms

Every component executes [**shell-free**](architecture.md#safety-model):

- **Shorthand** `run` / `build` / `test`: a plain `prog arg arg` line, split on whitespace at
  load into `run_argv` (with `run_cwd = "{source}"`), a one-step `build_steps`, or `test_argv`.
  In `run`, `{name}` becomes `{param:name}`, `{callsign}` becomes `{operator:callsign}`, and
  `{runtime}`, `{source}`, `{band}` and `{daemon:…}` stay; `build`/`test` are split verbatim.
- **Structured** `run_argv` / `build_steps` / `test_argv`: required when the command contains
  any of `&& || | ; $( \` > < ${ &` or a shell word token (`cd`, `env`, `export`, `exec`,
  `sleep`, `mkdir`, `chmod`, `ln`, `rm`, `set`). A shell-syntax shorthand without its structured field fails the
  manifest load; there is no shell fallback.
- **Instance tokens**, anywhere in an argv token, env value, pre/post step or param default:
  `{port:BASE}` is the instance's port (BASE + 133 × (n − 1) on rN, BASE on r1), `{port_of:STACK:BASE}`
  the port of STACK's instance on the same radio, `{instance_dir}` a per-radio path level (`<rid>/`;
  empty only in the manifest's template values), `{instance_suffix}` a per-radio file name in a shared
  directory (`-<rid>`), `{instance_index}` / `{instance_index_dir}` a helper's own instance number and run
  directory (`N − 1` / `<N − 1>/` on rN; `0` / empty on r1) and `{rid}` the radio id.
- `{daemon:power}`, a whole argv token, is the `POWER` the instance applies to its radio's daemon; a launch
  without that value is refused. `{instance_mac}` is the radio's own node MAC in a generated config file
  (empty on r1 on a host with Bluetooth, where the base line is kept). There too, for a stack with `spi_chips` on
  backend `spi`: `{radio_preset}` is the radio's daemon preset and `{usb_device}` its stick's `<bus>:<address>`.

### Build

`lhpc build` runs `build_steps` in the checkout. `bin` is the file that decides "is it built";
a build step is stopped when it stalls (10 minutes with no CPU, output or disk/network activity) or
at a 24-hour runaway guard; `build_timeout` raises that guard for a build that needs longer;
`build_marker` names a file written only by a completed build.
`keep_at_pin = true`, for a part with a `build_marker` in its source folder and that folder to itself: an update on Known
working or Latest stable leaves the source where it is when it is at that version, and builds it there when it reads not
built. Such an update does not run a changed build step of that part: change a value in `build_inputs` or an asset in
`asset_inputs` with it.
Beside such a part that is built, the stack's parts that are not built and those without a source are built by their names.
An SPI bus user (or a library it is built from) declares `kernel_cs_since`: its first commit that
supports kernel chip selects; in kernel mode a build without it is refused:
[chip-select mode](architecture.md#radios-bands-and-resource-claims).
CI's pin validation fails a pin that does not contain it.

```toml
  build_steps = [
    { argv = ["cmake", "-S", ".", "-B", "build"] },
    { argv = ["cmake", "--build", "build"], attributable = true },
  ]
  bin = "build/meshcom-loraham-bridge"
```

### Run & readiness

`readiness` says how LHPC verifies the start:

- `process`: the `process.exec_name` process is alive;
- `endpoint`: every `ready = true` endpoint came up (below);
- `manual`: an interactive TUI the operator runs themselves;
- `gps-feed`: the feed's own readiness marker (never the endpoint path existing);
- `daemon-band`: the LoRaHAM daemon, verified per radio by `GET STATUS` reporting `RADIO=READY`;
- `external-systemd`: a `units`-only component (no `run_argv`): LHPC prints
  `sudo systemctl start <unit>` and probes the unit.

`interactive = true` marks such a TUI: LHPC generates its config and prints the launch command
instead of spawning it. `gui_optional = true` on a stack's `main` marks a GUI app a headless box
may lack; build and start drop it instead of refusing the stack. A non-main interactive component
in such a stack (voice's ncurses variant) is the GUI's **fallback**: offered only where the GUI
cannot run, refused as a direct start target.

```toml
  readiness = "endpoint"
  run = "build/meshcom-loraham-bridge {bind} {port} {backend} {data_socket} {conf_socket} {password_file} {ping_interval} {pong_timeout} {rf_log} --rflog-path {runtime}/logs/{instance_dir}rf-meshcom.log --max-power {daemon:power}"

    [stack.component.process]
    exec_name = "meshcom-loraham-bridge"   # identity for ownership + stop
```

A component run by an interpreter (`exec_name = "python3"`) also sets `process.entry`: the
module after `-m`, or the script's file name, compared whole. Then a test, linter or editor run
that only names the module or script path is not taken for the component. Where the interpreter
is an absolute path of this install, `process.exec_path` (`"{source}/…"` or `"{controller_python}"`)
must also equal argv[0]: another venv or app running the same program is not the component. One
LHPC install per box is assumed: a component whose argv[0] is relative or bare relies on `entry` alone.

**Slow starters** set `readiness_timeout` (seconds, 0 = default, at most 600), e.g.
`meshcore-node` uses `120.0`. `reads_position = true` marks a component that consumes the
global position ([GPS](gps.md)).

**Slow stoppers** set `stop_timeout` (seconds the stop waits for the main process after its SIGTERM, 0 = 5 s,
at most 600); `meshcore-node` uses `40.0`. `stop_group_grace` (seconds, 0 = 30 s, at most 600) is the grace its
process-group members that outlive the main process get ([the stop](architecture.md#safety-model)); set it for a
component whose children save state after the main process has ended.

`pre_steps` run before the launch (`mkdir`, `chmod`, `symlink`); `post_steps` after it (`delay`, `exec`,
`tcp_wait`, `tcp_send`, `log_wait`). A post-start step marked `required` must pass before the start counts as
verified (a failure stops the component again); the other post-start steps are scheduled detached.
A post-start `log_wait` reads only a file that resolves, symlinks followed, inside the runtime or a source root (else
it times out), and needs `/proc/self/fd`; a `tcp_wait`/`tcp_send` host is an IP address in canonical form (no names,
no leading zeros); a `tcp_send` with a `schedule` or `interval` starts no new attempt after the schedule's end, its
last slot plus that slot's own interval.

### Endpoints

A `ready = true` endpoint gates start/stop verification (TCP ones must be loopback);
`role = "provider"`/`"listener"` endpoints also drive running-vs-degraded status.

```toml
    [[stack.component.endpoint]]
    kind = "tcp"                 # tcp | unix | path
    address = "127.0.0.1:{port:7000}"
    ready = true
    role = "listener"
    description = "MeshCom firmware client port."
```

A `client = true` endpoint with `scheme = "http"` or `"https"` makes the component a proxied web
**page** behind the console's nginx TLS/mTLS gate ([webserver](webserver.md#stack-web-ui-proxies)).
Optional `proxy_deny_paths` lists request paths the proxy refuses, spelling-tolerant (`/api/set_mode`
also refuses `/api/set_mode/…`, `/api/set-mode`, `/api/set.mode`). The app gets the `Host` that the browser typed,
with the port. Three more values are for a web UI that needs them:

- `proxy_start_page = true`: one page with addresses of its own (`/nodes`). An address whose last part has no dot,
  outside `/api/`, gets `/index.html`, so a reload works.
- `proxy_isolated = true`: a database in the browser (SQLite in `OPFS`). On HTTPS the page gets the two headers that a
  browser asks for.
- `proxy_own_page = true`: a server that refuses a page whose address it does not know (meshtasticd 2.8.4). The proxy
  names the server's own address as the sender when the request comes from the page itself, and leaves any other
  sender as it is. On https the `Host` is the server's own address too, on plain http the one that the browser typed.

A stack's first page is addressed by `<stack>@<rid>`,
any further one by `<stack>-<component>@<rid>`; "first" is manifest order with `main` sorted last. Page
ids must not collide (checked at load). A loopback `address` keeps the raw port off the network;
every TCP listener also needs `firewall` metadata and a `tcp.port.<n>` claim.

### Parameters & config files

`param` entries become CLI args (from the saved values at start,
[config layers](architecture.md#manifest-and-config-layers)) and web **Settings** fields. A
`config_file` generates a component's config from a base, updating only the named keys.

```toml
    [[stack.component.param]]
    name = "port"
    kind = "int"
    arg = "--port"
    default = "{port:7000}"
    label = "Control TCP port (= firmware XR_PORT)"
```

**Identity params.** The validator decides the accepted syntax and the enforcement class
([identity rules](architecture.md#identity-and-callsigns)):

| Validator | Accepts | Class | `default` |
|---|---|---|---|
| `callsign` | APRS/AX.25: base 3–6 chars + optional SSID `-1`…`-15` | licensed | `"{callsign}"` |
| `callsign_voice` | ≤ 11 chars, portable forms (`/`, `-`) | licensed | `"{callsign}"` |
| `callsign_meshcom` | digit-bearing base, suffix `-1`…`-99`, plus the one station call the firmware whitelists | licensed | `"{callsign}"` |
| `node` | ≤ 31 UTF-8 bytes | unlicensed local identity | `""` |
| `node_long` / `node_short` | ≤ 39 / ≤ 4 UTF-8 bytes | unlicensed local identity | `""` |

### Resources & dependencies

`resource` claims stop two components owning the same TCP port, radio or daemon socket (modes:
[architecture.md](architecture.md#radios-bands-and-resource-claims)). `depends_on` and
`start_order` sequence the stack.

```toml
    [[stack.component.resource]]
    key = "tcp.port.{port:7000}"
    kind = "tcp-port"
    mode = "exclusive"           # exclusive | provider | consumer | cooperative | requirement
```

A component with a per-radio `backend` enum param (Reticulum, Meshtastic: `daemon` | `spi`) may key a `resource` or
`require` with `backend = "<value>"`, add dependencies per value with `backend_depends = { <value> = ["<component>"] }`
(an optional component named there is admitted though optional), derive a hidden file key with
`from_backend = { <value> = "<text>" }` and write a file key (not a flag) on one backend only with
`only_backend = "<value>"`: each instance gets only its backend's entries. On the `backend` param,
`spi_radio_default = "<value>"` is what an unsaved instance on an SPI-model radio reads, and `spi_chips = ["sx1262"]` names
the radio chips the stack's `spi` drives, on the SPI bus or a USB stick; without it, `spi` takes any radio on the SPI bus.
A `require` with a `backend` may add `needs_if = "spi"` or `"usb"`: it is needed only when a radio on that backend has that
transport (`/dev/spidev0.0` is not, with a USB stick alone), and also while no radio is on that backend or the hardware
list cannot be read.
`backend_marker = { <value> = "<text>" }` with `marker_path` (runtime-root relative) and `marker_note`:
that backend needs the text inside that file; the start refuses it otherwise
(`<stack>@<rid>: backend <value> needs <marker_note>`), and an unsaved instance's first start saves the param's default
only when its marker is found. Nothing else reads the file. `<venv>/lib/python3*/` in the path is the folder of the Python
that `<venv>/bin/python` links to (a venv made with `--copies` has no such link, and its build does not count).

A `require` may name the install sources it holds on with `sources = [...]` (`pinned`, `stable`, `dev`, `binary`; no
key = every source). The install gate, the start gate, the stack page's System dependencies section and `lhpc doctor`
judge each row on the source the stack is installed from, or is about to be installed or updated from. Build tools,
and the -dev header and library-file probes of a component a binary covers, hold on the source lanes only
(`["pinned", "stable", "dev"]`): a binary install checks the artifact's own runtime packages for its target instead. A
row only a newer firmware needs names the lanes whose firmware has it.

### Other keys

Keys the MeshCom example does not use:

| key | level | meaning |
|---|---|---|
| `[stack.binary]` | stack | the prebuilt-binary channel: `index_url`, `covers` (the components whose source and build the artifact replaces), `publish_roots`, `proof_paths`; [binary channel](provenance.md#the-binary-channel) |
| `pin_tag` | source | a readable tag beside `pin_commit`; never used to verify the checkout |
| `pre_steps` / `post_steps` | component | steps before and after the launch ([Run & readiness](#run--readiness)) |
| `run_env` | component | extra environment for the run; a value `@file:PATH` is that file's first line, and a missing file blocks the launch (`@file?:PATH`: empty instead) |
| `optional` | component | an optional dependency of the stack: a stack or bulk build skips it when it is not installed |
| `tx_capable` | component | the component can transmit; without it its TX state is always disabled (RX-only) |
| `venv_packages` | component | Python distributions in the component's `.venv` whose versions `lhpc status --versions` shows |
| `state_root` | component | a `state/<name>` directory of persistent state outside every checkout; updates and rebuilds keep it, `clean --purge` removes it |
| `secret_files` | component | bare file names under `config/secrets/` that belong to this component alone; `clean --purge` removes them, update, rebuild and uninstall keep them |
| `instance_arg` | process | the instance's identity in argv (option, value template), matched as whole tokens |
| `secret_ref` | param | `<table>.<key>` in `config/secrets.toml`, the param's only source: it must be hidden and declare no default |

## The lifecycle

```bash
lhpc install meshcom --source pinned --yes   # adopt + verify every component's source at its pin
lhpc build meshcom           # run each component's build_steps
lhpc test meshcom            # host tests (RX-safe), optional
lhpc stack start meshcom@<rid>  # start in order; verify readiness per component
lhpc stack stop meshcom@<rid>   # identity-verified stop, endpoints confirmed gone
lhpc update meshcom --yes    # binary stays binary, a source keeps the lane it was installed from
```

The web console has the same actions per stack.

## Add a new stack

1. Copy a similar `[[stack]]` block and rename `id` / `name` / `main`.
2. Give each component the sections above, plus `requires_daemon_tx` and `band` (and `bands = ["433", "868"]`
   for one that may run on either band; [TX safety](operations.md#tx-safety); a new band or a band taken away:
   [adding a band](adding-a-band.md)).
3. Install, build and start it, and read the typed outcomes:

   ```bash
   lhpc install <id> --check
   lhpc install <id> --source pinned --yes
   lhpc build <id>
   lhpc stack start <id>@<rid>
   ```

## Maintain an existing stack

- **Bump a version:** [maintenance.md → Moving a pin](maintenance.md#moving-a-pin).
- **Flaky "did not start/verify":** raise `readiness_timeout` for a slow port; for a wrapper
  that backgrounds the real process, set `process.exec_name` to the process owning the ready
  endpoint.
- **Add a setting:** add a `param` (CLI) or a `config_file` key (generated config).
- **Retire a component:** remove it. `lhpc uninstall` removes a source path only when no
  remaining component declares it or reaches it through `build_requires`; a shared checkout is
  kept and records the departing components.

## Validate your change

The manifest is validated at load: a bad readiness policy, command, endpoint, page id or
`readiness_timeout` fails the load.

```bash
python -m compileall -q lhpc
python -c "from lhpc.core.manifest import load_manifest; print(len(load_manifest()), 'stacks OK')"
python -m pytest -q tests/stacks/test_manifest_validation.py tests/stacks/test_manifest_model.py tests/stacks/test_manifest_graph.py
```
