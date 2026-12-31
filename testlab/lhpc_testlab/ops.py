"""Test-lab operations as free functions over a ControllerService (`svc`). testlab is
NOT part of lhpc — it composes the public service, it is not mixed into it. init is the
only env-key-only op; every other op requires the two-key latch AND that the service was
built with the lab provider active (svc._ext), so a process started before `testlab init`
never drives the real host while the UI claims simulation."""
from __future__ import annotations

import json
import os
import signal
import sys
import time

from lhpc.core import known_bands, reslock, runtime_fs
from lhpc.core.manifest import default_manifest_path
from lhpc.core.outcomes import Outcome
from lhpc.core.service_base import ActionResult, AdmissionRefused

from . import (
    active,
    data_path,
    env_enabled,
    manifest_overlay,
    marker_path,
    scenarios,
    state_dir,
    supervisor,
)

_CALLSIGN = "DL0LAB"
INJECT_PRESETS = ("aprs-position", "aprs-message", "meshcore-hello")


def _lab_built(svc) -> bool:
    return getattr(svc, "_ext", None) is not None


def is_active(svc) -> bool:
    return _lab_built(svc) and active(svc.paths)


def _refusal(svc) -> ActionResult:
    if not _lab_built(svc) and active(svc.paths):
        return ActionResult(False, "Test lab was initialized AFTER this process "
                                   "started — restart it (`lhpc-testlab web` / the CLI) "
                                   "so it picks up the lab root")
    return ActionResult(False, "Test lab is not active: it needs LHPC_TESTLAB=1 AND a "
                               "lab root (create one with `lhpc-testlab init`)")


# ---- init (env key only) -----------------------------------------------------------------


def init(svc) -> ActionResult:
    if not env_enabled():
        return ActionResult(False, "Refusing: LHPC_TESTLAB=1 is not set — the env key "
                                   "is the operator's explicit lab intent")
    root = svc.paths.runtime_root
    marker = marker_path(svc.paths)
    if root.exists() and any(root.iterdir()) and not marker.exists():
        return ActionResult(False, f"Refusing to convert {root}: it is neither empty "
                                   "nor a lab root (state/testlab/enabled is absent)")
    runtime_fs.ensure_dir(svc.paths, state_dir(svc.paths))
    runtime_fs.atomic_write(svc.paths, marker,
                            "LHPC test-lab root — simulated hardware\n", 0o600)
    boot = supervisor.ensure_boot_identity(svc.paths)
    scenarios.apply(svc.paths, scenarios.DEFAULT)
    return ActionResult(True, f"Lab root ready at {root} (scenario: healthy).",
                        details=[f"  simulated boot id: {boot}",
                                 f"  boot file: {supervisor.boot_file(svc.paths)}"],
                        next_commands=["lhpc-testlab reset"])


# ---- status / check ----------------------------------------------------------------------


def status(svc) -> ActionResult:
    if not is_active(svc):
        return _refusal(svc)
    flags = scenarios.effective_state(svc.paths)
    details = [f"  scenario: {flags['_name']}",
               f"  simulated boot: {supervisor.ensure_boot_identity(svc.paths)} "
               f"(uptime {supervisor.sim_uptime(svc.paths):.0f}s)",
               f"  fake gpsd: {'running' if _gpsd_pid(svc) else 'down'}",
               f"  radios: 433={flags['radio_433']} 868={flags['radio_868']}",
               f"  wifi: {flags['wifi']}  firewall receipt: {flags['fw_receipt']}"]
    tail = runtime_fs.tail(svc.paths, svc.paths.under("state", "testlab",
                                                        "events.log"), lines=6)
    if tail:
        details.append("  recent events:")
        details += [f"    {ln}" for ln in tail]
    return ActionResult(True, "Test lab is ACTIVE — all hardware is simulated.",
                        details=details)


def check(svc) -> ActionResult:
    """Honest health gate: ok requires the fakes (gpsd, the APRS-IS sink) alive AND every
    INSTALLED stack ready.
    An uninstalled stack is reported as 'not installed' (not a failure); an installed
    stack with an unmet requirement is a PROBLEM that fails the check — a reported
    missing requirement must never coexist with 'passed'."""
    if not is_active(svc):
        return _refusal(svc)
    problems: list[str] = []
    data = {"gpsd": bool(_gpsd_pid(svc)), "aprs_sink": bool(_aprs_sink_pid(svc)),
            "not_installed": [], "not_ready": []}
    details = [f"  scenario: {scenarios.effective_state(svc.paths)['_name']}"]
    if not data["gpsd"]:
        problems.append("fake gpsd is not running (run `lhpc-testlab fakes`)")
    if not data["aprs_sink"]:          # graywolf's forced iGate needs it
        problems.append("fake APRS-IS sink is not running (run `lhpc-testlab fakes`)")
    no_overlay = _no_overlay(svc)
    if no_overlay:
        problems.append(_NO_OVERLAY)
    for s in () if no_overlay else svc.stacks():
        installed = svc.is_installed(s.id)
        if not installed:
            details.append(f"  {s.id}: not installed")
            data["not_installed"].append(s.id)
            continue
        gates: list[str] = []
        for comp in s.components:
            if not comp.run_argv:
                continue
            try:
                missing = svc.start_blocking_requirements(comp)
            except Exception as exc:
                missing = [f"gate error: {exc}"]
            gates += [f"{comp.id}: {m}" for m in missing]
        details.append(f"  {s.id}: " + ("ready" if not gates
                                        else "NOT READY — " + "; ".join(gates)[:180]))
        if gates:
            problems.append(f"{s.id} not ready: {gates[0]}")
            data["not_ready"].append(s.id)
    ok = not problems
    return ActionResult(ok, "Lab check passed." if ok else
                        f"Lab check found {len(problems)} problem(s).",
                        details=details + [f"  PROBLEM: {p}" for p in problems], data=data)


