"""The MeshCore stack's ONE mode decision — reused by every seam that depends on it.

`mode` is a plain setting on `meshcore-node` (`[repeater] role` in the generated config):

    chat           the Companion host on TCP 5000 — the default
    chat+repeater  upstream openhop_repeater hosting the SAME Companion inside it (5000 + 8000)
    repeater       the repeater alone: no Companion, so no chat GUI / CLI (8000 only)

Exactly one openhop process runs on the radio in every mode. This module answers the questions
the controller asks about the mode in one place, so start readiness, ongoing status, identity
enforcement and the optional Companion clients can never disagree:

  * which of the node's DECLARED endpoints exist in this mode (`expected_endpoints`),
  * whether the chat node's identity (`node_name`) is required (`chat_identity_required`),
  * whether the Companion clients (webui, cli) can run (`clients_available`),
  * whether the repeater's own identity is required (`repeater_on`),
  * whether the stack consumes the box's position at all (`position_consumed`).

Deliberately MeshCore-specific: no generic conditional-endpoint or conditional-parameter
machinery in the manifest model. The host application re-checks the same
rules at startup from the generated config.
"""

from __future__ import annotations

import dataclasses

MODES = ("chat", "chat+repeater", "repeater")
DEFAULT_MODE = "chat"

STACK_ID = "meshcore"
NODE_ID = "meshcore-node"
CLI_ID = "meshcore-cli"
CLIENT_IDS = ("meshcore-webui", CLI_ID)   # Companion clients of TCP 5000
COMPANION_PORT = 5000
REASON_REPEATER_NAME_REQUIRED = "repeater-name-required"   # ActionResult.data["reason"] token
DASHBOARD_PORT = 8000


def normalize(value) -> str:
    """A mode value as stored/typed, reduced to one of MODES (anything else = the default)."""
    v = str(value or "").strip()
    return v if v in MODES else DEFAULT_MODE


def repeater_on(mode) -> bool:
    return normalize(mode) != "chat"


def chat_identity_required(mode) -> bool:
    """The Companion (chat node) runs — in `chat` and `chat+repeater`."""
    return normalize(mode) != "repeater"


def clients_available(mode) -> bool:
    """webui / cli connect to the Companion on TCP 5000, which repeater-only has not got."""
    return chat_identity_required(mode)


def running_reads_position(svc) -> bool:
    """Does a RUNNING MeshCore instance read a position: each running instance's own running role; an
    unknown running set (instances.running_insts None) counts as reading, the conservative side."""
    from . import instances
    ri = instances.running_insts(svc, STACK_ID)
    return ri is None or any(position_consumed(svc.meshcore_running_mode(i)) for i in ri)


def position_consumed(mode) -> bool:
    """Every mode reads the box's position (issue #5): the Companion through the `meshcore-gps`
    feed or fixed coordinates, the repeater through openHop's own GPS file source, which the host
    writes from the same feed (docs/openhop-on-lhpc.md). `use_gps` off opts the stack out."""
    return normalize(mode) in MODES


def _port(ep) -> int | None:
    addr = str(getattr(ep, "address", "") or "")
    if getattr(ep, "kind", "") != "tcp" or ":" not in addr:
        return None
    tail = addr.rsplit(":", 1)[-1]
    return int(tail) if tail.isdigit() else None


def expected_endpoints(comp, mode) -> list:
    """The endpoints of `comp` that EXIST in `mode`. Only the MeshCore node is mode-dependent:
    its Companion port (5000) is absent in `repeater`, its dashboard port (8000) is absent in
    `chat`. Every other component's endpoints pass through unchanged."""
    eps = list(getattr(comp, "endpoints", ()) or ())
    if getattr(comp, "id", "") != NODE_ID:
        return eps
    m = normalize(mode)
    out = []
    for ep in eps:
        port = _port(ep)
        if port == COMPANION_PORT and not chat_identity_required(m):
            continue
        if port == DASHBOARD_PORT and not repeater_on(m):
            continue
        out.append(ep)
    return out


def _node_live(svc, inst) -> bool:
    """The instance's node process runs, by its own token or record; without an instance (a template caller): by the
    snapshot."""
    if inst is None or not inst.rid:
        return svc._meshcore_node_live()
    from . import instances
    return instances.instance_runs(svc, svc.stack(STACK_ID).component(NODE_ID), inst, inst.band)


def _on_this_box(svc, cid: str, inst) -> bool:
    """The Companion client `cid` of `inst` is set to this box, not to another host."""
    return svc._resolved_param_value(STACK_ID, "run", cid, "host", inst=inst) in ("", "127.0.0.1", "localhost", "::1")


def _mode_now(svc, inst):
    """The running mode of `inst`'s node while it runs (its generated config outlives a stop), None when that cannot be
    read; else the saved one."""
    return svc._meshcore_running_role(inst) if _node_live(svc, inst) else svc.meshcore_mode_display(inst)


