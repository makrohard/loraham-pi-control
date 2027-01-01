"""Helpers for the release lane, importable as `lhpc_testlab.release` — no path hacks, and
no importing a sibling test module (the suite's rule 7).

They drive the REAL `lhpc` executable and read LHPC's own predicates. Nothing here decides what
"correct" means; that is in the test cases, next to the evidence they assert.
"""
from __future__ import annotations

import contextlib
import errno
import gzip
import http.client
import json
import os
import pathlib
import re
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import warnings
import zlib
from pathlib import Path

import pytest

from lhpc.core import build_regression as br
from lhpc.core import commands
from lhpc.core.assets import asset_path
from lhpc_testlab import data_path
from lhpc_testlab.testing import named, run_lhpc
from lhpc_testlab.testing import running as running_instances
from lhpc_testlab.transfer_line import external_unavailable

REQUIRED_CASES_FILE = "required-release-cases.json"

# The lab box's well-known ports, named once for every lane (what each stack serves when up).
KISS_TCP = 8001
GRAYWOLF_UI = 8080
MESHCORE_COMPANION = 5000
MESHCORE_WEBUI = 8788
MESHCHAT_UI = 8790
RNS_CLIENT_ACCESS = 4242                     # the Reticulum node's port for another node or client
REPEATER_DASHBOARD = 8000
MESHCOM_UI = 18083
MESHTASTIC_API = 4403
MESHTASTIC_WEB = 9443                        # meshtasticd's own web server: HTTPS, self-signed
MESHTASTIC_BRIDGE = 24380                    # the daemon bridge meshtasticd's transparent radio connects to

STACK_REGRESSION_PHASES = ("install", "build", "start", "readiness")
_STACK_ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]*")


def stack_regression(stack: str, phase: str) -> str:
    r"""The one-line marker that makes a failure MACHINE-ATTRIBUTABLE to a single stack.

    It goes FIRST in a pytest assertion message, on a line of its own::

        assert node_lists_lora, (
            f"{stack_regression('reticulum', 'readiness')}\n"
            "the node's interface list names no LoRa interface")

    A wait-based readiness check (a port or page that never answered) does not write it
    itself: `readiness_failed` adds it only when LHPC reports the component gone. The browser check
    of Meshtastic's web client does (`assert_web_client_connects`).

    **Grammar — a separate program parses this, so do not reformat it:**

        ``STACK-REGRESSION stack=<stack-id> phase=<install|build|start|readiness>``

    The literal word, then two ``key=value`` fields in this fixed order, one space between
    fields, no space around ``=``, and NOTHING after the phase on that line. ``<stack-id>`` is
    the manifest's STACK id (``[a-z0-9][a-z0-9_-]*``), because a stack is what a release freezes.
    The one component id is ``meshtastic-web``: Meshtastic's web client moves by itself, so the
    release bot holds it by itself. What this function returns is exactly::

        ^STACK-REGRESSION stack=([a-z0-9][a-z0-9_-]*) phase=(install|build|start|readiness)$

    A stack or phase outside that grammar raises here, rather than emitting a line the parser
    would silently fail to match.

    **How to parse it out of the JUnit.** SEARCH the `<failure>` text (its `message` attribute
    included) for::

        STACK-REGRESSION stack=([a-z0-9][a-z0-9_-]*) phase=(install|build|start|readiness)(?=\s|$)

    Do not anchor at the start of a line: pytest prefixes explanation lines with `E   ` and the
    `message` attribute with `AssertionError: `, and it may repeat the line in both. The marker
    is the FIRST thing in the assertion message and nothing follows it on its line, so the
    lookahead is the end of the field. Several matches of one failure are the same marker seen
    twice; a failure carrying markers for two different stacks would be a defect in this lane,
    not something to guess about.

    **What its presence means.** At THIS assertion the named stack's own install, build, start
    or readiness failed, so an automated release may freeze that one stack and let the others
    advance. Its absence means only "this case failed" — the conservative answer everywhere the
    failure may belong to something else. The release bot then goes by the case's name.

    **Why first.** The `<failure>` element's `message` attribute and pytest's own short summary
    both LEAD with the assertion message, and these messages carry hundreds of lines of command
    output; on the first line the marker is readable without parsing a traceback, and anything
    pytest appends to an explanation lands after it rather than in front of it. A marked
    assertion's message is also a plain string, never a tuple: a tuple message is `repr`'d,
    which folds the marker's newline into a literal ``\n`` and leaves it on a line with other
    text — that is why `_start()` and `start_component()` no longer build one.

    **Marked sites** — each is that stack's own step, and nothing else:

    - `install_build()`'s build (`phase=build`), and ONLY where LHPC itself typed that
      component's build as failed AT A STEP THE RECIPE DECLARES ITS OWN (`attributable = true`
      in the manifest). The install is never marked, and neither is a fetching step: see that
      function.
    - a tool the stack's own install must have produced, missing afterwards (`phase=install`):
      Reticulum's `rnstatus`.
    - the lane's `_start()` (`phase=start`), except where the caller opts out.
    - `start_component()` (`phase=start`) when the caller names the owning stack — the optional
      components a stack start deliberately leaves alone (meshcore-webui, lxmd, sideband).
    - the readiness evidence of the stack under test (`phase=readiness`): its own port
      (`wait_tcp`/`wait_http`), `alive()` on its own component, `lhpc meshtastic --info`, and
      the node's interface list naming Reticulum's LoRa interface.
    - Meshtastic's web client, under its own name (`phase=readiness`): a file that its scripts
      name is missing, or a browser does not get it connected (`assert_web_client_connects`).
      Before the browser check the node has answered its CLI and its API.
    - `pty_readiness()` when the caller names the stack (`phase=readiness`) and the program
      shows it is broken: it exited on its own, or drew a traceback or an exception line
      (`_DREW_AN_ERROR`).

    **Deliberately UNMARKED, and why** — an unattributed failure is reported as an ordinary
    failure, and the release bot goes by the case's name:

    - `stop()`: teardown, and usually of a DIFFERENT stack than the case is named for. A
      failed stop is nobody's regression, and it must never be swallowed either: the automated
      lane runs with `-x` (see `release_lane.release_what_a_failing_case_took`), so the run ends
      at the first failure and a cleanup that could not release a band surfaces as a teardown
      ERROR — an unmarked testcase of its own, which makes the consumer refuse to attribute
      anything from that run. Without `-x`, a retained band lands on the NEXT case's marked
      readiness assertion and freezes an innocent stack.
    - every install failure, and every build failure outside a step the recipe declares its
      own: see `install_build`.
    - `require_prerequisite()`: by construction — it fires exactly when the cause is elsewhere.
    - the fake-daemon start in the chat case (`_start(..., attribute=False)`): the lab's own
      fixture and a prerequisite of a different stack, not chat's regression.
    - `_meshcore_mode()`: writing a config value exercises LHPC's own config path.
    - `_artifact_intact()`: it compares installed files with the hashes recorded AT INSTALL, so
      a mismatch is local corruption of what was installed, not an upstream change.
    - the version and sha256 in `_web_client_is_the_pinned_one()` and
      `_artifact_records_the_manifest_inputs()`: these fail when a web/CLI pin moved and the
      artifact was not republished. The remedy is a republish; freezing the stack would hide the
      real cause.
    - the `gui_startable()` assertions (the Voice GTK variant, Sideband) and the lane's
      display-state preconditions: they depend on this box's display and toolkit as well as on
      the stack, so a lab that lost its display would freeze an innocent stack.
    - `pty_readiness()`'s SIGTERM escalation: cleanup, and it can equally be this harness's
      process group rather than the program.
    - `pty_readiness()`'s readiness TIMEOUT with no such evidence: the program is still running
      and drew nothing, or nothing it was expected to and no error, by the deadline. A slow box
      or a slow peer looks exactly like that, so the stack is not blamed; the failure carries
      the tails of the logs the caller names.
    - the negative assertion in `test_release_meshcore_repeater` ("repeater-only mode is hosting
      a companion"): mode wiring between LHPC's config and the upstream repeater, and not one of
      the four phases.
    - `test_release_identity_matches_candidate_manifest`: ONE assertion over every stack; its
      message names as many stacks as drifted, so it can never mean "freeze this one".
    - `test_release_meshtastic_daemon` (every step through `unmarked_lhpc`, every wait plain): its
      subject is a recorded develop commit and the lab's fake daemon, not a pin the candidate ships.
    - `test_release_lane_reports_exactly_the_required_cases`,
      `test_release_every_binary_stack_has_a_binary_compatible_with_the_candidate`,
      `test_release_every_binary_stack_has_a_binary_the_candidate_installs` and
      `test_release_gui_predicate_names_only_gui_components`: lane hygiene, the published index
      and a predicate over all stacks — none is a stack's own step.

    **The one known coupling.** Graywolf is started over the RUNNING KISS chain, so a kiss
    regression can also show up as a marked graywolf start or readiness. It stays marked,
    because the assertion is graywolf's own step and graywolf is exactly the kind of stack an
    upstream move breaks. What makes it readable is that kiss has its own earlier case, which
    fails first and carries `stack=kiss`: a run in which both are marked names its own cause,
    where dropping graywolf's marker would leave the stack most likely to regress unattributed.
    Every other prerequisite in the lane is either the same stack (the MeshCore CLI over its
    companion, NomadNet over Reticulum) or unmarked (the fake daemon).
    """
    if phase not in STACK_REGRESSION_PHASES:
        raise ValueError(f"phase {phase!r} is not one of {STACK_REGRESSION_PHASES} — the "
                         "parser matches these four and nothing else")
    if not _STACK_ID_RE.fullmatch(stack):
        raise ValueError(f"stack {stack!r} is not a stack id ({_STACK_ID_RE.pattern})")
    # The grammar itself lives in the controller, so the builder writes the same bytes.
    return br.marker_line(stack, phase)