# ---- reset / scenario / inject -----------------------------------------------------------


def _seed_node_identities(svc) -> tuple[list[str], ActionResult | None]:
    """Save a lab value into each unlicensed identity field (`node_short` gets a short one),
    keyed by the product's own `_identity_bundle_key`, in EVERY instance's own settings (K6: an identity is the
    instance's; `instances.saved_insts`). Returns ("<stack>.<key>" names,
    the failed save result or None) — a failed save fails the reset, never a silent skip."""
    from lhpc.core import instances
    seeded: list[str] = []
    for st in svc.stacks():
        values = {svc._identity_bundle_key(st.id, rec):
                  ("LAB" if rec["validator"] == "node_short" else "LHPC Lab")
                  for rec in svc._identity_fields(st.id) if rec["enforce"] != "licensed"}
        if not values:
            continue
        for inst in instances.saved_insts(svc, st.id):
            res = svc.save_config_bundle(st.id, values=values, inst=inst)
            if not res.ok:
                return seeded, res
        seeded += [f"{st.id}.{k}" for k in values]
    return seeded, None


# A lab's own daemon sockets are in its root (the manifest's LORAHAM_SOCKET_DIR). LHPC reads the HOST's
# /run/loraham first, so a systemd daemon's loraconf-<rid>.sock there would answer for every lab root's radio.
RADIO_SOCKET_DIRS = ("/run/loraham",)


def _foreign_live_sockets() -> list:
    """The radio CONF sockets a daemon may serve right now: every one is a daemon of this host,
    none of this lab's. Only a socket proven stale is left out: the file is gone, or nobody listens (the connect is
    refused). Any other answer (no permission, a full backlog's timeout) cannot rule out a live daemon: it is named, with
    the error."""
    import glob
    import socket
    out = []
    for d in RADIO_SOCKET_DIRS:
        for p in sorted(glob.glob(os.path.join(d, "loraconf-r*.sock"))):
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(0.5)
            try:
                s.connect(p)
                out.append(p)
            except (FileNotFoundError, ConnectionRefusedError):
                pass                                   # proven stale
            except OSError as exc:
                out.append(f"{p} (unprobed: {type(exc).__name__})")
            finally:
                s.close()
    return out


_NO_OVERLAY = "no manifest overlay (run `lhpc-testlab reset`)"


def _no_overlay(svc) -> bool:
    """No manifest overlay yet: the lab's provider points at its (absent) path, so a manifest load fails closed."""
    return not manifest_overlay.overlay_path(svc.paths).exists()


def reset(svc) -> ActionResult:
    if not is_active(svc):
        return _refusal(svc)
    try:
        return _reset(svc)
    finally:
        # on EVERY return or exception the svc is back on the fail-closed overlay path: a caller that keeps it after a
        # failed reset reaches no manifest (after a passed one this re-selects the same overlay = one reload)
        svc.use_manifest(manifest_overlay.overlay_path(svc.paths))


