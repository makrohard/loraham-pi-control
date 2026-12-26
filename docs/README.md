# Documentation

The `lhpc` docs by task; the top-level README links the install pages. Start with Architecture, then the CLI.

## Contents

- [Understand](#understand)
- [Operate](#operate)
- [Reach it](#reach-it)
- [Stacks](#stacks)
- [Verify](#verify)
- [Policy](#policy)

## Understand

- [Architecture](architecture.md) — the model and the safety invariants.

## Operate

- [CLI](cli.md) — every command and flag.
- [Install on a Raspberry Pi](install-pi.md) — by hand, from a freshly flashed card to running stacks, step by step.
- [Install on a PC](install-pc.md) — Debian 13 or Ubuntu 26.04 on x86_64, step by step.
- [Operations](operations.md) — running the box: boot restore, TX safety, secrets, backup, the console.
- [Logs](logs.md) — job logs, the run-log cap, the RF log page and Decrypt.
- [GPS](gps.md) — the global position source and how each stack uses it.
- [USB radios](usb-radios.md) — LoRa sticks behind a CH341: the models, one USB id for all, adding a stick.
- [Building a LoRa USB radio](usb-lora-diy-build.md) — CH341A + a LoRa module (RFM98PW, SX1276/78 or SX1262) + EEPROM, step by step.
- [Maintenance](maintenance.md) — CI, branches and releases, moving a pin, Pi gotchas.
- [Backlog](backlog.md) — accepted deferrals; read before changing a unit template.

## Reach it

- [Deployment](deployment.md) — the console's systemd units and self-update.
- [Webserver and mTLS proxy](webserver.md) — the nginx front end and remote access.
- [SSH tunnel](ssh-tunnel.md) — the console and stack UIs over SSH only.
- [Wi-Fi](wifi-access-point.md) — the Network panel: joining a Wi-Fi, and the box as an access point.
- [Firewall](firewall.md) — the managed nftables firewall.

## Stacks

- [Adding a stack](adding-a-stack.md) — the extension contract.
- [Adding a band](adding-a-band.md) — the band list, and what a new or dropped band touches.
- [daemon](stacks/daemon.md) — LoRaHAM daemon; owns the radios.
- [kiss](stacks/kiss.md) — KISS TNC over TCP.
- [graywolf](stacks/graywolf.md) — Graywolf APRS station over `kiss`.
- [chat](stacks/chat.md) — APRS/chat TUI.
- [voice](stacks/voice.md) — LoRa voice.
- [meshtastic](stacks/meshtastic.md) — rootless `meshtasticd`.
- [meshcom](stacks/meshcom.md) — MeshCom firmware in QEMU.
- [meshcore](stacks/meshcore.md) — MeshCore chat node and/or repeater.
- [openHop on LHPC](openhop-on-lhpc.md) — using the openHop repeater under LHPC: what is yours, what LHPC owns.
- [reticulum](stacks/reticulum.md) — Reticulum node, through the daemon or over SPI.

## Verify

- [Test matrix](test-matrix.md) — the release test procedure on the box.
- [Test lab](testlab.md) — stacks against simulated hardware; the verification lanes.
- [Hardware proof](../testlab/hardware/hardware-proof.md) — the RF test line on real radios; its evidence is the run's record.
- [Test suite](../tests/README.md) — where a test goes and how to run it.
- [Test-lab package](../testlab/README.md) — the `lhpc-testlab` package.

## Policy

- [Contributing](../CONTRIBUTING.md) — opening a PR.
- [Maintaining](../MAINTAINING.md) — maintainer entry point: repositories, house rules, release checklists.
- [Provenance](provenance.md) — trust in managed source and the binary channel.