def required_release_cases() -> tuple[str, ...]:
    """The case names the release lane must report, as stated by the file that IS the list.

    A count is not a contract: the automated release used to accept any fourteen passing cases
    named `test_release_*`, so renaming or replacing one kept the count while the stack it
    proved silently stopped being proved. The list lives in this package's data rather than in
    Python because its other consumer is the release automation in a different repository,
    which reads it out of the checkout without importing anything.
    """
    import json
    doc = json.loads(data_path(REQUIRED_CASES_FILE).read_text())
    return tuple(doc["required_cases"])


def missing_required_cases(reported) -> list[str]:
    """Which required cases `reported` does not contain — the check over the lane's JUnit,
    written here so the lane and the automation cannot disagree about it. Sorted, so a failure
    message reads the same twice."""
    return sorted(set(required_release_cases()) - set(reported))


def binaries_at_the_pins(svc, target: str, stacks) -> tuple[list, list]:
    """(chosen, refused) over [(stack, spec, entries)]: per binary stack a published entry BUILT AT the candidate's
    pins: `target`, its commit for every covered component equal to the manifest pin and its build-input digests
    equal to the ones the candidate computes (`lhpc_commit` is not compared)."""
    import hashlib
    chosen, refused = [], []
    for stack, spec, entries in stacks:
        pins = svc._binary_pins(stack.id)
        inputs = {c.id: hashlib.sha256(svc.build_inputs_text(c).encode("utf-8")).hexdigest()
                  for c in stack.components if c.id in spec.covers and (c.build_inputs or c.asset_inputs)}
        at_pins = [e for e in entries if e.target == target
                   and all(e.components.get(cid) == pin for cid, pin in pins.items())
                   and e.inputs == inputs]
        if at_pins:
            chosen.append(f"{stack.id}: {at_pins[0].filename}")
        else:
            refused.append(f"{stack.id}: no entry for {target} at the candidate's pins and build inputs")
    return chosen, refused


def binaries_installed(target: str, stacks) -> tuple[list, list]:
    """(chosen, refused) over [(stack, spec, entries)]: per binary stack the entry the candidate's install takes
    (`newest_entry`, U9: at any commits); none (`none_compatible`) is refused."""
    from lhpc.core import binary_install as bi
    chosen, refused = [], []
    for stack, spec, entries in stacks:
        try:
            chosen.append(f"{stack.id}: {bi.newest_entry(entries, target, spec.covers).filename}")
        except bi.BinaryInstallError as exc:
            refused.append(f"{stack.id}: {exc.message}")
    return chosen, refused


def stop(env: dict, *stacks: str, require: bool = True) -> None:
    """Release the bands before the next stack claims them.

    A stop that failed is not housekeeping: the next stack will collide with whatever is still
    holding the band, and the failure it then reports will name the wrong thing. `require=False`
    is for stacks that may not be running at all.
    """
    for sid in stacks:
        for key in running_instances(env, sid):       # each instance by name (W323)
            r = run_lhpc(env, "stack", "stop", key, "--yes", timeout=300)
            if require and r.returncode != 0:
                raise AssertionError(f"stopping {key} failed (rc {r.returncode}): "
                                     f"{r.stdout[-800:]}")


# A stack's header line in `lhpc status`: `[kiss] LoRaHAM KISS TNC  (running)`. Merely finding
# the stack's NAME in the output is true of a stopped stack too, and of one never installed.
# The state is the LAST parenthesised word on the line, anchored at the end. Forbidding "(" in
# the middle instead made every stack whose DISPLAY NAME carries parentheses invisible —
# "MeshCore (OpenHop)", "Reticulum (RNS)", "MeshCom (QEMU)" — so three of eight stacks read as
# absent, and a prerequisite check on any of them failed on every run. `[controller] … (up to
# date)` still does not match, because a state has no spaces in it.
_STACK_STATE = re.compile(r"^\[([a-z0-9][a-z0-9_-]*)\].*\(([a-z-]+)\)\s*$", re.MULTILINE)


def stack_states(env: dict) -> dict:
    """Every stack's run state from ONE `lhpc status`: `{stack id: state}`."""
    out = run_lhpc(env, "status", timeout=180).stdout
    return {m.group(1): m.group(2) for m in _STACK_STATE.finditer(out)}


def state_of(env: dict, stack: str) -> str:
    """The stack's own run state as `lhpc status` reports it, e.g. `running` or `stopped`."""
    return stack_states(env).get(stack, "")


def running(env: dict, stack: str) -> bool:
    """Running, and not merely mentioned. `degraded` is not running: it is the state LHPC uses
    when the process is up but an endpoint it promised is not."""
    return state_of(env, stack) == "running"


def holding_stacks(env: dict) -> set:
    """Every stack that is HOLDING something — a process, and with it a radio band.

    NAMED states, not "anything but stopped". A fresh lab root reports every stack as
    `not-installed`, which is not holding anything — with the loose rule the stack a case was
    about was already counted before the case started, the before/after diff came out empty, and
    the cleanup issued no stop at all. That is every first case of every chain.

    `degraded` counts: it is a component that IS up with an endpoint it promised missing, and it
    holds the band exactly like a healthy one. So does `failed`, which can leave a process behind.
    """
    return {sid for sid, state in stack_states(env).items() if state in _HOLDING}


_HOLDING = ("running", "degraded", "failed")

# The box cases of THIS run that did not PASS — their setup or call failed or was skipped — by
# name. Filled by the lane's report hook (`lhpc_testlab.release_lane`); read by `inherits`. A skip
# counts on purpose: a case that inherits from a skipped one has nothing to inherit either, so a
# "not run" walks down a chain (and any future environment skip of a box case also skips the
# cases inheriting from it, and the identity case).
NOT_PASSED: set[str] = set()


def inherits(left_by: str) -> None:
    """SKIP this case when `left_by`, the earlier case whose installed or running stack it builds
    on, did not pass: what this case would judge was never handed to it. Run without `-x`, the
    lane otherwise reports such a case as a failure of its own — unmarked, which makes the
    consumer refuse the genuine freeze the earlier case earned — or, with no gate at all, as a
    MARKED failure naming a stack that never had a chance to run."""
    if left_by in NOT_PASSED:
        pytest.skip(f"not run: {left_by} did not pass, and this case inherits what it leaves")


def require_all_passed() -> None:
    """SKIP a case that judges the WHOLE install (the identity case) when an earlier box case did
    not pass: the install is incomplete by that case's own report, and the run is red already.
    Judging it anyway reports the same gap a second time, unmarked — which makes the consumer
    refuse the genuine freeze the first case earned."""
    if NOT_PASSED:
        pytest.skip(f"not judged: {', '.join(sorted(NOT_PASSED))} did not pass, so the install is "
                    f"incomplete by that case's own report (the run is red already)")


def lab_endpoints(env: dict) -> list:
    """`(stack, component, kind, address)` of every tcp and unix endpoint LHPC declares, for every
    instance of every stack on the lab root's hardware list (`instances.saved_insts`), each
    instance as `instances.resolve` gives it to `port_of`, and the address rendered the way the
    product renders an instance's endpoint (`inst.subst(address_template or address)`,
    lhpc/core/model.py) — which also names the daemon's `loraconf-{rid}.sock` per radio, a template
    `endpoints_for` leaves alone. A socket path the manifest gives relative to the runtime root is in
    the lab root. What a component of this lab can hold. A unit lane's stubbed env (no lab root) has none."""
    if "LHPC_RUNTIME_ROOT" not in env:
        return []
    from lhpc.core import instances
    from lhpc.core.paths import Paths
    from lhpc.core.services import ControllerService
    root = Path(env["LHPC_RUNTIME_ROOT"])
    svc = ControllerService(paths=Paths(runtime_root=root))
    out = set()
    for stack in svc.stacks():
        for saved in instances.saved_insts(svc, stack.id):
            inst = instances.resolve(svc, f"{stack.id}@{saved.rid}")[1] if saved is not None else None
            for comp in stack.components:
                out |= {(stack.id, comp.id, ep.kind,
                         inst.subst(ep.address_template or ep.address) if inst is not None else ep.address)
                        for ep in comp.endpoints if ep.kind in ("tcp", "unix")}
    return sorted((s, c, kind, str(root / a) if kind == "unix" else a) for s, c, kind, a in out)