def _reset(svc) -> ActionResult:
    from lhpc.core.config import save_install_config, save_operator_config
    if _no_overlay(svc):
        # the first reset: its stop sweep and pre-overlay steps need a stack list, and they start no
        # manifest-controlled stack; the packaged manifest is selected only for this run (reset's finally ends it)
        svc.use_manifest(default_manifest_path())
    details: list[str] = []
    # Stop anything still running so the baseline is genuinely clean — a lab reset should not
    # leave a stack from the previous run alive (or holding a band). _operator=False: a reset is
    # NOT an operator stop, so it must not leave a stop-intent tombstone that pins the stack
    # "stay stopped" past the reset. Fail CLOSED — do not erase runtime state over a stack we
    # could not stop (a half-stopped box is not a clean baseline).
    stopped, stop_failed, manual = 0, [], []
    for s in svc.stacks():
        try:
            if svc.stack_running(s.id):
                res = svc.stop(s.id, apply=True, _operator=False)
                if res.ok:
                    stopped += 1
                else:
                    stop_failed.append(s.id)
                    # what the stop left to an operator (MANUAL_REQUIRED), each with its own reason: e.g. a matching
                    # process this root never started (the lab's procfs is the host's), a system service, an
                    # interactive dependent, a node member, a process left after its stop
                    manual += [f"{c.component}: {c.summary}" for c in getattr(res, "results", ())
                                if c.outcome is Outcome.MANUAL_REQUIRED]
        except Exception as exc:
            stop_failed.append(f"{s.id} ({exc})")
    if stop_failed:
        details.append(f"  stop failed: {', '.join(stop_failed)}")
    elif stopped:
        details.append(f"  stopped {stopped} running stack(s)")
    # W389 (2), before anything of this root is cleared. Checked on a failed stop too: a foreign daemon on the shared
    # sockets reads as this root's running stack, which this root then cannot stop.
    foreign = _foreign_live_sockets()
    if foreign and stop_failed:
        return ActionResult(False, f"Reset refused — could not stop: {', '.join(stop_failed)}, and a daemon still serves "
                            + ", ".join(foreign) + " on this host; stop it first.",
                            details=[*details, *(f"  live socket: {p}" for p in foreign)])
    if foreign:
        return ActionResult(False, "Reset refused — another daemon serves " + ", ".join(foreign)
                            + ": LHPC reads these sockets of this host before the lab's own; stop it first.",
                            details=[*details, *(f"  live foreign socket: {p}" for p in foreign)])
    if stop_failed and manual:
        return ActionResult(False, f"Reset aborted — could not stop: {', '.join(stop_failed)}: manual intervention "
                            "required (" + "; ".join(manual) + ").", details=details)
    if stop_failed:
        return ActionResult(False, f"Reset aborted — could not stop: {', '.join(stop_failed)}.", details=details)
    _clear_runtime_state(svc)                      # clean baseline (no surviving state/config)
    boot = svc.bootstrap(apply=True)
    details.append(f"  bootstrap: {'ok' if boot.ok else boot.summary}")
    if not boot.ok:
        return ActionResult(False, "Reset failed at bootstrap.",
                            details=details + boot.details)
    hw = svc.set_hardware_setup("loraham")
    details.append(f"  hardware: {'loraham' if hw.ok else hw.summary}")
    if not hw.ok:
        return ActionResult(False, "Reset failed configuring the radio hardware.",
                            details=details + hw.details[:6])
    try:
        save_operator_config(svc.paths, _CALLSIGN)
    except Exception as exc:
        return ActionResult(False, f"Reset failed saving the callsign ({exc}).",
                            details=details)
    svc._invalidate_config()
    details.append(f"  callsign: {_CALLSIGN}")
    # Node identities NEVER inherit the callsign (identity rule): a start without
    # them is refused. Seed every node field the product enforces, asked from the product
    # itself, so a lane can start any stack and a new identity field seeds itself.
    seeded, failed = _seed_node_identities(svc)
    if failed is not None:
        return ActionResult(False, f"Reset failed seeding a node identity ({failed.summary}).",
                            details=details + failed.details[:6])
    if seeded:
        details.append("  node identities: " + ", ".join(seeded))
    # SAFETY (UI default only): seed graywolf's stored config to the local APRS-IS sink so the
    # UI reads 127.0.0.1. The HARD guarantee is the manifest-overlay swap below, which renders
    # graywolf-provision.py with a LITERAL --igate-server 127.0.0.1 regardless of this config.
    try:
        svc.save_stack_config("graywolf", {"igate_server": "127.0.0.1", "igate_port": "14580"})
        details.append("  graywolf igate default -> local sink (127.0.0.1:14580)")
    except Exception as exc:                        # non-fatal: enforcement is the overlay
        details.append(f"  graywolf igate default: not seeded ({exc})")
    supervisor.ensure_boot_identity(svc.paths)
    scenarios.apply(svc.paths, scenarios.DEFAULT)
    details.append("  scenario: healthy")
    _respawn_gpsd(svc, details)
    _prepare_pyshims(svc, details)
    _prepare_aprs_sink(svc, details)
    try:
        commits = _materialize_sources(svc)
        details.append(f"  fake sources: {', '.join(sorted(commits))}")
    except Exception as exc:
        return ActionResult(False, f"Reset failed materializing fake sources ({exc}).",
                            details=details)
    # SAFETY (fail closed): the overlay is checked on its parsed tree before it is written; a miss (manifest drift)
    # aborts with no overlay left, so no lab process loads a manifest whose swaps did not land.
    try:
        overlay = manifest_overlay.generate(svc.paths, commits)
    except manifest_overlay.OverlayCheckFailed as exc:
        return ActionResult(False, "Reset aborted — the manifest overlay failed its check (manifest drift?); no "
                            "overlay was left.", details=[*details, *(f"  overlay check: {row}" for row in exc.rows)])
    details.append("  overlay CHECKED (parsed tree): declared swaps landed (graywolf iGate -> sink values, meshtastic "
                   "base + module -> sim), fake sources, no daemon binary")
    save_install_config(
        svc.paths,
        adopt_search_root=str(svc.paths.under("state", "testlab", "adopt")))
    svc._invalidate_config()
    svc.use_manifest(overlay)
    inst = svc.install("daemon", apply=True, source="pinned")
    details.append(f"  install daemon (fake): {'ok' if inst.ok else inst.summary}")
    if not inst.ok:
        return ActionResult(False, "Reset failed installing the fake daemon.",
                            details=details + inst.details[:8])
    failure = _install_binary_stacks(svc, details)
    if failure:
        return ActionResult(False, f"Reset failed installing a binary stack: {failure}",
                            details=details)
    scenarios.log_event(svc.paths, "reset")
    return ActionResult(True, "Test lab reset to the healthy baseline.", details=details,
                        next_commands=["lhpc-testlab status", "lhpc status"])


