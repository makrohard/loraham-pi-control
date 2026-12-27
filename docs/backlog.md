# Backlog — accepted deferrals

Known gaps reviewed and left for a later change.

## Contents

- [SX1262 on 868 — not run on hardware](#sx1262-on-868--not-run-on-hardware)
- [On-air coverage](#on-air-coverage)
- [Independent review](#independent-review)
- [Safety invariant IDs](#safety-invariant-ids)
- [No `--live` interface](#no---live-interface)
- [Gates that still fetch at test time](#gates-that-still-fetch-at-test-time)

## SX1262 on 868 — not run on hardware

The direct-SPI driver's 868 path is code-complete and differs from the on-air-proven 433 path
only in the band profile; treat a first 868 run as a hardware test. Which profile has run on
silicon: [stacks/reticulum.md](stacks/reticulum.md).

## On-air coverage

Each RF stack is accepted on air against a real vendor peer at near-field range; nothing is
proven about range. Never exercised:

- Graywolf's scheduled beacon across a slot boundary (the on-demand beacon is proven; no defect
  is established).
- MeshCore's repeater forwarding between two third-party nodes (only its own traffic is proven).
- Removing the daemon's TX guard delays (433: 10 + 10 ms before TX; 868: 50 ms after TX): their
  need cannot be measured within a 1 % duty cycle, so they stay.

## Independent review

Nobody outside the project has reviewed the [safety model](architecture.md#safety-model); the
tests named next to each guarantee are the only evidence.

## Safety invariant IDs

There is no enumerated invariant registry; `@pytest.mark.safety` ids are a P0.x id where one exists,
else a descriptive slug (the set in use is in `tests/`). The
[invariant table](architecture.md#invariant-table) has no id column, so the ids do not map to it.

## No `--live` interface

`--live` is absent from the CLI and the service params because that interface is not frozen.
Live daemon tuning is the whitelisted CONF-socket path ([stacks/daemon.md](stacks/daemon.md)).

## Gates that still fetch at test time

Some test gates still reach the network while they run
([maintenance](maintenance.md#gates-that-still-fetch-at-test-time)). Closing them:

- **The demo's dependency closure:** for the boot gate, fetching the pure-Python wheels it takes from
  PyPI (Flask, Werkzeug, Waitress, Blinker, ItsDangerous) before it, too; for the browser gate, serving
  Pyodide and its packages from the bundle.
- **The testlab acceptance lane's Graywolf and MeshCore steps:** acquiring the Graywolf `.deb` and
  MeshCore's wheels before the lane, as the `slow-build` job does for its timed builds.