def unix_connection(path: str, timeout: float) -> socket.socket:
    """This process's connection to the AF_UNIX socket at `path`, by the `/proc/self/fd` name of its directory: that
    address is short whatever the length of the lab root, which lies under pytest's basetemp (tests/README.md, C9)."""
    folder, name = os.path.split(path)
    fd = os.open(folder, os.O_PATH | os.O_DIRECTORY)
    try:
        s = socket.socket(socket.AF_UNIX)
        try:
            s.settimeout(timeout)
            s.connect(f"/proc/self/fd/{fd}/{name}")
        except BaseException:
            s.close()
            raise
    finally:
        os.close(fd)
    return s


def _endpoint_held(kind: str, address: str) -> str:
    """Why `address` is not free ("" when it is): it accepts a connection, or the answer cannot
    rule that out. Only a refused connection or a missing socket file is free."""
    if "{" in address:
        return "is not rendered, so it cannot be checked"
    try:
        if kind == "unix":
            unix_connection(address, 1).close()
        else:
            host, _, port = address.rpartition(":")
            socket.create_connection((host, int(port)), timeout=1).close()
    except (ConnectionRefusedError, FileNotFoundError):
        return ""
    except OSError as exc:
        return f"gave {type(exc).__name__}: {exc}, so it cannot be shown free"
    return "still accepts connections"


def lab_leftovers(env: dict, timeout: float = 10.0) -> list:
    """What the lab still holds after a failed case's cleanup, each named: a stack LHPC still
    reports holding on a SECOND status read, a status that cannot be read, and every endpoint of
    `lab_endpoints` that is not free by the deadline (polled, so a process still exiting is not
    a leftover). [] = the lab is shown clean, and a later case may be judged and attributed.

    The orphan this catches is one LHPC status does not show: its stop succeeded, yet a process
    keeps a port or socket. The next independent stack then fails to start, LHPC reports it gone,
    and its readiness check earns a VALID marker for a fault that is not its own. Limit: a
    resource that is neither an LHPC-reported stack nor a declared tcp/unix endpoint (a UDP
    port, a device or lock file) is not seen."""
    try:
        r = run_lhpc(env, "status", timeout=180)
    except subprocess.TimeoutExpired:
        return ["`lhpc status` timed out, so the lab cannot be shown clean"]
    if r.returncode != 0:
        return [f"`lhpc status` failed (rc {r.returncode}), so the lab cannot be shown clean"]
    left = [f"{sid} is still {state} after its stop"
            for sid, state in sorted((m.group(1), m.group(2)) for m in _STACK_STATE.finditer(r.stdout))
            if state in _HOLDING]
    endpoints = lab_endpoints(env)
    deadline = time.monotonic() + timeout
    while True:
        held = [f"{stack}/{comp} {kind} {address} {why}" for stack, comp, kind, address in endpoints
                if (why := _endpoint_held(kind, address))]
        if not held or time.monotonic() >= deadline:
            return left + held
        time.sleep(0.5)


def require_prerequisite(env: dict, *stacks: str, left_by: str) -> None:
    """Fail — UNMARKED, and BEFORE this case's own steps — when a stack this case INHERITS from
    an earlier one is not running.

    The lane chains deliberately: `test_release_kiss` leaves the KISS chain up for
    `test_release_graywolf`, and `test_release_chat` leaves the fake daemon up for Voice. When
    the earlier case aborted (or the per-case cleanup released what it had taken), the later case
    used to fail at its OWN marked start or readiness assertion instead — and an automated
    release then froze a stack that never had a chance to run. Saying so here, with no marker,
    keeps the freeze on the case that actually broke and tells a reader which one that was.

    When `left_by` itself did not pass, this case is SKIPPED instead (`inherits`): the lane runs
    every case, and the earlier case's own report already says what broke.
    """
    inherits(left_by)
    down = sorted(s for s in stacks if not running(env, s))
    assert not down, (
        f"prerequisite not met: {', '.join(down)} is not running. {left_by} leaves it up for "
        f"this case, so this failure belongs to that case — it is NOT a regression of the stack "
        f"under test here, and nothing about this stack was proved either way.")


# `br.TYPED_BUILD_FAILURE`, which install_build and _step_text match:
# LHPC's OWN typed per-component build failure, as `lhpc build` renders it from the component's
# JobState:  "  [failed] build loraham-kiss-tnc (rc 1, log …/logs/build-loraham-kiss-tnc.log)".
# `succeeded` and `timeout` are the only other states, and every REFUSAL (not installed, GUI
# toolkit absent, binary channel, admission, unresolved journal, lock contention) returns before
# a build step runs and prints no such line at all. The LOG PATH names the step that failed —
# `Lifecycle.build` logs step `i` of a multi-step component as `build-<component>-<i>` — which is
# the consumer half of the attribution contract below. A refusal typed before any step ran
# carries no log path, so this pattern does not match it either.
def install_build(env, svc, stack: str, *, build: bool = True,
                  timeout: float = 1800.0) -> None:
    """Install on the DEFAULT channel (binary where published, else the pin) and build.

    A binary install builds no stack, so `lhpc build` is deliberately not run there —
    the binary channel refuses it, and a refusal is not evidence of anything; the sources it
    adopts (meshtastic's bridge) the install builds itself.

    **What is marked here, and the rule.** A nonzero exit is NOT by itself this stack's
    regression, and a marker freezes the stack's pins until someone lifts it. So the only marked
    failure is one LHPC itself typed as a component's own build failing AT A STEP THE RECIPE
    DECLARES ITS OWN — `attributable = true`, which a manifest step carries only when it
    compiles, patches or checks what earlier steps already fetched. That is a producer/consumer
    contract, not a diagnosis of the error text, and it is what the typed line alone cannot
    give: `lhpc build meshcore` fails exactly the same way when PyPI is unreachable during one
    of the recipe's `pip install` steps as when the patch no longer applies, and freezing four
    MeshCore pins over a package mirror is not recoverable in a week. A declared step also runs
    only AFTER its prerequisites succeeded, so reaching it already rules the earlier fetches out.

    Everything else stays UNMARKED and is reported as an ordinary failure — which already means
    "no freeze", the right outcome for all of these:

    - EVERY install failure, without exception. An install clones and downloads, and
      `lhpc install` reports it as free-form plan-action text (`[failed] clone … — <what git
      said>`), in which "DNS did not resolve", "the clone timed out", "the disk is full" and
      "the pinned commit is gone from the remote" are the same shape of line. Nothing there
      separates the environment from the stack, and a missed freeze is recoverable where a
      wrong one is not.
    - every FETCHING build step: pip, git, `pio pkg install`, a release download. They fail
      typed exactly like a compile does, and the cause is as often the network as the recipe.
      A stack whose whole build is a fetch (graywolf's `.deb`, Reticulum's wheels) therefore
      has nothing marked at all — deliberately, and the audit's own instruction: prefer marking
      less.
    - a build that TIMED OUT (`[timeout] build …`). The per-component ceiling is measured for
      the slowest supported board, so crossing it says more about this runner than about the
      recipe.
    - every build REFUSAL, and a cancelled run. LHPC executed no build step, or stopped one
      mid-way on request, so nothing about the recipe was proved in either direction. Both are
      typed before a step's log exists, and the pattern above needs that log to name a step.
    - an unknown shape: anything this lane cannot resolve to a declared step is not attributed.
    """
    r, ext = transfer(f"install:{stack}",
                      lambda: run_lhpc(env, "install", stack, "--yes", timeout=timeout))
    assert r.returncode == 0, (
        f"{ext}installing {stack} failed (rc {r.returncode}) — UNMARKED: an install clones and "
        f"downloads, so this is as likely to be the network as the stack: "
        f"{r.stdout[-2000:]}\n{r.stderr[-800:]}")
    if build and not on_binary(env, stack):
        own = br.own_step_logs(svc.stack(stack))     # the binary builder's rule too: one copy, never two

        def attributable(res):
            return next((m for m in br.TYPED_BUILD_FAILURE.finditer(res.stdout)
                         if Path(m.group(2)).name in own), None)
        r, ext = transfer(f"build:{stack}",
                          lambda: run_lhpc(env, "build", stack, "--yes", timeout=timeout),
                          decisive_text=lambda res: None if attributable(res) else _step_text(res))
        typed = attributable(r)
        mark = f"{stack_regression(stack, 'build')}\n" if typed else ""
        why = (f"LHPC typed {typed.group(1)}'s own build as failed at {Path(typed.group(2)).name}"
               f", a step this recipe declares its own" if typed else
               "UNMARKED: no step this recipe declares its own (`attributable`) failed, so the "
               "cause is not provably the recipe — a fetch, a refusal or a timeout is not")
        assert r.returncode == 0, (
            f"{mark or ext}building {stack} failed (rc {r.returncode}) — {why}: "
            f"{r.stdout[-2000:]}\n{r.stderr[-800:]}")