def scenario(svc, name: str) -> ActionResult:
    if not is_active(svc):
        return _refusal(svc)
    if name not in scenarios.SCENARIOS:
        return ActionResult(False, f"Unknown scenario {name!r} — one of: "
                                   f"{', '.join(sorted(scenarios.SCENARIOS))}")
    scenarios.apply(svc.paths, name)
    return ActionResult(True, f"Scenario is now '{name}' (fakes pick it up within a "
                              "second).")


def inject(svc, band: str, preset: str) -> ActionResult:
    if not is_active(svc):
        return _refusal(svc)
    if not known_bands.is_known(band):
        return ActionResult(False, f"Band must be {' or '.join(known_bands.ALL)}")
    if preset not in INJECT_PRESETS:
        return ActionResult(False, f"Unknown preset {preset!r} — one of: "
                                   f"{', '.join(INJECT_PRESETS)}")
    qdir = svc.paths.under("state", "testlab", "rx-queue", band)
    runtime_fs.ensure_dir(svc.paths, qdir)
    stamp = f"{time.monotonic_ns():020d}"
    runtime_fs.atomic_write(svc.paths, qdir / f"{stamp}.json",
                            json.dumps({"preset": preset}), 0o600)
    scenarios.log_event(svc.paths, f"inject {preset} -> band {band}")
    return ActionResult(True, f"Queued '{preset}' for band {band}.")


def power(svc, kind: str) -> int:
    """Faithful simulated reboot/poweroff (hidden helper `lhpc-testlab _power`). A reboot is a
    power cut and a boot: every owned process group still proven by its record is KILLED (the
    records stay, as a power cut leaves them — no operator-stop tombstone), the boot id advances,
    and the PRODUCTION boot restore runs (`boot_restore_run`; its journal is
    `state/boot-restore.json`). poweroff stops running stacks without the tombstone, advances the
    boot id and leaves them down."""
    if not is_active(svc):
        return 1
    if _no_overlay(svc):
        print(f"lhpc-testlab _power: {_NO_OVERLAY}", file=sys.stderr)
        return 1
    if kind == "reboot":
        killed, errors = _kill_owned_groups(svc)
        if errors:
            # A power cut ends every process; one this run cannot prove ended would run on into
            # the next boot. The boot id stays, so nothing reads the old processes as gone.
            for e in errors:
                print(f"lhpc-testlab _power: {e}", file=sys.stderr)
            scenarios.log_event(svc.paths, f"simulated {kind} refused: {len(errors)} owned "
                                "group(s) not proven gone; boot id kept")
            return 1
        supervisor.advance_boot(svc.paths, reason=f"simulated {kind}")
        _respawn_gpsd(svc, [])
        # The driver's one host-file gate reads $HOME/.config/systemd/user for an enabled, canonical
        # lhpc-web.service. The lab's console is not a user unit (it is up by construction), so
        # that gate alone is answered here; every other gate and step is the production driver's.
        svc._web_integration_proven = lambda: (True, "")
        _wait_for_admission(svc)
        res = svc.boot_restore_run()
        scenarios.log_event(svc.paths, f"simulated {kind}: killed {killed} owned process "
                            f"group(s); {res.summary} (host untouched)")
        return 0
    running = []
    for s in svc.stacks():
        try:
            if svc.stack_running(s.id):
                running.append(s.id)
        except Exception:
            pass
    # Terminate WITHOUT the operator-stop tombstone (_operator=False) — a power-off is not
    # an explicit stop, so it must not mark the stack "stay stopped".
    for sid in running:
        try:
            svc.stop(sid, apply=True, _operator=False)
        except Exception:
            pass
    supervisor.advance_boot(svc.paths, reason=f"simulated {kind}")
    _respawn_gpsd(svc, [])
    scenarios.log_event(svc.paths, f"simulated {kind}: stopped {len(running)}, "
                        "restored 0 (host untouched)")
    return 0


