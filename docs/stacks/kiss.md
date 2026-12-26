# Stack: KISS/TCP TNC

A daemon-backed AX.25/KISS-over-TCP bridge for APRS clients on 433 (default) or 868 MHz. A daemon
socket consumer, never a radio owner: every frame goes out through the daemon in MANAGED mode.

| | |
|---|---|
| Components | `loraham-kiss-tnc` (main) · `loraham-kiss-serial` (optional socat PTY, needs `socat`) |
| Source / pin | `src/loraham-kiss-tnc` ← `makrohard/loraham-kiss-tnc` |
| Run | `./loraham-kiss-tnc --config <runtime>/config/files/<rid>/loraham_kiss_tnc.conf` (LHPC writes it before each start; it holds the radio values of kiss's [daemon panel](daemon.md#radio-parameters) but `MODE` and `FREQ`, which take effect at the next start) + the params below as flags (`--kiss-port`, `--bind`, `--kiss-host`, `--rx-freq`, `--tx-freq`, `--data-socket`, `--conf-socket`, `--rx-only`, `--verbose`, `--rflog`) |
| Endpoints | KISS over TCP `127.0.0.1:8001` on r1, + 133 per further radio (no auth — `--bind` is the only gate) · serial PTY `<runtime>/state/<rid>/loraham_kiss` (`socat PTY,link=… TCP:127.0.0.1:<port>`) |
| Resources | `tcp.port.<port>` exclusive · `loraham.daemon-socket.{radio:433}` / `{radio:868}` consumer (one per band it may run on) · `serial.loraham-kiss-<rid>` exclusive (PTY) |
| Depends on | `loraham-daemon`, `requires_daemon_tx = MANAGED` |
| Install channel | source only — `bash build.sh` |

## Contents

- [Settings](#settings)
- [Position (GPS)](#position-gps)
- [Notes](#notes)
- [Conflicts](#conflicts)

## Settings

| param | default | notes |
|---|---|---|
| `kiss_port` | `8001` on r1 | further radios: [ports per radio](../cli.md#stack); a high port SSH uses needs a [confirm](../firewall.md#open-ports) |
| `rx_freq` / `tx_freq` | 433: `433.775` / `433.775` · 868: `869.525` / `869.525` | the panel's `FREQ` sets both. LHPC defaults to 433.775 both ways; set RX 433.775 / TX 433.900 for the classic split if wanted. 868 uses the 869.4–869.65 MHz sub-band |
| `kiss_bind` | `127.0.0.1` | allow-list — a LAN CIDR or `0.0.0.0/0` exposes the listener (no auth) while `kiss_host` is empty; drives the managed firewall |
| `kiss_host` | empty | bind host (advanced); empty follows `kiss_bind`, a typed address wins over it |
| `data_socket` / `conf_socket` | `<runtime>/state/loraham/loraf-<rid>.sock` / `<runtime>/state/loraham/loraconf-<rid>.sock` | advanced; the instance's radio |
| `rx_only` | off | `lhpc config kiss@<rid> rx_only on` — the TNC never transmits; visible in its argv and read by `lhpc status` |
| `verbose` | off | |
| `rf_log` | on | RF log `logs/<rid>/rf-kiss.log`: RX frames with RSSI/SNR, TX frames after the daemon's result (`ok`, or `unconfirmed` when the confirmation was lost), the TNC2 text where the frame carries it. Switch semantics: [logs](../logs.md#rf-logs) |

Radio parameters (the LoRaHAM amateur profile, SF12/BW125): [daemon](daemon.md#radio-parameters).

## Position (GPS)

None — an APRS position belongs to the TNC's client ([graywolf](graywolf.md#position-gps)).

## Notes

- **One KISS client.** The TNC bridges one KISS/TCP client to the daemon at a time and waits for
  the next after a disconnect. Not a declared resource, so LHPC does not lock it.
- **One app stack per radio.** The daemon-socket consumer claim only records the dependency; the
  start gate's same-frequency rule refuses a second daemon client on the same radio ("… must be
  stopped first"); a client or a direct-radio stack (meshtastic, reticulum or meshcore on backend `spi`) on another radio of the band
  does not block, except meshcore on a HAT while this radio is on the SPI bus too: it needs that bus alone. A process no instance claims, or a daemon without `--id`, still blocks the whole band. Resource model: [architecture](../architecture.md#radios-bands-and-resource-claims).

## Conflicts

- `loraham-kiss-serial` and [graywolf](graywolf.md) cannot share the TNC — single client.
- Any other app stack on the same radio ([Notes](#notes)).