# --- the daemon leg: meshtastic on backend daemon, built from one recorded develop commit -------------------------
#
# NOTHING the leg runs is marked. Its subject is upstream's develop at testlab/meshtastic-develop.sha and the lab's
# fake daemon, not a commit the candidate ships, and a marker freezes the candidate's pins — so even a failure LHPC
# typed at meshtastic's own `pio run` (attributable, which install_build marks) stays an ordinary failure here.

DEVELOP_SHA = Path(__file__).resolve().parents[1] / "meshtastic-develop.sha"      # testlab/meshtastic-develop.sha


def unmarked_lhpc(env: dict, what: str, *args: str, timeout: float = 300.0):
    """One `lhpc` command of the daemon leg or of the acceptance chain. A failed TRANSFER is repeated with the backoff
    and leads EXTERNAL-UNAVAILABLE; any other failure is an ordinary, unmarked one. Returns the result."""
    r, ext = transfer(what, lambda: run_lhpc(env, *args, timeout=timeout), decisive_text=_step_text)
    assert r.returncode == 0, (
        f"{ext}`lhpc {' '.join(args)}` failed (rc {r.returncode}) — UNMARKED: this step names no stack to hold back: "
        f"{r.stdout[-2000:]}\n{r.stderr[-800:]}")
    return r


# --- a transfer that failed: the EXTERNAL-UNAVAILABLE line and the transfer backoff ------------
#
# The classifier itself (`external_unavailable`) lives in transfer_line.py.

TRANSFER_WAITS = (0, 60, 120, 300, 600)      # then TRANSFER_WAITS[-1] again, while the total
TRANSFER_TOTAL = 1800                        # of waits stays within this (docs/testlab.md)


def _step_text(res) -> str:
    """The text a failed build is judged by: the log of the step LHPC typed as failed when it
    can be read (its own output), else what `lhpc build` printed."""
    found = list(br.TYPED_BUILD_FAILURE.finditer(res.stdout))
    m = found[-1] if found else None
    if m:
        with contextlib.suppress(OSError):
            return Path(m.group(2)).read_text(encoding="utf-8", errors="replace")[-20000:]
    # LHPC's own `[failed] build …` summary is not the step's output: it would always be "last".
    return "\n".join(ln for ln in f"{res.stdout}\n{res.stderr}".splitlines()
                     if not br.TYPED_BUILD_FAILURE.search(ln))


def transfer(what: str, run, *, decisive_text=lambda res: f"{res.stdout}\n{res.stderr}",
             failed=lambda res: res.returncode != 0, sleep=time.sleep):
    """`run()` once; while it FAILS on a transfer (`external_unavailable` of `decisive_text(r)`;
    None = not a transfer), repeat it with the transfer backoff, each wait warned. Returns
    `(result, external line or "")`. Only a failed TRANSFER is repeated: any other failure, and a
    success, returns at once. The callers repeat an install or a build, never an assertion."""
    retries, spent = 0, 0
    while True:
        r = run()
        text = decisive_text(r) if failed(r) else None
        ext = external_unavailable(what, text) if text is not None else ""
        if retries < len(TRANSFER_WAITS):
            wait = TRANSFER_WAITS[retries]
        else:                                   # past the list: its last wait, if it is one
            wait = TRANSFER_WAITS[-1] or TRANSFER_TOTAL + 1
        if not ext or spent + wait > TRANSFER_TOTAL:
            return r, ext
        warnings.warn(f"{what}: {ext.splitlines()[1]} — retrying in {wait} s", stacklevel=2)
        sleep(wait)
        spent, retries = spent + wait, retries + 1


def on_binary(env: dict, stack: str) -> bool:
    """Installed from an artifact? The receipt is the authority — the same file
    `lhpc status --versions` renders `binary@…` from."""
    root = Path(env["LHPC_RUNTIME_ROOT"])
    return (root / "state" / "binary" / f"{stack}.json").is_file()


def wait_tcp(port: int, timeout: float, host: str = "127.0.0.1") -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            socket.create_connection((host, port), timeout=5).close()
            return True
        except OSError:
            time.sleep(1.0)
    return False


def wait_for(predicate, timeout: float, every: float = 5.0) -> bool:
    """Poll `predicate()` until it is true (True) or `timeout` seconds pass (False)."""
    deadline = time.monotonic() + timeout
    while True:
        if predicate():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(every)


def wait_http(url: str, timeout: float, accept=(200,)) -> int:
    """Last status seen; 0 when the endpoint never answered."""
    deadline = time.monotonic() + timeout
    last = 0
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=5) as r:
                last = r.status
                if r.status in accept:
                    return r.status
        except urllib.error.HTTPError as exc:
            last = exc.code
            if exc.code in accept:
                return exc.code
        except OSError:
            pass
        time.sleep(2.0)
    return last


def _matches(drawn: bytes, expect: str) -> bool:
    """Has the program drawn what only a working one draws? Matched over EVERYTHING read so
    far, because a TUI paints in several writes and the pattern can straddle two of them."""
    return bool(re.search(expect, drawn.decode("utf-8", "replace"), re.IGNORECASE | re.DOTALL))


# What a broken interactive program draws: a Python traceback, or an exception LINE
# (`ValueError: …`). Not a bare word: Reticulum tags its own log lines `[Error]`.
_DREW_AN_ERROR = re.compile(
    rb"Traceback \(most recent call last\)|\b[A-Z][A-Za-z]*(?:Error|Exception): ")


def _log_tails(logs, size: int = 1500) -> str:
    """The last `size` characters of each named log, for a readiness failure's message."""
    out = []
    for path in logs:
        try:
            text = Path(path).read_text(encoding="utf-8", errors="replace")[-size:]
        except OSError as exc:
            text = f"(not readable: {type(exc).__name__})"
        out.append(f"\n--- {path} (tail) ---\n{text}")
    return "".join(out)


START_LOG_SLACK = 2.0      # s: file mtimes come from the kernel's coarse clock, which can lag time.time()


def _written_since(path: Path, since: float) -> bool:
    try:
        return path.stat().st_mtime >= since - START_LOG_SLACK
    except OSError:                                   # removed meanwhile: nothing to show
        return False


def start_log_tails(env: dict, since: float) -> str:
    """The tails of every start log written to at or after `since` (less START_LOG_SLACK), for a failed
    start's message: the cause a component logs (a traceback, a refused section) is in its start log, not
    in lhpc's output. Start logs are appended to, so the log of a component still running from an earlier
    case shows too (info only, no marker); "" when none."""
    logs = Path(env["LHPC_RUNTIME_ROOT"], "logs").glob("start-*.log")
    return _log_tails(sorted(p for p in logs if _written_since(p, since)))