def _wait_for_admission(svc, timeout: float = 30.0) -> None:
    """On a box the boot-restore unit runs after every process of the old boot is gone; here the
    console request that triggered the reboot may still hold its task admission for a moment.
    Wait (bounded) until admission can be taken; past the bound the driver reports the busy
    admission itself."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with svc._admission_guard("boot-restore", "controller"):
                return
        except (reslock.ResourceBusy, AdmissionRefused):
            time.sleep(0.5)


def _kill_owned_groups(svc) -> tuple[int, list[str]]:
    """What a power cut does to the stacks: SIGKILL every owned process group whose record still
    proves it (`verify_owned`: this boot, start time, session leader — a reused pid is never
    signalled), then wait for proven cessation of the WHOLE group (`_group_ceased`), not only its
    leader. The records stay: boot restore reads them. Returns (groups killed, errors): every
    inventory problem, record that is neither provable nor provably gone, failed signal, and
    group not proven gone in time is one error."""
    life = svc._lifecycle()
    valid, issues, dir_state = life.owned_inventory()
    errors = [] if dir_state in ("ok", "missing") else [f"owned inventory is {dir_state}"]
    errors += [f"owned record {i.get('name')}: {i.get('reason')}" for i in issues]
    killed = []
    for rec in valid:
        ok, why = life.verify_owned(rec)
        if not ok:
            # Not signalled: the record no longer proves its leader. Its group must still be
            # proven gone by the recorded PGID — a dead leader can leave a running descendant.
            gone, gwhy = _group_ceased(rec["pgid"])
            if not (life._original_ceased(rec) and gone):
                errors.append(f"pgid {rec.get('pgid')}: not signalled ({why}) and not proven "
                              "gone" + (f" ({gwhy})" if gwhy else ""))
            continue
        try:
            os.killpg(rec["pgid"], signal.SIGKILL)
        except ProcessLookupError:
            pass                                       # gone since the check: proven below
        except OSError as exc:
            errors.append(f"pgid {rec['pgid']}: SIGKILL failed ({exc})")
            continue
        killed.append(rec)
    deadline = time.monotonic() + life.STOP_WAIT_S
    for rec in killed:
        while not (res := _group_ceased(rec["pgid"]))[0] and time.monotonic() < deadline:
            time.sleep(life.STOP_POLL_S)
        if not res[0]:
            errors.append(f"pgid {rec['pgid']}: not proven gone after SIGKILL ({res[1]})")
    return len(killed), errors


def _group_ceased(pgid: int) -> tuple[bool, str]:
    """(True, "") only when no process of group `pgid` runs: `killpg(pgid, 0)` says ESRCH, or
    every member /proc lists is a zombie (an unreaped leader keeps the group signalable). An
    unreadable /proc entry is no proof."""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return True, ""
    except OSError as exc:
        return False, f"liveness probe failed: {exc}"
    try:
        pids = [n for n in os.listdir("/proc") if n.isdigit()]
    except OSError as exc:
        return False, f"/proc unreadable: {exc}"
    live = []
    for n in pids:
        try:
            with open(f"/proc/{n}/stat") as fh:
                data = fh.read()
        except FileNotFoundError:
            continue
        except OSError as exc:
            return False, f"/proc/{n}/stat unreadable: {exc}"
        fields = data[data.rfind(")") + 2:].split()      # state ppid pgrp ...
        if len(fields) > 2 and fields[2] == str(pgid) and fields[0] not in ("Z", "X", "x"):
            live.append(int(n))
    return (not live), (f"pid(s) {live} still running" if live else "")


def _clear_runtime_state(svc) -> None:
    """Wipe accumulated lab + network runtime state so reset is a CLEAN baseline —
    simulated NM profiles, unit states, TX/RX logs, and any lhpc network markers do not
    survive a reset."""
    import shutil
    p = svc.paths
    for rel in (("state", "testlab", "nm.json"), ("state", "testlab", "units.json"),
                ("state", "testlab", "tx.jsonl"), ("state", "testlab", "events.log"),
                ("state", "testlab", "commands.log"),
                # populate marker + progress + per-run gate: reset is a clean baseline, so a
                # subsequent start re-populates instead of being suppressed by a stale marker.
                ("state", "testlab", "populated"), ("state", "testlab", "populate.json"),
                ("state", "testlab", "populate-run"),
                ("state", "network-pending.json"), ("state", "network-outcome.json"),
                ("state", "network-retry.json"), ("state", "network-preferred.json"),
                ("state", "network-ap-unfinished"),
                ("state", "network-look.json"), ("state", "network-asked.json"), ("state", "network-ap-off"),
                # the hardware list: the hardware setup below keeps an existing one, so a test that removed a radio
                # (test_hardware_remove) would leave the next tests a one-radio lab; dropped, the setup writes the baseline
                ("config", "radios.toml"),
                # the legacy unchecked overlay name: never loaded, removed once a reset's stop sweep passed
                ("state", "testlab", "manifest.toml")):
        try:
            p.under(*rel).unlink()
        except OSError:
            pass
    try:
        shutil.rmtree(p.under("state", "testlab", "rx-queue"))
    except OSError:
        pass
    # stop-intent tombstones: a reset must not leave a stack pinned "stay stopped" from a prior
    # run (they survive otherwise and suppress boot-restore / the next start).
    try:
        shutil.rmtree(p.under("state", "stop-intent"))
    except OSError:
        pass
    # Per-stack configs (config/stacks/*.toml, incl. band-suffixed <id>@<band>.toml): a reset
    # must not leave the previous run's kiss.toml/graywolf.toml etc. behind, or the "clean
    # baseline" quietly carries stale params. reset re-seeds the ones it needs afterwards.
    try:
        for f in p.under("config", "stacks").glob("*.toml"):
            try:
                f.unlink()
            except OSError:
                pass
    except OSError:
        pass


# ---- fake-process + staging plumbing -----------------------------------------------------


def _testlab_entry() -> list:
    return [sys.executable, "-m", "lhpc_testlab"]


def _fake_pid(paths, path, needle: str) -> int:
    """The pid a fake's pid file names, if that process is alive AND is the fake (`needle`: a
    part of its spawn argv), else 0."""
    try:
        pid = int(runtime_fs.read_text_regular(paths, path, max_bytes=32).strip())
    except (OSError, ValueError):
        return 0
    return pid if supervisor.pid_alive(pid, needle) else 0


def _gpsd_pid(svc) -> int:
    from . import gpsd
    return _fake_pid(svc.paths, gpsd.pid_path(svc.paths), "lhpc_testlab _gpsd")


def _aprs_sink_pid(svc) -> int:
    return _fake_pid(svc.paths, _aprs_sink_pid_path(svc.paths), "aprs_sink.py")


def _aprs_sink_pid_path(paths):
    return paths.under("state", "testlab", "aprs-sink.pid")


def _fake_env(paths) -> dict:
    """A fake's environment: this lab root named in it, so a stop can tell this root's fake from another root's."""
    return {**os.environ, "LHPC_RUNTIME_ROOT": str(paths.runtime_root)}


