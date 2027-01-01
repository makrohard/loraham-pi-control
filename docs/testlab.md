# Test lab: the real console without a Raspberry Pi

The test lab runs the real LHPC (Flask console, CLI, stack processes, installs and builds)
against deterministic fake hardware and OS backends. No Pi, no radio, no root.

## Contents

- [Quick start](#quick-start)
- [What is real, what is simulated](#what-is-real-what-is-simulated)
- [Launch](#launch)
- [Scenarios and the Test Lab panel](#scenarios-and-the-test-lab-panel)
- [Running the verification lanes](#running-the-verification-lanes)
- [Builds that wait for the lab](#builds-that-wait-for-the-lab)
- [The x86 leg](#the-x86-leg)
- [Lighthouse release check](#lighthouse-release-check)
- [Codespaces costs](#codespaces-costs)

## Quick start

**On your PC** (Linux x86-64 with Docker or Podman; no GitHub account, no Codespace). Docker Engine older
than 28.3.3 can let other hosts on the same network segment reach the ports the line publishes: update
Docker or use rootless Podman.

```sh
docker run --rm -p 127.0.0.1:8770:8771 ghcr.io/makrohard/lhpc-testlab bash -c 'bash .devcontainer/start.sh && exec socat TCP-LISTEN:8771,fork,reuseaddr TCP:127.0.0.1:8770'
```

With Podman, type `podman` for `docker`. The first run downloads the [lab image](#the-lab-image) (about 2 GB),
later runs start the downloaded one. Open the console at <http://127.0.0.1:8770>; if port 8770 is taken on your
PC, put a free port in place of the first `8770` in the line and in the address. **Ctrl-C** stops the lab and
discards its state. The line publishes the console only. Meshtastic's web UI listens on all interfaces in the
lab: add `-p 127.0.0.1:9443:9443` to the line (`9576` for meshtastic on r2) and open <https://127.0.0.1:9443>
(self-signed certificate). The other stack UIs listen on the lab's loopback only: for them, use a Codespace.
If the line cannot connect to the Docker API, start the Docker service (Fedora ships it off) or use Podman.
To move to a later release's image:

```sh
docker pull ghcr.io/makrohard/lhpc-testlab
```

**In your browser** (a Codespace: needs a GitHub account and uses its [Codespace hours](#codespaces-costs)):

1. Click **[Open in GitHub Codespaces](https://codespaces.new/makrohard/loraham-pi-control?quickstart=1)**,
   then the one button on the **Create codespace** page (default settings). If you already have a matching
   codespace, GitHub shows **Resume this codespace**, which keeps the lab image it was made with; **Create
   a new one** takes the newest. A new Codespace starts from the newest published [lab image](#the-lab-image),
   built at each release with every stack built. Codespaces are **x86-only**. A Codespace on another branch
   runs that branch's code with the release's stacks.
2. Wait while it starts. A new Codespace pulls the lab image first.
3. The **LHPC console opens in a browser tab** (port 8770); if not: **Ports** tab → **8770** →
   the globe icon.

The stacks (kiss, graywolf, meshcore, reticulum with sideband, voice, meshcom, meshtastic) come
built in the image; in a lab without them (no `state/testlab/populated` marker) they install and
build in the background after the console is up (the binary channel wherever our binaries cover the host,
[What is real](#what-is-real-what-is-simulated); else source; log: `~/lhpc-populate.log`). To run
one: **Apps** → the stack → **Start** (a stack is listed once its background install has fetched
it; **Build → Start** if its build has not finished). Fault scenarios and traffic injection: the
**Test Lab** panel (top banner link).

[![Open in GitHub Codespaces](https://github.com/codespaces/badge.svg)](https://codespaces.new/makrohard/loraham-pi-control?quickstart=1)

## What is real, what is simulated

| Real | Simulated |
|---|---|
| The web console (waitress), every page/form/confirm flow | The radios: a fake `loraham_daemon` speaks the daemon's wire protocol (raw + framed + CONF sockets) with scenario-driven `RADIO=` state |
| The CLI (`lhpc …`, the installed executable) | NetworkManager (`nmcli`: profiles, scan, join, wrong-password, AP fallback) |
| The headless stacks (`populate`: kiss, graywolf, meshcore, reticulum with sideband, voice, meshcom, meshtastic) install/build/start/stop through the production lifecycle; meshcom (emulated-ESP32 qemu) and meshtastic (sim radio) install from the binary channel on aarch64 and x86_64 | logind power handshake (`busctl` CanReboot/CanPowerOff) |
| nginx (the stackweb proxies run a real unprivileged nginx driven by the lab supervisor) | `systemctl` (stateful unit model in `state/testlab/units.json`) |
| PKI / certificates (pure Python) | The boot identity: a simulated reboot stops owned stacks, advances the boot id and uptime epoch; the host never reboots |
| gpsd: a real listener on 127.0.0.1:2947 streaming checksum-valid NMEA | The firewall receipt paths (relocated under the lab root via `LHPC_FW_PATH_PREFIX`; the real freshness logic runs on them) |

Never real in the lab: `sudo`, `apt`, `nft`, host shutdown. The lab user is unprivileged with
no sudo — that privilege drop, not an argv filter, is the safety boundary; the lab additionally
refuses direct host mutators with a typed message.

The manifest overlay forces Graywolf's APRS-IS uplink to a local sink (`127.0.0.1:14580`), never
the live network. meshtastic runs upstream's `sim` radio, reticulum fake spidev/gpiod shims;
voice and sideband (GTK/Kivy) run headless under Xvfb, not viewable. `chat`, `nomadnet` and
voice's terminal variant are interactive TUIs LHPC never auto-spawns.

## Launch

**Codespace:** the badge above starts from the [lab image](#the-lab-image), every stack built,
and the console starts on **8770** (forwarded privately); a restart re-runs
the idempotent start script, which also starts the fake gpsd and the APRS-IS sink again
(`lhpc-testlab fakes`). Stack UIs: graywolf **8080**, meshcom **18083**, meshcore (it runs as meshcore@r2, the lab list's
868 radio) Web UI **8921** (Companion TCP **5133**), meshtastic **9080** (a plain-HTTP socat bridge to
meshtasticd's self-signed `:9443`, which the Codespace proxy 502s on). **8444, 8445, 8447, 8577, 8579,
8580, 8581, 8582** are forwarded for stack proxy pages (the lab list's r1 and r2), which you create on the Webserver page;
**8446, 8448–8451** for a page saved on the old positional default.

**Any container/box:**

```sh
export LHPC_SYSTEM_PROVIDER=lhpc_testlab.provider:build   # the generic lhpc hook
export LHPC_TESTLAB=1
export LHPC_RUNTIME_ROOT="$HOME/loraham-pi-control"          # or anywhere empty
export LHPC_BOOT_ID_FILE="$LHPC_RUNTIME_ROOT/state/testlab/host/boot_id"
export LHPC_FW_PATH_PREFIX="$LHPC_RUNTIME_ROOT/state/testlab/host"
lhpc-testlab init        # the ONLY verb that works before the lab root exists;
                         # refuses any non-empty root that is not already a lab root
lhpc-testlab reset       # bootstrap + hardware + callsign + fakes + fake daemon;
                         # plus the host's binary-channel stacks
lhpc-testlab web         # console (real lhpc + the lab panel) on http://127.0.0.1:8770
```

A fresh lab has no manifest overlay (nor has a lab whose last reset aborted at its overlay step; an overlay
written by an older lab is never used), and lhpc loads no manifest until a reset writes one: stack commands and
the console's stack pages fail; run `lhpc-testlab reset`.

Activation is a two-key latch: `LHPC_TESTLAB=1` in the environment AND the
`state/testlab/enabled` marker from `init`; a production process lacks the env var and never
activates. While active, every page carries the purple **TEST LAB — SIMULATED HARDWARE** banner.

### The lab image

The badge's Codespace starts from the public image `ghcr.io/makrohard/lhpc-testlab:latest`. The workflow
`.github/workflows/lab-image.yml` builds it at each release tag `v*`: the base image of `.devcontainer/Dockerfile`,
then `.devcontainer/lab.Dockerfile` runs `.devcontainer/oncreate.sh` in it (the lab setup and populate; it fails
unless every stack is ready), then the image is started once and its console must answer. It pushes the tag's
version, and `latest` when the tag is the newest release. A push to `dev` that touches `.devcontainer/`,
`.dockerignore` or the workflow builds and checks the image and pushes nothing. In the Codespace, onCreate
(`pip install -e . -e ./testlab`) installs the Codespace's own checkout over the image's. A run that fails before
its push leaves the previous image in place until it is repaired (below). Check the runs:

```sh
gh run list --workflow lab-image.yml
```

Repair a release's image (the maintainer; needs write access): run the workflow on its tag. It pushes the
version, and `latest` if the tag is the newest release; the git tag is never moved.

```sh
gh workflow run lab-image.yml --ref v0.X.Y
```

## Scenarios and the Test Lab panel

`lhpc-testlab scenario <name>` (or the panel at `/testlab`): `healthy`, `disconnected` (AP
fallback), `wrong-password`, `hardware-missing` (RADIO=FAILED + a missing dependency),
`degraded` (one band down, gpsd off, stale firewall receipt), `recovery` (faulty, self-heals
after 60 s). Running fakes poll the scenario file and follow within a second.

- `lhpc-testlab inject <433|868> <preset>` queues an RX frame the fake daemon delivers to the
  real chain (watch it arrive in graywolf).
- A top-level `"air": ["433"]` in the scenario file makes that band a virtual air: a frame one radio
  client transmits reaches every other client of the band once, as RX, and never the sender. This is
  how two emulated MeshCom nodes talk to each other without a radio.
- `lhpc-testlab reset` returns to the deterministic healthy baseline.
- `lhpc-testlab check` reports the fakes (gpsd, the APRS-IS sink; a fake that is down fails it)
  and per-stack readiness through the production gates; `lhpc-testlab fakes` starts a fake that
  is down, without a reset;
  `lhpc-testlab status` shows scenario, simulated boot and recent lab events.

Home's **Reboot** is simulated: owned process groups are killed (their ownership records
kept, as after a power cut), the boot identity advances and the production boot restore runs (its
journal: `state/boot-restore.json`); its one gate that reads the host's systemd user units counts
as passed, because the lab's console is not a user unit. The console stays up (the event log says
so).

## Running the verification lanes

```sh
python -m pytest -q testlab/tests                # unit and hardware lanes; the opt-in lanes skip
LHPC_ACCEPTANCE=1 python -m pytest testlab/tests/acceptance -q   # real server + real executable
LHPC_BROWSER=1 python -m pytest testlab/tests/browser -q     # headless Chromium (pip install -e ./testlab[browser])
LHPC_RELEASE_VERIFY=1 python -m pytest testlab/tests/release -q  # release lane: every stack installed, built, started
LHPC_SLOW_BUILD=1 SLOW_CPUS=0.25 SLOW_MEM=416m SLOW_WRITE_IOPS=120 SLOW_READ_IOPS=1200 \
  python -m pytest testlab/tests/slowbuild -q   # slow-build lane: only inside the throttled container
```

With `LHPC_OFFLINE_CONSOLE=1` (set in CI, needs the lab image) the acceptance lane also starts a second
console whose binary-index fetch goes to a closed proxy and checks that meshtastic's Update confirmation and
Home answer within 15 s (commands run with the runner's own environment are not covered).

**From a worktree, prefix these with `PYTHONPATH=$PWD:$PWD/testlab`** (or re-run
`pip install -e . && pip install -e ./testlab` there): the lab lanes' console and CLI
subprocesses import `lhpc` and `lhpc_testlab` from the editable installs, i.e. whichever checkout was
`pip install -e`'d, and can pass on another checkout's code. CI installs from the commit itself.

**What a CI lane may fetch.** A lane reaches an external service only where that service is what it
proves. Everything else is acquired before the lane's tests run, in steps of their own with the
transfer backoff (`backoff` in `.github/scripts/retry.sh`: retry at once, then after 1, 2, 5 and 10 min,
then every 10 min until the waits would pass 30 min): the lab image (built from the commit's
Dockerfile) and, each proved complete with no network, the upstream git sources as mirrors
(`.github/scripts/mirror-sources.py`, which the product's own `git clone` reaches through the lab
user's `~/.gitconfig`); the lhpc-binaries artifacts of the job's `BIN_STACKS`,
each from the release its index entry names, `binaries` or `binaries-2`
(`.github/scripts/acquire-binaries.sh`, read through the lab-only
`LHPC_BINARY_MIRROR`, which fails closed; the release lane only with
[`waiting`](#builds-that-wait-for-the-lab)); the testlab lane's Python packages, Chromium and the
Meshtastic web client's archive (`.github/scripts/lab-lane-install.sh`). Release-verify's
Python packages and its Chromium are fetched at the start of its lane's step, and its dev lane clones the commit
in `testlab/meshtastic-develop.sha` (`mirror-sources.py pin-dev`; a commit the mirror lacks stops
the job there). The product's own pip steps, a
pinned release download and a build step's packages still fetch, as for a user: an install or a
build whose decisive error line is a failed transfer is repeated with the same backoff, and one
still failing leads with `EXTERNAL-UNAVAILABLE what=<token>` (`transfer` in
`testlab/lhpc_testlab/release.py`), never with a stack-regression marker. A browser that does not start
in the check of Meshtastic's web client leads with that line too (`what=browser`).

`testlab/tests/unit` tests the simulator itself and `testlab/tests/hardware` the hardware test line in dry mode
([hardware proof](../testlab/hardware/hardware-proof.md)); the four opt-in lanes:

- **acceptance** drives the running server and the real `lhpc` executable and verifies the
  effect. `test_http_smoke.py` sweeps the app's own `url_map`: every parameterless GET must
  render, every POST must refuse a request without a CSRF token (existence and CSRF discipline,
  not effects — those are the named acceptance tests and LHPC's in-process web suite).
- **browser** drives headless Chromium (no virtual display) against the running console: the
  system box under controlled `/api/system` responses, the Apps page's lazy bodies, the GPS
  panel, a 390 px phone viewport. Without a usable Playwright and Chromium it skips with the
  reason; under `CI`, which provides them, it fails instead.
- **release** is the evidence a pin release needs. On a fresh lab root it installs every stack
  on its default channel (published binary, else the pin),
  builds, starts and verifies it by its own state (port, client tool, node info); Meshtastic's web
  client is opened in a browser too and has to show the node as connected
  (`testlab/lhpc_testlab/smoke_web.py`, the check of our own builder); interactive
  components must draw, stay up and exit on a real terminal, GUI ones run where LHPC's GUI
  predicate allows. It then re-proves every managed checkout with the production identity
  verifier against the candidate manifest's pin, and every artifact against its receipt. Last,
  the daemon leg runs Meshtastic on backend `daemon`: the dev-lane commands move meshtasticd to
  the develop commit in `testlab/meshtastic-develop.sha` (PlatformIO's build cache kept per that
  commit), the bridge stays at the candidate's pin and talks to the fake daemon; nothing it runs
  is marked as a stack regression. Before
  any install it checks that every binary stack of the packaged manifest (the daemon too, a lab
  fixture in the later cases) has an entry compatible with the candidate (built for the
  candidate's pins and inputs), published or [waiting](#builds-that-wait-for-the-lab).
  - Case names are the contract (`test_release_<stack>`); the required ones are listed in
    `testlab/lhpc_testlab/data/required-release-cases.json`, so an automated release requires
    the stack it moved to have PASSED (a skip or a count is not proof). The first case fails if
    that list and the module disagree. The job itself fails when a required case did not pass,
    skipped or missing included (`.github/scripts/release_cases_passed.py`), so its conclusion
    alone is that gate.
  - Only a failure at a genuine per-stack step carries the JUnit marker
    `STACK-REGRESSION stack=<id> phase=<install|build|start|readiness>` (grammar and unmarked
    sites: `lhpc_testlab.release.stack_regression`); a build only at a step the manifest marks
    `attributable = true` (a compile, a patch, a check over fetched code), never at a fetch. A
    readiness failure is marked only when LHPC's status reports the component stopped or failed, or
    an interactive program exited or drew a traceback or an exception line; otherwise it is unmarked, carries the logs'
    tails and is never retried (`readiness_failed`); its timeout captures the program's stack (SIGABRT
    with Python's faulthandler), and NomadNet's case also records every Reticulum process's stack
    (`reticulum_peers_snapshot`). A regression that only hangs is therefore unmarked, and the release stops at its proof.
    One part has a name of its own there, for it moves by itself: `stack=meshtastic-web` marks Meshtastic's web client when a
    file that it names is missing or when the browser does not get it connected, a step that is not done in 120 s included. Without
    a mark the release bot goes by the name of the case.
  - **No fail-fast (`-x`):** every case is evaluated; the cases chain over one radio pair, so a case
    that depends on an earlier one is skipped when that one did not pass. A failing case's cleanup
    stops what it holds and proves the lab clean, or raises an unmarked teardown error. A run with
    any required case not passed never satisfies the publication gate.
  - In CI it is the `release-verify` job ([when it runs](maintenance.md#what-ci-enforces)). It
    uploads `junit-release.xml`, the recorded versions and the lab's own logs.
- **slow-build** is row C of the [slow-target build row](maintenance.md#branches-and-releases):
  the CI job `slow-build` runs it inside a container throttled to a Pi Zero 2 W's CPU, disk and
  memory (the limits and their measured rationale are the job's `env`; `SLOW_CPUS` is sized per run
  by `testlab/slowbuild/cpu_quota.py`, at most 0.25). It times each lane stack's install (clone,
  checkout, the Meshtastic CLI venv), every component's build (wall time and longest quiet gap), the
  graywolf upstream fetch and a self-update from the previous release tag, then checks them with
  `lhpc.core.slow_target` against `tests/data/slow-target-builds.toml`. Their transfers are made
  before the lane, with the transfer backoff, and each one's wall time is written to
  `transfers.toml` in the evidence: recorded, never judged. The lane times against the local copies
  and checks, before timing, that git and pip see them, so the budget judges local work; the graywolf
  build's `.deb` and the Meshtastic web client's archive too: their build steps read the local
  copies (`GRAYWOLF_BASE_URL`, `LHPC_MESHTASTIC_WEB_TARBALL`).
  The lab's reset reads the lhpc-binaries artifacts from the same binary mirror as the testlab job.
  - `test_slow_build_env` fails unless the throttle is in force — `io.max` holds a tight line for
    the writable layer's disk the job measured (`SLOW_IO_ROOT_DISK`) and for the disk behind the
    calibration work dir, each by name — and no
    `LHPC_BUILD_*` override is set; nothing is recorded otherwise. `test_slow_build_calibrated` runs
    `testlab/slowbuild/calibrate.sh` and fails while the container is faster than the Zero on any
    part (cpu, io, mem) of the same workload (then tighten that part's throttle; a throttle never
    loosens). `test_slow_build_budget` names every
    operation over budget or without evidence.
  - The job fails unless those three cases, every stack case and both self-update cases
    (`test_slow_build_selfupdate`, `test_slow_build_selfupdate_cut_from_0138`) PASSED
    (a skip is not a pass; the one exception is the
    [bootstrap state](maintenance.md#branches-and-releases)) and uploads
    `slow-build-evidence`: `slow-target-builds.toml` (`source = "throttled-ci"`), the JUnit and the
    E/Z summary, which is also the job summary. The upload is a transfer after the verdict: it
    is tried twice, two minutes apart, and never fails the job; a run whose upload failed twice
    says so in a warning and in its summary, and has no evidence artifact (re-run the job for one).

## Builds that wait for the lab

A new program build of lhpc-binaries goes public by a step of its own, after the lab's verdict: until then its index
entry waits in a file no box reads ([lhpc-binaries README](https://github.com/makrohard/lhpc-binaries#waiting-builds-public-only-after-the-test-lab)).
The input `waiting` takes the build-binary run ids, separated by blanks, on the LHPC commit the builds were made from:

```sh
gh workflow run testlab.yml --ref <ref> -f release_verify=true -f waiting="<run id> <run id>"
gh workflow run testlab.yml --ref <ref> -f pc_verify=true -f waiting="<run id> <run id>"
```

- Every job that installs binaries then takes these builds before any public one, the release lane too. A build for
  another machine than the job's is left out. Of two waiting builds of one stack and machine only the later run is
  installed and tested: name only that one.
- A run id with neither a waiting file nor a public entry stops the job. For a run that is public already the job
  installs the newest public build, as a box does.
- Without `waiting` the release lane installs from the public release, as a box does.
- Green: make them public with **publish-waiting** in lhpc-binaries. The daemon's build is only checked for its entry
  here (the lab simulates the daemon). A build for Ubuntu 26.04 (`amd64-resolute`) runs in no lab job; `install-pc`
  installs it once it is public.

## The x86 leg

The CI job `testlab-x86` runs the `testlab` job's own steps (one step list in
`.github/workflows/testlab.yml`) on an x86_64 runner (`ubuntu-24.04`). The binary mirror and the
reset take the stacks lhpc-binaries publishes for the runner's target (`BIN_STACKS`): meshcom and
meshtastic from their amd64 binaries.

- It is not a required check, and a red x86 job does not turn the run red (`continue-on-error`).
  Its own conclusion is read per run:

  ```sh
  gh run view <run-id> --json jobs --jq '.jobs[]|select(.name=="testlab-x86")|.conclusion'
  ```

- It never runs in a release run (a push to `main` or a dispatch with `release_verify=true`): its
  `if:` is the exact negation of `release-verify`'s, so it cannot hold `slow-build` or keep a
  release automation from re-running the arm jobs of that run. It runs in every other run: `dev`
  pushes, pull requests and dispatches, a `pc_verify=true` one too.
- Its lab logs upload as `testlab-logs-testlab-x86`; the arm job's stay `testlab-logs-testlab`.
- The PC check, the job `release-verify-x86`, runs `release-verify`'s own steps on the same x86_64
  runner, only in a dispatch with `pc_verify=true`. That run and its concurrency group are its own:
  it cannot hold or re-run-block a release run, and neither waits behind the other on one ref. This
  holds for two separate dispatches, one input each; a dispatch with both inputs runs both jobs.
  Start it on a ref:

  ```sh
  gh workflow run testlab.yml --ref <ref> -f pc_verify=true
  ```

  Its evidence uploads as `testlab-logs-release-verify-x86`; its conclusion is read per job:

  ```sh
  gh run view <run-id> --json jobs --jq '.jobs[]|select(.name=="release-verify-x86")|.conclusion'
  ```

## Lighthouse release check

The CI jobs `lighthouse` and `lighthouse-merge` in `.github/workflows/testlab.yml` run Lighthouse
on the console pages listed in `testlab/lighthouse/pages.txt` (one page of each kind, at least one
per page route), mobile and desktop, served by the lab console in the simulated lab. They run
with `release-verify`'s triggers: a push to `main` and a dispatch with `release_verify=true`.

- Each page and form is compared with its row in `testlab/lighthouse/scores.json` (performance,
  accessibility, best practices, SEO). An accessibility, best practices or SEO score below its
  recorded one fails. Performance depends on the host: it is recorded and shown in the table, never
  judged. A page below its row in a judged category gets two more runs and the median of the three
  counts. A Lighthouse run that fails gives no result, and that page and form fails. A row's
  `reason` says why its recorded score is below 1.00; it never excuses a further drop. A lower
  judged score is accepted only through a reviewed re-record of that row.
- `lighthouse` runs on x86_64 in four shards (shard i takes the lines i, i+4, ... of
  `pages.txt`), 60 minutes each; a red shard does not cancel the others. When a shard nears its
  limit, add a shard to the job's matrix.
- Lighthouse and its browser installer come at the exact versions of
  `testlab/lighthouse/package-lock.json`, Chrome for Testing at the version in
  `testlab/lighthouse/chrome-version`. A shard refuses a Chrome binary whose `--version` is not that
  version.
- `lighthouse-merge` joins the shards into one table, the release record: its job summary and the
  artifact `lighthouse-record`. It fails when a page is in no shard or in two, or an accessibility,
  best practices or SEO score is below its row. The check is green when every shard and
  `lighthouse-merge` are green.
- `tests/repo/test_lighthouse_pages.py` fails when a GET page route of the console has no line in
  `pages.txt`, or a line matches no page route or does not answer 200 (a level id the console does not have).
  It also fails when `scores.json` has no row for a listed page and form, a row for a page not
  listed, or a row below 1.00 without its `reason`.

Record the scores (a new page, a Chrome bump) on the runner, never on a PC:

```sh
gh workflow run testlab.yml --ref <ref> -f release_verify=true -f lighthouse_record=true
```

The `lighthouse-record` artifact of that run then holds `scores.json`; commit it with a `reason`
on every row below 1.00.

## Codespaces costs

A Codespace is billed to the account that opens it: compute per core-hour and storage per
GB-month, against that account's free tier. Stop the codespace when done (auto-stop: 30 min idle by
default); delete it to stop storage billing.