def pty_readiness(command: str, env: dict, expect: str, *, ready_timeout: float = 60.0,
                  hold: float = 5.0, stack: str | None = None,
                  logs=(), on_timeout=None) -> bytes:
    # `logs` tails go in unfiltered: name lab-identity logs only
    """Run an INTERACTIVE component the way an operator does — on a real terminal — and prove
    it: it must draw its OWN screen, still be running afterwards, and exit CLEANLY when asked.
    Returns what it drew.

    `expect` is a regular expression the drawn output must match, and it is REQUIRED rather
    than defaulted: every caller once omitted it, so "wrote something and is still up" passed a
    program that printed an error message and slept. Pass something only the working program
    draws — a menu bar, its own status line — never a word an error also contains.

    Cleanup is part of the proof, not tidying: a component that has to be killed did not exit,
    and a lane that silently escalates to SIGKILL would hide a hung application.

    The controller never starts these itself, so the command comes from the production renderer
    (`manual_start_command`), not from a literal here.

    A real terminal means more than a pty pair: a curses program needs `TERM` and a non-zero
    window size, and exits immediately without them. CI has neither, so both are supplied here —
    otherwise this would measure the runner's environment instead of the build.

    `stack` names the stack this component belongs to, and marks a READINESS failure with
    `stack_regression` when the program shows it is broken: it exited on its own, or drew a
    traceback or an exception line (`_DREW_AN_ERROR`). A timeout without that evidence — still
    running, drew nothing or not what was expected — stays unmarked: see `stack_regression`.
    `stack` is validated before the program is started, so a typo fails immediately instead of
    an hour in. `logs` are files whose tails every readiness failure appends (the program's own
    log, its daemon's). The SIGTERM escalation below stays unmarked on purpose.

    A readiness TIMEOUT is diagnosed, never retried: a test body is not re-run because it
    failed. First `on_timeout()`, when given, runs while everything is still as it hung, and
    its text is appended (what the program waits on may be another process). Then the program,
    which runs with `PYTHONFAULTHANDLER=1`, gets SIGABRT on its process group, and the thread
    dump it prints is drained from the terminal for ~3 s and appended. Whether it is broken,
    and whom that blames, is decided from what it drew BEFORE either. The program runs
    without core dumps.
    """
    mark = f"{stack_regression(stack, 'readiness')}\n" if stack else ""
    env = dict(env)
    # Present-but-empty is the CI case, and ncurses reports it as TERM="unknown" and exits.
    if env.get("TERM", "") in ("", "unknown", "dumb"):
        env["TERM"] = "xterm-256color"
    env["LINES"], env["COLUMNS"] = "40", "120"
    env["PYTHONFAULTHANDLER"] = "1"            # SIGABRT then dumps every thread's stack
    proc, master = _pty_launch(command, env)
    try:
        drawn, ended = _pty_read(master, proc, expect, ready_timeout)
        if ended:
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=2)                # for its exit status in the message
        tail = drawn[-600:].decode("utf-8", "replace")
        # ENDED, not `poll()`: the terminal closes before the exit can be reaped, and a
        # program read as still running there would be judged as a pure timeout.
        broken = ended or proc.poll() is not None or bool(_DREW_AN_ERROR.search(drawn))
        matched = _matches(drawn, expect)
        dump = ""
        if not (matched or broken):
            dump = (on_timeout() if on_timeout else "") + _pty_abort(proc, master)
        why = mark if broken else ""
        assert drawn, (f"{why}{command!r} drew nothing on its terminal within "
                       f"{ready_timeout} s{dump}{_log_tails(logs)}")
        assert matched, (
            f"{why}{command!r} did not draw anything matching {expect!r} within "
            f"{ready_timeout} s. It drew: {tail!r}{dump}{_log_tails(logs)}")
        time.sleep(hold)
        assert proc.poll() is None, (
            f"{mark}{command!r} exited on its own (rc={proc.returncode}) — not a running "
            f"app. It drew: {tail!r}{_log_tails(logs)}")
    finally:
        killed = _pty_stop(proc, master)
    assert not killed, (f"{command!r} ignored SIGTERM and had to be killed — it does not "
                        f"exit cleanly")
    return drawn


# The Reticulum processes LHPC starts that talk to the shared instance's RPC.
_RNS_PEERS = ("rns", "lxmd", "meshchat", "sideband")


SCENARIO_REREAD_S = 1.0    # s: the lab's fake daemon re-reads scenario.json at most every 0.8 s (+ margin)
RF_LOG_OUTCOMES = ("ok", "ok-cad-timeout", "unconfirmed")    # the daemon interface's TX outcomes (rnsif v0.4.1)


def set_lab_flags(env: dict, **flags) -> None:
    """Merge `flags` into the lab scenario (state/testlab/scenario.json) and wait until the fake daemon has
    re-read it: its next TX answers from the new flags (it reads at most every 0.8 s)."""
    from lhpc.core import runtime_fs
    from lhpc.core.paths import Paths
    from lhpc_testlab import scenarios
    paths = Paths(runtime_root=Path(env["LHPC_RUNTIME_ROOT"]))
    rec = scenarios.load(paths)
    rec["flags"] = {**rec.get("flags", {}), **flags}
    runtime_fs.atomic_write(paths, scenarios.scenario_path(paths), json.dumps(rec, indent=1), 0o600)
    time.sleep(SCENARIO_REREAD_S)


def file_mark(path: Path) -> int:
    """The size of a log now (0 when absent): `read_since` reads what was appended after it."""
    try:
        return path.stat().st_size
    except OSError:
        return 0


def read_since(path: Path, mark: int) -> str:
    try:
        with open(path, "rb") as fh:
            fh.seek(mark)
            return fh.read().decode("utf-8", "replace")
    except OSError:
        return ""


_RF_TX = re.compile(r" TX rssi=\S+ snr=\S+ len=(?P<len>\d+) outcome=(?P<outcome>\S+) ")
_REFUSED_LINE = re.compile(r" sent \d+ bytes after (\d+) refused tries \(channel-busy (\d+), busy (\d+), not-ready (\d+);")


def busy_case_wrong(tx_records: list, rf_text: str, node_text: str, band: str = "868", refusals: int = 1) -> str:
    """'' when ONE Reticulum packet met the lab's `refusals` busy tries as the daemon interface must log it, else
    what is missing: the fake daemon refused that many framed TXs of `band` (tx.jsonl, CHANNEL_BUSY, one length)
    and sent the next of the same length (OK); the RF log has no TX line for a refused try (every outcome is one
    of RF_LOG_OUTCOMES) and ONE line of that length, ok-cad-timeout; the node log names the refusals once
    (channel-busy `refusals`, the rest 0)."""
    recs = [r for r in tx_records if r.get("band") == band]
    refused = [i for i, r in enumerate(recs) if r.get("result") == "CHANNEL_BUSY"]
    if len(refused) != refusals:
        return f"tx.jsonl pair: the fake daemon refused {len(refused)} TXs on {band}, not {refusals}"
    size = recs[refused[0]]["len"]
    if {recs[i]["len"] for i in refused} != {size}:
        return f"tx.jsonl pair: the refused tries are not one packet ({[recs[i] for i in refused]})"
    sent = next((r for r in recs[refused[-1] + 1:] if r.get("result") == "OK"), None)
    if sent is None or sent["len"] != size:
        return f"tx.jsonl pair: no OK of len {size} after the refused tries ({recs[refused[-1]:][:4]})"
    lines = [(int(m["len"]), m["outcome"]) for m in map(_RF_TX.search, rf_text.splitlines()) if m]
    odd = [o for _, o in lines if o not in RF_LOG_OUTCOMES]
    if odd:
        return f"RF line: TX line(s) with outcome {odd} (a refused try writes none)"
    if [o for n, o in lines if n == size] != ["ok-cad-timeout"]:
        return f"RF line: the TX lines of len {size} are {[o for n, o in lines if n == size]}, not one ok-cad-timeout"
    counts = [m.groups() for m in map(_REFUSED_LINE.search, node_text.splitlines()) if m]
    n = str(refusals)
    if counts != [(n, n, "0", "0")]:
        return (f"node line: not one 'after {n} refused tries (channel-busy {n}, busy 0, not-ready 0; …)'"
                f" (found {counts})")
    return ""


def lists_interface(out: str, name: str) -> bool:
    """Whether the node's interface list `out` (rns-node-rpc.py's JSON) names the interface `name`: both LoRa
    interface classes print themselves as `<class>[<name>]` (rns-lora-interface daemon.py / interface.py
    `__str__`), so the bracketed name is exact (`LoRa r1` never matches `[LoRa r10]`, nor another radio's interface)."""
    return f"[{name}]" in out


PATH_REQUEST_SENT = "path request sent through the node"      # rns-path-request.py's line once it sent the request


@contextlib.contextmanager
def path_request_through_node(python, config_dir, client_dir, timeout: float = 60.0):
    """One path request for a random destination, sent THROUGH the running Reticulum node by the lab's one client
    (data/rns-path-request.py under the node's venv `python` with -I). The client has no interface of its own, so a
    node that does not answer brings nothing up. Enters once the client is attached and has sent the request; the
    client stays attached for the body (the caller waits there for the TX it causes) and is released on exit. Not
    attached, or an exit status other than 0 after a completed body -> AssertionError (a body failure propagates as
    itself). `timeout` bounds the client: it is killed when it expires. The body keeps its own bound; a body still
    running at the kill fails the block (its own failure, or the client's exit status)."""
    argv = [str(python), "-I", str(data_path("rns-path-request.py")), str(config_dir),
            str(asset_path("scripts/rns-node-rpc.py")), str(client_dir), os.urandom(16).hex()]
    with _held_process(argv, lambda line: line == PATH_REQUEST_SENT,
                       "the path request did not go through the node", timeout):
        yield


SECOND_NODE_ANNOUNCES = "announcing "                         # rns-second-node.py's line, then its destination hash