def _of_root(pid: int, paths) -> bool:
    """`pid` was spawned for this lab root (its environment names the root, _fake_env)."""
    try:
        with open(f"/proc/{pid}/environ", "rb") as fh:
            env = fh.read().split(b"\0")
    except OSError:
        return False
    return any(f"LHPC_RUNTIME_ROOT={r}".encode() in env for r in (paths.runtime_root, os.path.realpath(paths.runtime_root)))


def _group_members(pgids, paths) -> list:
    """The live (not zombie) processes of the process groups `pgids` whose environment names this lab root: a recycled
    group id, or another root's process in the group, is never one of them."""
    out = []
    for p in filter(str.isdigit, os.listdir("/proc")):
        try:
            with open(f"/proc/{p}/stat") as fh:
                fields = fh.read().rsplit(")", 1)[1].split()       # state, ppid, pgrp, ...
        except (OSError, IndexError):
            continue
        if fields[0] not in ("Z", "X") and int(fields[2]) in pgids and _of_root(int(p), paths):
            out.append(int(p))
    return out


def stop_fakes(paths, grace_s: float = 5.0) -> list:
    """Stop the fakes the lab root `paths` spawned (the fake gpsd, the APRS-IS sink), W389: each one its pid file names
    while that pid is still the fake (its argv) AND this root's (its environment, _of_root: a stale pid file never
    reaches another root's fake), with every member of its process group (it was spawned as the leader of a new one)
    that is this root's (_group_members, read before each signal: no group signal reaches a recycled group id).
    SIGTERM, a grace of `grace_s` while any member lives (not only the leader), then SIGKILL to each one left. Returns
    the pids of the fakes it stopped."""
    import contextlib

    from . import gpsd
    pgids = [p for p, needle in ((_fake_pid(paths, gpsd.pid_path(paths), "lhpc_testlab _gpsd"), "lhpc_testlab _gpsd"),
                                 (_fake_pid(paths, _aprs_sink_pid_path(paths), "aprs_sink.py"), "aprs_sink.py"))
             if p and _of_root(p, paths)]
    import select
    for sig in (signal.SIGTERM, signal.SIGKILL):
        fds = []
        for pid in _group_members(pgids, paths):
            with contextlib.suppress(OSError):
                fds.append(os.pidfd_open(pid))         # names this process, never a pid reused after the scan
                signal.pidfd_send_signal(fds[-1], sig)
        deadline = time.monotonic() + grace_s
        try:
            while fds and (left := deadline - time.monotonic()) > 0:
                for fd in select.select(fds, [], [], left)[0]:       # readable once that member has exited
                    fds.remove(fd)
                    os.close(fd)
        finally:
            for fd in fds:
                os.close(fd)
    return pgids


def _respawn_gpsd(svc, details: list) -> bool:
    """Restart the fake gpsd; returns whether the spawn worked."""
    from . import gpsd
    old = _gpsd_pid(svc)
    if old:
        try:
            os.kill(old, signal.SIGTERM)
        except OSError:
            pass
    pid = svc._lifecycle()._spawn([*_testlab_entry(), "_gpsd"],
                                  svc.paths.under("logs", "testlab-gpsd.log"), env=_fake_env(svc.paths))
    try:
        runtime_fs.atomic_write(svc.paths, gpsd.pid_path(svc.paths),
                                f"{pid or 0}\n", 0o600)
    except Exception:
        pass
    details.append(f"  fake gpsd: {'respawned' if pid else 'SPAWN FAILED'}")
    return bool(pid)



def start_fakes(svc) -> ActionResult:
    """Start the fake gpsd and the APRS-IS sink if they are down: a Codespace start ends
    them (a prebuild keeps files, never processes) while the built stacks stay. Down-only,
    so a re-attach never restarts a fake under its clients. The prebuild does not know the
    Codespace's name either: meshtasticd's yaml gets it here."""
    if not is_active(svc):
        return _refusal(svc)
    details: list[str] = []
    _stage_meshtasticd_yaml(svc, details)
    ok = True
    if _gpsd_pid(svc):
        details.append("  fake gpsd: running")
    else:
        ok = _respawn_gpsd(svc, details)
    if _aprs_sink_pid(svc):
        details.append("  aprs-is sink: running")
    else:
        ok = _prepare_aprs_sink(svc, details) and ok      # the sink starts even when gpsd failed
    if not ok:
        return ActionResult(False, "A lab fake did not start.", details=details)
    return ActionResult(True, "Lab fakes checked.", details=details)


