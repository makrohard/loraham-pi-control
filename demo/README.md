# LHPC interactive demo (GitHub Pages)

A static, interactive demo of the LoRaHAM Pi Control console: the real Flask app running in the
browser under [Pyodide](https://pyodide.org) against an in-browser simulation backend. No
server, no Raspberry Pi, no real radios.

**Live:** `https://makrohard.github.io/loraham-pi-control/`

## Contents

- [What you can do](#what-you-can-do)
- [Independence (by design)](#independence-by-design)
- [How it works](#how-it-works)
- [Develop & test locally](#develop--test-locally)
- [Deploy](#deploy)
- [What runs vs what's simulated](#what-runs-vs-whats-simulated)
- [Other limitations](#other-limitations)

## What you can do

Browse the dashboard and Apps, open a stack, and **install → build → start → stop** it; every
action is simulated and the real console reflects it. What is installed, built and running
persists across reloads (localStorage), saved settings do not; **Reset demo** returns to a clean
configured box.

## Independence (by design)

`demo/` is its own `lhpc_demo` package, front-end and Pages workflow. It is not part of the lhpc
wheel or image and does not import `testlab/`; it only loads the lhpc wheel into Pyodide.
`lhpc/` knows nothing of it.

## How it works

- Pyodide loads the lhpc wheel and its dependencies (Flask, Jinja, cryptography). The
  demo installs shims for `fcntl`, `grp`, `pwd`, `os.geteuid` and IPv6 addresses in `socket` (`lhpc_demo/shims.py`)
  before importing lhpc.
- `lhpc_demo.DemoService(ControllerService)` overrides the state predicates
  (`is_installed`/`is_built`/`stack_running`) to read an in-memory model and the lifecycle
  actions to flip it, so the real dashboard/apps render logic shows simulated state without
  git, gcc, processes or hardware.
- `lhpc_demo.bridge` holds one persistent `app.test_client()` (the session cookie and CSRF
  token survive), seeds a configured box (boot id, radio board, callsign), and exposes
  `handle(method, path, form)` to the front-end.
- `web/boot.js` loads Pyodide, installs the wheels listed in `wheels.json` and shows each
  rendered page in an iframe, where the console's own scripts run unchanged. Links, form submits
  and the scripts' `fetch` calls go through the bridge.

## Develop & test locally

From `demo/`, assemble the bundle (rebuilds both wheels, copies lhpc's static assets, writes
`wheels.json`):

```
PYTHON=python tools/assemble.sh
```

Then run the two gates: [demo tests](tests/README.md).

## Deploy

`.github/workflows/pages.yml` assembles the bundle and runs both gates on every push to `main`
and `dev` and on manual dispatch (a `cons/*` train ref runs it by dispatch). Only a run on
`main` deploys to Pages, which also refreshes the bundled lhpc version.

## What runs vs what's simulated

The console is real; the stacks it manages cannot run in a browser sandbox, so they are
simulated:

- **Native stacks** (kiss, graywolf, meshtastic's `meshtasticd`, meshcom's qemu, chat, voice) —
  a browser runs only WebAssembly, not machine code.
- **Python stacks** (Reticulum/rns, lxmd, nomadnet, sideband, the MeshCore host) —
  `RNS.Reticulum()` needs OS network-interface enumeration and threads (it crashes in the
  sandbox), the MeshCore host runs worker threads too, and nomadnet and
  sideband need a terminal/display.
- **daemon** — simulated but live: `lhpc_demo/daemon_sim.py` feeds the real radio panels with
  time-varying STATUS/STATS/CHANNEL and a rolling RX/TX feed, so a started band shows READY
  with a moving RSSI/monitor. It comes up per band when a stack runs on that band.
- **GPS receiver** — simulated but live: Apps → Position → Monitor shows a 3D fix (fixed
  position, nine satellites, seven used). Its synthetic NMEA goes through the real parser
  (`gps.NmeaSnapshot`), which fills the fields, Skyview and NMEA stream. The GPS Settings form
  is the real one.
- **Network** — `lhpc_demo/network_sim.py` answers the `nmcli` commands of the real Network panel: scan, join,
  Auto-join, a new password, forget, the access point on, started, off and removed, and its subnet. The switch itself
  is simulated. **Box** in the demo bar chooses the box: a headless Raspberry Pi with or without a cable, or in a new
  network that Home asks about, a PC with or without Wi-Fi, a Raspberry Pi desktop with two Wi-Fi cards or without the
  authorization. A chosen box starts with its first settings; the stacks stay.
- **Firewall and web server** — shown as set up: the pages, the checks and Apply are the real
  ones, over a simulated firewall and nginx. The certificates are real, made in the browser, but
  the demo hands out no files. No page opens on the ports they name.
  Another program holds port 9090 there: set it as the console's port to see the refusal and its free port.
- **Doctor** — the real checks, on a simulated box with SPI, GPIO, systemd, the system packages and
  the sources of the installed stacks.
- **Update checks and Install Stacks** — answered at once and marked "(simulated)": an installed
  source is up to date, and a selected stack is installed and built, with no tests and no live log.
- **Log windows** — a fixed, anonymized copy of real box logs (`lhpc_demo/fixtures/`, its README
  names the rules and what is kept). A stack started in the demo writes its own start and RF logs.

The demo shows operating the box — install/build, start/stop with one-stack-per-band handoff,
a live radio — but not the stacks' own software or web UIs; for those use the
[Codespace](../docs/testlab.md).

## Other limitations

- Stack web UIs (graywolf 8080, etc.) cannot open.
- Fault scenarios are not simulated.