@contextlib.contextmanager
def second_node_announcing(python, client_dir, port: int, host: str = "127.0.0.1", timeout: float = 300.0):
    """A second Reticulum node (data/rns-second-node.py under the node's venv `python` with -I), connected to the
    running node's client access at `host:port`: yields the destination hash it announces and stays connected for the
    body, which waits for the path (the announce leaves after a proof of work of some seconds). Its config shares no
    instance and has no radio. Not connected, or an exit status other than 0 after a
    completed body -> AssertionError. `timeout` bounds it as in `path_request_through_node`."""
    argv = [str(python), "-I", str(data_path("rns-second-node.py")), str(client_dir), host, str(port)]
    with _held_process(argv, lambda line: line.startswith(SECOND_NODE_ANNOUNCES),
                       "the second node did not connect to the node", timeout) as line:
        yield line.removeprefix(SECOND_NODE_ANNOUNCES)


@contextlib.contextmanager
def _held_process(argv, said, failed: str, timeout: float):
    """One Reticulum helper process: enters with its first stdout line that satisfies `said` (RNS's own log lines are
    skipped), holds it for the body and releases it on exit by closing its stdin. At `timeout` its whole process
    group is killed: RNS's workers for a proof of work hold its output open. The two callers above state the
    contract; `failed` opens the failure's message."""
    proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            start_new_session=True)
    timer = threading.Timer(timeout, os.killpg, (proc.pid, signal.SIGKILL))
    timer.start()
    line, completed = None, False
    try:
        line = next((ln for ln in (raw.rstrip("\n") for raw in proc.stdout) if said(ln)), None)
        if line is not None:
            yield line
            completed = True
    finally:
        _, err = proc.communicate()                                  # closes stdin: the process detaches and exits
        timer.cancel()
    if line is None or (completed and proc.returncode != 0):
        raise AssertionError(f"{stack_regression('reticulum', 'readiness')}\n{failed} "
                             f"(rc {proc.returncode}): {(err or '').strip()[-800:]}")


def reticulum_peers_snapshot(env: dict, drain: float = 3.0) -> str:
    """A Reticulum client's readiness timeout, diagnosed while everything still hangs: what is
    connected to the shared instance (`/proc/net/unix`, `/proc/net/tcp*`: the RPC and
    local-interface sockets), then where every Reticulum process LHPC started stands — each
    process group gets SIGABRT, and with `PYTHONFAULTHANDLER=1` (set for the release lane)
    every thread's stack lands in its own run log, whose tail is returned. A record is acted on
    only when its live process is still the one recorded (start time, pgid, sid).

    Diagnosis only: it decides nothing and marks nothing. The processes it aborts are gone
    afterwards, so the caller's stop must not require them."""
    root = Path(env["LHPC_RUNTIME_ROOT"])
    out = ["\n--- sockets of the Reticulum shared instance at the timeout ---"]
    for table in ("unix", "tcp", "tcp6"):
        try:
            rows = Path("/proc/net", table).read_text().splitlines()
        except OSError as exc:
            rows = [f"(/proc/net/{table}: {type(exc).__name__})"]
        # unix: the abstract `@rns/<instance>/…` names; tcp: ports 37428/37429 (0x9234/0x9235)
        out += [r for r in rows if "rns/" in r or ":9234 " in r or ":9235 " in r
                or r.startswith("(")]
    from lhpc.core.procident import proc_identity
    aborted, skipped = [], []
    for path in sorted((root / "state" / "owned").glob("*__*__*__*.json")):
        comp = path.name.split("__", 1)[0]
        if comp not in _RNS_PEERS:
            continue
        try:
            rec = json.loads(path.read_text())
            pid = int(rec["pid"])
        except (OSError, ValueError, KeyError, TypeError):
            skipped.append(f"{comp} (unreadable record)")
            continue
        # The product's ownership rule (`Lifecycle.verify_owned`): the live process has the
        # recorded start time, pgid and sid, and its sid is its own pid. A stale record
        # whose pid was reused is skipped, never signalled.
        live = proc_identity(pid)
        if (live is None or live.get("sid") != pid
                or any(str(rec.get(k)) != str(live.get(k)) for k in ("starttime", "pgid", "sid"))):
            skipped.append(f"{comp} (not the recorded process)")
            continue
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pid, signal.SIGABRT)
            aborted.append(comp)
    time.sleep(drain)
    out.append(f"--- aborted for their stacks: {', '.join(aborted) or 'none'}"
               + (f"; skipped: {', '.join(skipped)}" if skipped else "") + " ---")
    for log in sorted(p for comp in set(aborted) for p in (root / "logs").glob(f"start-{comp}*.log")):
        try:
            text = log.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            text = f"(not readable: {type(exc).__name__})"
        # From the dump's first line: it is followed by a C-level backtrace that a plain tail
        # would keep instead of the Python stacks.
        at = text.rfind("Fatal Python error")
        out.append(f"--- {log} ---\n" + (text[at:at + 12000] if at >= 0 else text[-1500:]))
    return "\n".join(out)


def _pty_launch(command: str, env: dict):
    """The command on a fresh terminal, in its own process group. Returns (process, master
    fd)."""
    import fcntl
    import pty
    import struct
    import termios

    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
    # `manual_start_command` renders what the operator PASTES INTO A SHELL — it carries `cd`,
    # `&&` and a trailing `stty sane`. Run it through a shell on a real terminal, exactly as the
    # documentation tells the operator to; splitting it into argv would execute `cd` as a program.
    # No core file: the abort on a timeout would otherwise leave one in the program's working
    # directory — a source checkout, whose identity checks an untracked file can trip. Set by a
    # shell in front of the operator's, not by a `preexec_fn`: this process has threads, and no
    # Python should run between its fork and exec.
    proc = subprocess.Popen(["/bin/bash", "-c", 'ulimit -c 0; exec /bin/bash -lc "$1"', "bash",
                             command], stdin=slave, stdout=slave, stderr=slave, env=env,
                            start_new_session=True, close_fds=True)
    os.close(slave)
    return proc, master


def _pty_read(master: int, proc, expect: str, timeout: float) -> tuple[bytes, bool]:
    """Read until what we are waiting for is on the screen, the program ends, or the deadline —
    not until some byte count: a full-screen TUI paints in several writes and the wanted line
    can be the last of them, so stopping at the first chunk would fail a healthy program.

    Returns (drawn, ended). `ended` is True when the program's terminal closed (EOF or EIO on
    the pty; any other read error propagates) or the process was reaped: its terminal closes BEFORE its parent can reap it, so right
    after an exit `proc.poll()` can still say "running", and only the terminal says it ended.

    EOF means EVERY holder of the terminal closed it. That cannot be a healthy start only
    because `manual_start_command` (lhpc/core/service_lifecycle_ops.py) ends in `; stty sane`:
    that tail keeps the `bash -lc` running, and holding the terminal, for the whole run.
    Without it, a program that briefly closes its stdio could read as ended."""
    import select
    drawn = b""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not _matches(drawn, expect):
        r, _, _ = select.select([master], [], [], 1.0)
        if r:
            try:
                chunk = os.read(master, 4096)
            except OSError as exc:
                if exc.errno != errno.EIO:          # only EIO says the terminal closed;
                    raise                           # anything else is this harness's fault
                return drawn, True
            if not chunk:
                return drawn, True
            drawn += chunk
        if proc.poll() is not None:
            return drawn, True
    return drawn, False


def _pty_abort(proc, master: int, drain: float = 3.0) -> str:
    """SIGABRT the program's process group and return what it printed for ~`drain` seconds: with
    `PYTHONFAULTHANDLER=1` a Python program dumps every thread's stack there."""
    import select
    try:
        os.killpg(proc.pid, signal.SIGABRT)
    except (ProcessLookupError, PermissionError):
        return ""
    out = b""
    deadline = time.monotonic() + drain
    while time.monotonic() < deadline:
        r, _, _ = select.select([master], [], [], 0.2)
        if r:
            try:
                chunk = os.read(master, 4096)
            except OSError:
                break
            if not chunk:
                break
            out += chunk
    text = out.decode("utf-8", "replace")[-6000:]
    return f"\n--- stack at the timeout (SIGABRT, faulthandler) ---\n{text}"


def _pty_stop(proc, master: int) -> bool:
    """SIGTERM the program's process group, SIGKILL after 20 s; True when it had to be killed."""
    killed = False
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        proc.terminate()
    try:
        proc.wait(timeout=20)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=10)
        killed = True
    os.close(master)
    return killed


def start_component(env: dict, component: str, timeout: float = 900.0, *,
                    stack: str | None = None) -> None:
    """Start ONE component by name.

    An `optional` component is not started by `lhpc stack start <stack>` — Sideband, LXMD and
    the MeshCore Web UI among them. Naming it is how an operator starts it, and it is the only
    way this lane can claim it starts at all.

    `stack` is the stack that OWNS the component; naming it marks the failure with
    `stack_regression` (`phase=start`), because an optional component that stops starting is
    that stack's own regression. The marker names the stack, never the component id.
    """
    mark = f"{stack_regression(stack, 'start')}\n" if stack else ""
    r = run_lhpc(env, "stack", "start", named(env, component), "--yes", timeout=timeout)
    assert r.returncode == 0, (f"{mark}starting {component} failed (rc {r.returncode}): "
                               f"{r.stdout[-2000:]}\n{r.stderr[-500:]}")