def _prepare_pyshims(svc, details: list) -> None:
    import shutil
    dest = svc.paths.under("state", "testlab", "pyshims")
    try:
        shutil.copytree(data_path("pyshims"), dest, dirs_exist_ok=True)
        details.append("  rns radio shims: staged (spidev/gpiod fakes)")
    except OSError as exc:
        details.append(f"  rns radio shims: staging failed ({exc})")
    _stage_meshtasticd_yaml(svc, details)


def codespace_host(port: int) -> str:
    """The forwarded host name of `port` in this Codespace; "" outside one."""
    name = os.environ.get("CODESPACE_NAME", "")
    domain = os.environ.get("GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN", "app.github.dev")
    return f"{name}-{port}.{domain}" if name else ""


def _stage_meshtasticd_yaml(svc, details: list) -> None:
    """The sim-radio yaml under the runtime root, where the overlay's config_file base points (the manifest validator
    accepts only {runtime}/... paths). meshtasticd refuses a page whose host name it does not know, so in a Codespace the
    file names the forwarded one of :9080, the bridge to its page (start.sh)."""
    host = codespace_host(9080)
    try:
        text = data_path("meshtasticd-sim.yaml").read_text()
        if host:
            text = text.replace("\nWebserver:\n", f"\nWebserver:\n  Hostname: {host}\n")
        runtime_fs.ensure_dir(svc.paths, svc.paths.under("state", "testlab"))
        runtime_fs.atomic_write(svc.paths, svc.paths.under("state", "testlab", "meshtasticd-sim.yaml"), text, 0o644)
    except OSError as exc:
        details.append(f"  meshtastic sim yaml: staging failed ({exc})")


def _prepare_aprs_sink(svc, details: list) -> bool:
    """Start the local APRS-IS sink on 127.0.0.1:14580 — Graywolf's iGate is forced to it by
    the manifest overlay, so the lab never reaches the live APRS network. Returns whether the
    spawn worked."""
    pid = svc._lifecycle()._spawn(
        [sys.executable, str(data_path("aprs_sink.py")), str(_aprs_sink_pid_path(svc.paths))],
        svc.paths.under("logs", "testlab-aprs-sink.log"), env=_fake_env(svc.paths))
    details.append(f"  aprs-is sink: {'up' if pid else 'SPAWN FAILED'} "
                   "(graywolf stays off the live network)")
    return bool(pid)


# Headless stacks that `populate` installs+builds so every non-desktop-GUI stack is
# startable out of the box. meshcom & meshtastic are included: where our binaries cover the
# host, reset already binary-installed them (populate then skips; it prefers the binary
# itself too); elsewhere populate SOURCE-builds them. voice runs headless under Xvfb (and reticulum's sideband component).
# Interactive/desktop pieces (nomadnet, lxmd TUIs) are intentionally excluded.
_POPULATE_STACKS = ("kiss", "graywolf", "meshcore", "reticulum",
                    "voice", "meshcom", "meshtastic")


def populate_marker_path(paths):
    """The completion marker whose presence stops start.sh relaunching populate."""
    return paths.under("state", "testlab", "populated")


def populate_progress_path(paths):
    """Populate progress — the set of stacks already brought up ({ready:[...]})."""
    return paths.under("state", "testlab", "populate.json")



def _populate_state(svc) -> dict:
    try:
        return json.loads(populate_progress_path(svc.paths).read_text())
    except (OSError, ValueError):
        return {"ready": []}