def with_companion_lock(svc, comp, inst):
    """`comp` with the CLI lock of the radio whose Companion it connects to: that radio's Web UI waits on its own lock.
    A node's port is the one its launch recorded, else its saved one. A node known to be repeater only does not count, one
    whose running mode cannot be read does. Of several on the CLI's port: a running one first, then one whose mode is
    known, then one whose launch recorded its port, then another radio's. None there, or the CLI on another host: the
    CLI's own radio's. Any other component unchanged."""
    from . import commands, instances
    if comp.id != CLI_ID or not commands.own_rid(inst) or not _on_this_box(svc, CLI_ID, inst):
        return comp
    launched = {i.rid: i for i in instances.launched_insts(svc, STACK_ID)}

    def port(i):
        try:
            return i.port(COMPANION_PORT)
        except commands.CommandError:                     # outside the range: nothing listens there
            return None
    base = svc._resolved_param_value(STACK_ID, "run", CLI_ID, "port", inst=inst)
    target = port(commands.Instance(inst.rid, bases={COMPANION_PORT: int(base)} if base.isdecimal() else None))
    order = {}
    for i in instances.saved_insts(svc, STACK_ID):
        if i is None or target is None or port(launched.get(i.rid) or instances._based(svc, STACK_ID, i)) != target:
            continue
        mode = _mode_now(svc, i)
        if mode is None or clients_available(mode):
            order[i.rid] = (not _node_live(svc, i), mode is None, i.rid not in launched, i.rid == inst.rid)
    rid = min(order, key=order.get, default=inst.rid)
    return dataclasses.replace(comp, run_argv=tuple(t.replace("{instance_dir}", f"{rid}/") for t in comp.run_argv))


def no_client_command(svc, cid: str, inst) -> str:
    """Why a Companion client of `inst` has no command to show, "" when it has one: by the running mode while the node
    runs (its generated config outlives a stop), else by the saved one. A CLI set to another host or port is not this
    node's."""
    if cid not in CLIENT_IDS or not _on_this_box(svc, cid, inst):
        return ""
    own = svc._resolved_param_value(STACK_ID, "file", NODE_ID, "companion_port", inst=inst)
    if svc._resolved_param_value(STACK_ID, "run", cid, "port", inst=inst) not in ("", own):
        return ""
    mode = _mode_now(svc, inst)
    if mode is None:                                      # never assumed to serve TCP 5000 (start_refusal)
        return "the running MeshCore mode on this radio cannot be read; restart MeshCore"
    return "" if clients_available(mode) else \
        "MeshCore is repeater only on this radio; its Web UI and CLI need mode chat or chat+repeater"


def start_refusal(svc, target: str, inst):
    """What the MeshCore mode rules out, refused BEFORE any mutation: a Companion client
    (webui / cli) while the stack runs repeater-only — there is no TCP 5000 to connect to —
    and a repeater mode without the repeater's own node name. One rule set (this module); the
    host re-checks the same at startup. None = nothing to refuse."""
    from . import validators
    from .service_base import ActionResult
    if target not in (STACK_ID, NODE_ID, *CLIENT_IDS):
        return None
    mode = svc.meshcore_mode(inst)                  # a listed instance's own
    if target in CLIENT_IDS and _node_live(svc, inst):
        # TCP 5000 exists per the launch that is RUNNING, not per a saved-but-not-restarted
        # mode (status and stop verification judge by the same running mode) — the copy's own.
        mode = svc._meshcore_running_role(inst)
        if mode is None:                 # a live node whose mode cannot be read is never assumed to serve TCP 5000
            from . import instances
            key = instances.key(STACK_ID, inst)
            return ActionResult(False, f"Cannot start '{target}': the running mode of {key} cannot be read (its "
                                f"generated config is missing or unreadable)", details=[f"lhpc stack restart {instances.named(svc, STACK_ID, inst)}"])
    if target in CLIENT_IDS and not clients_available(mode):
        return ActionResult(
            False, f"Cannot start '{target}': the MeshCore stack is in repeater-only mode — "
                   f"there is no Companion on TCP {COMPANION_PORT} to connect to",
            details=[f"lhpc config {_named(svc, inst)} mode chat+repeater   # keep the repeater, "
                     "run the chat node inside it"])
    if target in (STACK_ID, NODE_ID) and repeater_on(mode):
        name = svc._resolved_param_value(STACK_ID, "file", NODE_ID, "repeater_name", inst=inst)
        try:
            validators.node_name(name, field="repeater name")
        except validators.ValidationError as exc:
            return ActionResult(
                False, f"Cannot start '{target}': mode '{mode}' needs the repeater's own node "
                       f"name — {exc}",
                details=[f"lhpc config {_named(svc, inst)} repeater_name <name>"],
                data={"reason": REASON_REPEATER_NAME_REQUIRED,
                      "enforce_fields": [svc._config_field(STACK_ID, "file", NODE_ID, "repeater_name")]})
    return None


def _named(svc, inst) -> str:
    """`meshcore@<rid>` for a remedy lhpc prints: the instance the operator named (a bare stack is refused)."""
    from . import instances
    return instances.named(svc, STACK_ID, inst)


def save_refusal(svc, merged: dict, pending: dict | None, inst) -> str:
    """Why a MeshCore config save must be refused ("" = fine): a repeater mode needs the
    repeater's own node name IN THE SAME saved state — a saved repeater mode without a name
    would refuse every later start (boot restore included). Same rule the host applies."""
    from . import openhop_store, validators
    mode, _ = svc._resolve_stored(merged, "f", NODE_ID, "mode", 1)
    if not repeater_on(mode):
        return ""
    name = (pending or {}).get("repeater_name") or svc._resolve_stored(merged, "f", NODE_ID, "repeater_name", 1)[0]
    if not name:                                       # issue #5: it may live in openHop's file
        name = openhop_store.row_value(svc, "repeater_name", "", inst)
    try:
        validators.node_name(name or "", field="repeater name")
    except validators.ValidationError as exc:
        return (f"mode '{normalize(mode)}' needs the repeater's own node name — {exc} "
                f"(set a repeater name: in the console under Settings → Repeater, "
                f"'Repeater node name'; from the CLI `lhpc config {_named(svc, inst)} repeater_name "
                f"<name>` first, then the mode — or keep mode chat)")
    return ""