def _openhop_dirs(root) -> str:
    """The openHop dirs of THIS runtime root as a regex: the template's `state/openhop` and every listed instance's
    `state/<rid>/openhop` (the repeater's state_dir default `{runtime}/state/{instance_dir}openhop`)."""
    return re.escape(str(pathlib.Path(root) / "state")) + rf"/(?:{commands.RID_PATTERN}/)?openhop/"


def plugin_managers(root) -> list[tuple[int, pathlib.Path]]:
    """(pid, its `--plugins-root`) of each of upstream's MeshCore plugin managers (`python -m repeater.plugins`) serving
    THIS runtime root: its plugins root lies under one of the root's openHop dirs (`_openhop_dirs`, matched from the
    value's start), so two labs on one host never see each other's manager. The argv is the process's own
    (`/proc/<pid>/cmdline`, NUL-separated), so a root with whitespace keeps its path. The repeater roles spawn exactly
    one per instance; chat spawns none."""
    import subprocess as _sp
    rx = re.compile(_openhop_dirs(root))                       # .match: a lab at /y<root> never counts
    r = _sp.run(["pgrep", "-f", "repeater.plugins"], capture_output=True, text=True,
                check=False)                                   # no match = an empty list
    out = []
    for pid in r.stdout.split():
        try:
            argv = pathlib.Path(f"/proc/{pid}/cmdline").read_bytes().decode(errors="surrogateescape").split("\0")
        except OSError:                                        # gone since pgrep listed it
            continue
        if "--plugins-root" in argv[:-1]:                      # cmdline ends in NUL: the value follows in argv
            plugins = argv[argv.index("--plugins-root") + 1]
            if rx.match(plugins):
                out.append((int(pid), pathlib.Path(plugins)))
    return sorted(out)


def plugin_manager_pids(root) -> list[int]:
    """The pids of `plugin_managers(root)`."""
    return [pid for pid, _plugins in plugin_managers(root)]


def plugin_manager_marker(plugins_root) -> pathlib.Path:
    """THE marker of the manager whose `--plugins-root` is `plugins_root`: the host writes it in the same openHop dir
    (`<state_dir>/.lhpc-plugin-manager-active` beside `<state_dir>/plugins`), so a running manager is tied to its own
    marker, never to another instance's."""
    return pathlib.Path(plugins_root).parent / ".lhpc-plugin-manager-active"


def assert_plugin_manager_running(root) -> None:
    """The repeater roles spawn upstream's plugin manager beside the repeater — exactly one, in this lab's runtime
    root — and THAT manager's own same-boot marker is on disk while it runs (another instance's stale marker never
    stands in for it)."""
    managers = plugin_managers(root)
    assert len(managers) == 1, (f"{stack_regression('meshcore', 'readiness')}\n"
                                f"expected exactly one MeshCore plugin manager, found {managers}")
    marker = plugin_manager_marker(managers[0][1])
    assert marker.exists(), f"plugin-manager marker missing while it runs: {marker}"


def plugin_manager_markers(root) -> list[pathlib.Path]:
    """The same-boot ownership markers the node's host writes before spawning the manager and
    clears only after a clean stop (docs/stacks/meshcore.md, "Plugins"), in any of the root's openHop dirs."""
    rx = re.compile(_openhop_dirs(root) + r"\.lhpc-plugin-manager-active\Z")
    return sorted(p for p in pathlib.Path(root, "state").glob("**/.lhpc-plugin-manager-active") if rx.match(str(p)))


def alive(env: dict, component: str) -> bool:
    """Is this COMPONENT running, as LHPC's own status reports it?"""
    out = run_lhpc(env, "status", timeout=120).stdout
    m = re.search(rf"^\s+{re.escape(component)}\s+([a-z-]+)", out, re.MULTILINE)
    return bool(m) and m.group(1) == "running"


# What LHPC's status calls a component that is GONE: the only readiness evidence a wait-based
# check has against the stack (`RunState`, docs/architecture.md "Probes and status").
_GONE = ("stopped", "failed")


def readiness_failed(env: dict, stack: str, component: str, what: str) -> str:
    """The message for a wait-based readiness check that did not pass: marked
    `stack_regression(stack, 'readiness')` ONLY when LHPC's own status reports `component`
    stopped or failed — its process is gone. A component still running while the window passed
    (a slow runner looks exactly like that), any other state, and a status call that failed,
    timed out or did not list the component are no evidence against the stack: UNMARKED. Either
    way the message names the state it read and ends with the component's run-log tail.

    Called only when the check failed (an assert message is built only then), so a passing
    case pays nothing."""
    try:
        r = run_lhpc(env, "status", timeout=120)
        m = re.search(rf"^\s+{re.escape(component)}\s+([a-z-]+)", r.stdout, re.MULTILINE)
        state = m.group(1) if (r.returncode == 0 and m) else "unreadable"
    except subprocess.TimeoutExpired:
        state = "unreadable"
    mark = f"{stack_regression(stack, 'readiness')}\n" if state in _GONE else ""
    logs = sorted(Path(env["LHPC_RUNTIME_ROOT"], "logs").glob(f"start-{component}*.log"))
    return f"{mark}{what} (LHPC reports {component}: {state}){_log_tails(logs)}"


def _http_get(url: str, ctx) -> tuple:
    """`(status, body)` of one bounded GET; `(0, b"")` when nothing answered or the
    answer was cut off."""
    try:
        with urllib.request.urlopen(url, timeout=5, context=ctx) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as exc:
        return exc.code, b""
    except (OSError, http.client.HTTPException):
        return 0, b""


def _web_ui_wrong(url: str, page, api, ctx) -> str:
    """What is wrong with the web UI at `url` right now; "" when nothing is."""
    status, body = _http_get(url, ctx)
    if status != 200:
        return f"answered {status or 'nothing'}"
    if isinstance(page, bytes) and body != page:
        return f"served {len(body)} bytes that are not the installed page ({len(page)} bytes)"
    if isinstance(page, str) and page not in body.decode("utf-8", "replace"):
        return f"served a page without {page!r}"
    if api is None:
        return ""
    path, predicate = api
    status, body = _http_get(urllib.parse.urljoin(url, path), ctx)
    if status != 200:
        return f"{path} answered {status or 'nothing'}"
    if predicate is None:
        return ""
    try:
        doc = json.loads(body)
    except ValueError:
        return f"{path} answered no JSON"
    try:                              # a starting server's interim answer may have another shape
        ok = predicate(doc)
    except (KeyError, TypeError, AttributeError):
        ok = False
    return "" if ok else f"{path} answered {json.dumps(doc)[:300]}"


def assert_web_ui(env: dict, stack: str, component: str, url: str, *, timeout: float, page=None,
                  api=None, tls: bool = False, every: float = 2.0) -> None:
    """The component's web UI really runs: `url` answers 200 UNAUTHENTICATED (a 401/403 is a
    failure — a login page proves a server, not the UI), with its own page — `page` is a
    substring of it (str) or the installed file's exact bytes — and, when `api = (path,
    predicate)` is given, `path` answers 200 too and its JSON satisfies `predicate` (None: the
    200 alone). Polled until it holds or `timeout` passes, at least once.

    A check that did not pass is reported through `readiness_failed`: marked only when LHPC
    reports `component` gone, so a wrong page from a component that still runs blames no stack.
    It proves the page and one API answer, not that the page's scripts load.

    `tls`: the lab's loopback endpoint serves the component's own self-signed certificate, so it
    is not verified — this reaches 127.0.0.1 inside the lab only."""
    ctx = None
    if tls:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    deadline = time.monotonic() + timeout
    while (wrong := _web_ui_wrong(url, page, api, ctx)) and time.monotonic() < deadline:
        time.sleep(every)
    assert not wrong, readiness_failed(env, stack, component, f"{component}'s web UI {url} {wrong}")


# What each web UI serves as its own page. The packaged bundles' titles (lhpc/data/meshcore-webui-dist,
# lhpc/data/meshchat-dist; pinned by a unit test) and openHop's at its pin (repeater/web/html/index.html).
MESHCORE_WEBUI_TITLE = "<title>MeshCore</title>"
MESHCHAT_TITLE = "<title>Reticulum MeshChat</title>"
REPEATER_DASHBOARD_TITLE = "<title>Repeater Dashboard</title>"
# graywolf's SPA shell (web/index.html at the fetched pin v0.14.14, embedded in the release binary; served at "/"
# without a login: pkg/app/wiring.go:1621,1633-1659).
GRAYWOLF_TITLE = "<title>graywolf</title>"