def populate(svc) -> ActionResult:
    """Install + build the remaining headless stacks so they are STARTABLE out of the box,
    preferring OUR binary channel (lhpc-binaries) wherever a stack has one — no big builds
    — and source otherwise. The lab image bake runs it once (oncreate.sh in lab.Dockerfile);
    the devcontainer's start.sh then RE-RUNS it detached, after the web console is up,
    until the `populated` marker lands — so first paint is instant, stacks light up as each
    finishes, and a build that failed on an earlier pass self-heals. Does NOT auto-start
    them (bands would collide).

    The ready set is tracked in state/testlab/populate.json ({ready}) and a stack counts
    READY only when it is installed AND (binary, or source-built) — so a build failure is
    retried, not silently marked done. The `populated` completion marker (which stops the
    relaunch) is written ONLY when every present stack is ready: a durable failure leaves NO
    marker, so start.sh re-runs populate on the next boot and the stack self-heals once its
    cause is fixed (per-invocation retries are bounded by provision.sh's loop, and start.sh
    re-runs it at most once per container start). `reset` clears both, so a fresh baseline
    re-populates."""
    if not is_active(svc):
        return _refusal(svc)
    if _no_overlay(svc):
        return ActionResult(False, "No manifest overlay (run `lhpc-testlab reset`).")
    st = _populate_state(svc)
    ready = set(st.get("ready", []))
    details: list[str] = []
    present = [s for s in _POPULATE_STACKS if svc.stack(s) is not None]
    for sid in present:
        if sid in ready:
            continue
        try:
            try:
                use_bin = bool(svc.binary_available(sid)[0])
            except Exception:
                use_bin = False
            if not svc.is_installed(sid):
                r = (svc.install(sid, apply=True, source=svc.BINARY_CHANNEL) if use_bin
                     else svc.install(sid, apply=True))
                if not r.ok:
                    details.append(f"  {sid}: install failed ({r.summary})")
                    continue
            # Build ONLY source installs — lhpc refuses to build a binary-installed stack
            # (no source tree), so a build call there is a guaranteed misleading failure.
            if not use_bin:
                b = svc.build(sid, apply=True)
                if not b.ok:
                    details.append(f"  {sid}: build failed ({b.summary})")
                    continue
            if svc.is_installed(sid):
                ready.add(sid)
                details.append(f"  {sid}: ready ({'binary' if use_bin else 'source'})")
        except Exception as exc:
            details.append(f"  {sid}: error ({exc})")
    st["ready"] = sorted(ready)
    runtime_fs.atomic_write(svc.paths, populate_progress_path(svc.paths),
                            json.dumps(st), 0o600)
    # Write the completion marker ONLY when every present stack is ready. A durable failure
    # deliberately leaves NO marker so the next boot's start.sh re-runs populate (cross-boot
    # self-heal). Per-pass looping is bounded by provision.sh, not by giving up here — that
    # is what let a prebuilt-but-incomplete image bake a "done" marker and never heal.
    all_ready = ready.issuperset(present)
    if all_ready:
        runtime_fs.atomic_write(svc.paths, populate_marker_path(svc.paths), "ok", 0o600)
        details.append("  DONE")
        summary = "Populate complete — every present stack installed & startable."
    else:
        missing = [s for s in present if s not in ready]
        details.append(f"  incomplete (not yet ready: {', '.join(missing)}) — retries next pass")
        summary = f"Populate INCOMPLETE — not yet startable: {', '.join(missing)}."
    scenarios.log_event(svc.paths, "populate headless stacks")
    return ActionResult(True, summary, details=details)


def _install_binary_stacks(svc, details: list) -> str:
    """Pull meshcom and meshtastic from OUR binaries (lhpc-binaries) via the production binary
    channel where it covers this host's target — the real qemu-system-xtensa and meshtasticd, no
    compile (aarch64 and x86_64). Where the channel is unavailable the stack is simply
    left uninstalled with the channel's own reason (its acceptance leg then skips). The lane reads
    them from the binary mirror (LHPC_BINARY_MIRROR, filled before the lanes; no live fetch in a
    lane), and the product retries a transfer failure itself, so an install that fails is returned
    as the reset's failure at once instead of surfacing later as an unrelated start failure."""
    for sid in ("meshcom", "meshtastic"):
        try:
            avail, why = svc.binary_available(sid)
        except Exception as exc:
            avail, why = False, f"its check failed: {exc}"
        if not avail:
            details.append(f"  {sid}: binary channel unavailable ({why}) — skipped")
            continue
        try:
            r = svc.install(sid, apply=True, source=svc.BINARY_CHANNEL)
        except Exception as exc:
            return f"install {sid} (binary): error ({exc})"
        details.append(f"  install {sid} (binary): {'ok' if r.ok else r.summary}")
        if not r.ok:
            details.extend(r.details[:8])          # why, as the daemon install's failure shows it
            return f"install {sid} (binary): {r.summary}"
    return ""

def _materialize_sources(svc) -> dict:
    import shutil
    adopt = svc.paths.under("state", "testlab", "adopt")
    runtime_fs.ensure_dir(svc.paths, adopt)
    env = dict(os.environ, GIT_AUTHOR_NAME="testlab", GIT_CONFIG_GLOBAL="/dev/null",
               GIT_AUTHOR_EMAIL="lab@lhpc", GIT_COMMITTER_NAME="testlab",
               GIT_COMMITTER_EMAIL="lab@lhpc")
    commits: dict = {}
    for name in ("loraham-daemon-fake", "radiolib-fake"):
        dest = adopt / name

        def git(*args, _d=dest):
            r = svc._system.runner.run(["git", "-C", str(_d), *args], 30.0, env=env)
            if getattr(r, "returncode", 1) != 0:
                raise RuntimeError(f"git {' '.join(args)}: "
                                   f"{getattr(r, 'stderr', '')[:200]}")
            return (getattr(r, "stdout", "") or "").strip()
        if not (dest / ".git").exists():
            shutil.copytree(data_path(name), dest, dirs_exist_ok=True)
            for sub in dest.rglob("*"):
                if sub.is_file() and (sub.name == sub.parent.name
                                      or sub.suffix == ".sh"):
                    sub.chmod(0o755)
            git("init", "-q")
            git("add", "-A")
            git("commit", "-q", "-m", "testlab fake source")
        commits[name] = git("rev-parse", "HEAD")
    return commits