# MeshCom's "/" at the firmware pin (web_functions.cpp deliver_scaffold): without a web password (the default,
# meshcom_settings.h node_webpwd {0}) it carries the node information page, with one the login page, both 200 and
# under the same title. Its stylesheet and scripts are gzip blobs (deliver_web_asset: Content-Encoding gzip).
MESHCOM_INFO_PAGE = "Node Information"                # sub_page_info's sub-header
MESHCOM_LOGIN_FIELD = 'id="nodepassword"'             # sub_page_login's password input (web_login_page.cpp)
_STYLESHEET = re.compile(r'<link rel="stylesheet" href="(/[^"]+)"')
_SCRIPT = re.compile(r'<script src="(/[^"]+)"')


def _http_get_encoded(url: str) -> tuple:
    """`(status, Content-Encoding, raw body)` of one bounded GET; `(0, "", b"")` when nothing
    answered or the answer was cut off."""
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return r.status, r.headers.get("Content-Encoding", ""), r.read()
    except urllib.error.HTTPError as exc:
        return exc.code, "", b""
    except (OSError, http.client.HTTPException):
        return 0, "", b""


def meshcom_web_ui_wrong(url: str) -> str:
    """What is wrong with MeshCom's web UI at `url` beyond its title; "" when nothing is: "/" shows the node
    information without a login, and the page's first stylesheet and first script answer 200, gzip-encoded,
    decompress and are not empty."""
    status, body = _http_get(url, None)
    if status != 200:
        return f"answered {status}"
    page = body.decode("utf-8", errors="replace")
    if MESHCOM_LOGIN_FIELD in page or MESHCOM_INFO_PAGE not in page:
        return "shows its login page, not the node information: a web password is set (the default is none)"
    for kind, ref in (("stylesheet", _STYLESHEET), ("script", _SCRIPT)):
        m = ref.search(page)
        if not m:
            return f"references no {kind}"
        asset = urllib.parse.urljoin(url, m.group(1))
        status, encoding, raw = _http_get_encoded(asset)
        if status != 200:
            return f"{kind} {asset} answered {status}"
        if encoding != "gzip":
            return f"{kind} {asset} is not gzip-encoded (Content-Encoding {encoding!r})"
        try:
            text = gzip.decompress(raw)
        except (OSError, EOFError, zlib.error) as exc:
            return f"{kind} {asset} does not decompress ({type(exc).__name__}: {exc})"
        if not text.strip():
            return f"{kind} {asset} is empty"
    return ""


def assert_meshcom_web_ui(env: dict, url: str, *, timeout: float = 120) -> None:
    """MeshCom's web UI is the one an operator gets: no login by default, and its gzip assets load. Run
    after `assert_web_ui` proved "/" is up; polled and reported like it (the emulated node can
    close a connection in the middle of an answer)."""
    deadline = time.monotonic() + timeout
    while (wrong := meshcom_web_ui_wrong(url)) and time.monotonic() < deadline:
        time.sleep(2.0)
    assert not wrong, readiness_failed(env, "meshcom", "meshcom-qemu", f"meshcom-qemu's web UI {url} {wrong}")


def meshcore_webui_healthy(doc: dict) -> bool:
    """meshcore-webui's public `/api/health/deep`: its database and its companion radio link."""
    return doc.get("db") == "ok" and doc.get("radio") == "connected"


def openhop_set_up(doc: dict) -> bool:
    """openHop's public `/api/needs_setup`: LHPC provisioned it (the handler's own error answer
    also says `needs_setup: false`, so an `error` key is not a pass)."""
    return doc.get("needs_setup") is False and "error" not in doc


def meshchat_attached(doc: dict) -> bool:
    """MeshChat's `/api/v1/app/info`: it runs on the stack's shared Reticulum instance."""
    return doc.get("app_info", {}).get("is_connected_to_shared_instance") is True


def meshchat_lists_a_tunnel(doc: dict) -> bool:
    """MeshChat's `/api/v1/interface-stats`: an interface with a tunnel id (hex), which a connected node gives it."""
    return any(re.fullmatch("[0-9a-f]+", interface.get("tunnel_id") or "")
               for interface in doc["interface_stats"]["interfaces"])


def meshchat_lists_a_path_to(destination: str):
    """A predicate for MeshChat's `/api/v1/path-table`: a path to `destination` (hex) is in it."""
    return lambda doc: destination in [path["hash"] for path in doc["path_table"]]


def version_is(want: str):
    """A predicate for graywolf's public `/api/version`: the version the manifest fetched (an
    upstream release build may report it with a leading `v`)."""
    return lambda doc: str(doc.get("version", "")).removeprefix("v") == want


def assert_graywolf_web_ui(env: dict, url: str, version: str, *, timeout: float) -> None:
    """graywolf's web UI runs: its own page at `url` and its public `/api/version` reporting `version`
    (the right version alone proves the API server, not the page)."""
    assert_web_ui(env, "graywolf", "graywolf", url, timeout=timeout, page=GRAYWOLF_TITLE,
                  api=("/api/version", version_is(version)))


WEB_CLIENT_CHECK = Path(__file__).with_name("smoke_web.py")      # lhpc-binaries' builders/smoke_web.py, as it is there
WEB_CLIENT_CHECK_S = 150.0               # s: the check's own limit is 120, the rest is the browser's start and end


def assert_web_client_connects(env: dict, url: str, info: str, *, limit: float = WEB_CLIENT_CHECK_S) -> None:
    """Meshtastic's web client works: a browser opens it at `url`, adds the node behind the same address in the
    client's own dialog, and the client shows the node as connected, by the name in `info`, the node's answer to
    `lhpc meshtastic --info`. The check wants it as the node's log writes it. The log itself will not do: a node that
    wrote its name before LHPC set another one does not write the new one for 30 minutes.

    Call it after the node answered its CLI and `assert_web_ui`. Then a red is the client's own, and the mark names it,
    also when a step is not done in time. A browser that does not start never saw the page: no mark, but the line that
    has the release bot run the job again. Without a name in `info` there is nothing to compare: unmarked.
    The browser is SMOKE_BROWSER's, which the lane starts once before its cases."""
    owner = re.search(r"^Owner: (.+) \(.*\)\s*$", info, re.MULTILINE)
    assert owner, f"the node's answer to its CLI has no line with its name: {info[-1500:]}"
    name = Path(env["LHPC_RUNTIME_ROOT"], "logs", "web-client-check.log")
    name.write_text(f"Send owner !0/{owner[1]}/\n")
    r = subprocess.run(["timeout", "-k", "5", str(limit), sys.executable, str(WEB_CLIENT_CHECK), url,
                        urllib.parse.urlsplit(url).netloc, str(name)],
                       env=env, capture_output=True, text=True, check=False)
    blame = ("EXTERNAL-UNAVAILABLE what=browser" if "at 'start the browser'" in r.stderr else
             stack_regression("meshtastic-web", "readiness"))
    assert r.returncode == 0, (f"{blame}\n"
                               f"a browser did not get the web client connected (rc {r.returncode}): "
                               f"{r.stdout[-1500:]}\n{r.stderr[-1500:]}")


def files_named_in(client: Path) -> tuple:
    """`(named, missing)`: the .wasm and .woff2 files that the scripts and styles of a built web client name by their whole
    address, and those of them that the client's folder does not have. A browser asks for them only when it needs them, so a
    page without them opens and fails later (upstream's build.tar of Meshtastic's client lacks both kinds)."""
    text = "\n".join(f.read_text(errors="replace") for f in sorted(client.rglob("*")) if f.suffix in (".js", ".css"))
    named = sorted(set(re.findall(r"""["'`(](/[^"'`()\s]{1,200}\.(?:wasm|woff2))\b""", text)))
    return named, [n for n in named if not (client / n[1:]).is_file()]


def fetch_argv(script: str) -> tuple:
    """`(owning component id, argv)` of the ONE build step of the packaged manifest that runs
    `script` — where a fetched component's pinned version is stated."""
    from lhpc.core.manifest import default_manifest_path, load_manifest
    found = [(c.id, tuple(str(a) for a in st["argv"]))
             for s in load_manifest(default_manifest_path()) for c in s.components for st in c.build_steps
             if len(st.get("argv", ())) > 1 and str(st["argv"][1]).endswith(script)]
    assert len(found) == 1, f"the manifest declares {len(found)} build steps running {script}, not one"
    return found[0]


def gui_startable(svc, stack_id: str, comp_id: str) -> bool:
    """LHPC's OWN predicate for 'can this GUI component run here'. Never re-derived: the
    build skip, the start gate and the image's composition check all read this one."""
    st = svc.stack(stack_id)
    comp = next((c for c in st.components if c.id == comp_id), None)
    if comp is None:
        return False
    if comp_id in svc.gui_unavailable_components(st):
        return False
    return not (svc.needs_display(comp) and not svc.display_available())
