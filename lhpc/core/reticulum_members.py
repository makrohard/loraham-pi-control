"""Radios joined to the running Reticulum node without a restart.

There is one node per box, owned by the radio it was started on. A radio joined to it is a member, with:
- a saved intent: `member_of` in its own settings, which names the owner;
- a `[[LoRa <rid>]]` section in the node's config, attached live through the node's RPC (`node_rpc`) and then looked
  up in the node's interface list;
- a member record on the owner's process, written before the attach. A stop never signals through it (lifecycle.py).
`teardown` takes a member off a running node: section and record go only once the node no longer lists the interface.

Every write of a section here, and every attach, detach and reload, runs under the node lock (NODE_LOCK, the key every
start and stop of the stack holds), so one member's block never interleaves with an owner start's whole-file render.
"""
from __future__ import annotations

import contextlib
import json
import re
import time

from . import (
    commands,
    instances,
    procident,
    reticulum_interfaces,
    reticulum_node,
    runtime_fs,
)
from .assets import asset_path
from .config import ConfigError, ConfigLockBusy, config_lock, update_stack_config
from .model import RunState
from .paths import PathContainmentError
from .reticulum_interfaces import NODE_ID, STACK_ID

NODE_LOCK = f"lifecycle.{STACK_ID}"      # held by every start, stop and restart of the stack, on any radio
TIMEOUT_S = 20.0                      # one node RPC call, or one section check
VIEW_TIMEOUT_S = 3.0                  # a page's interface list: short, as the page waits for it
RPC_RETRY_S = 2.0                     # the pause between two tries to reach the node's RPC after an owner start
RPC_DEADLINE_S = 60.0                 # how long those tries go on (rns's readiness_timeout in the manifest)
_LISTED = re.compile(rf"\[LoRa ({commands.RID_PATTERN})\]$")


def _comp(svc):
    return svc.stack(STACK_ID).component(NODE_ID)


def node_starts(svc, op: str, target: str, band: str, inst) -> bool:
    """Whether `op` ("start", "restart") on `target` starts the node: a restart of the node or its stack, else an
    operation that finds it not running, by the state the launch asks for. A client leaves a running node as it is."""
    if op == "restart" and target in (NODE_ID, STACK_ID):
        return True
    state = svc.build_snapshot().component_states()[NODE_ID]
    return instances.start_state(svc, STACK_ID, _comp(svc), inst, band, state.run_state, state) != RunState.RUNNING


def _config_dir(svc):
    return svc._paths.under("state", "reticulum")


def node_rpc(svc, call: str, name: str = "", timeout: float = TIMEOUT_S):
    """One request to the running node's RPC (`interface_stats`, or `attach_interface` / `detach_interface` /
    `reload_interface` <name>) by the packaged rns-node-rpc.py under the node's venv python -> CommandResult: 0 done,
    1 refused or no such interface, 2 no answer. It never binds a port nor starts a Reticulum of its own."""
    src = svc._lifecycle().source_dir(_comp(svc))
    argv = [str(src / ".venv" / "bin" / "python"), "-I", str(asset_path("scripts/rns-node-rpc.py")),
            str(_config_dir(svc)), call, *([name] if name else [])]
    return svc._system.runner.run(argv, timeout=timeout, cwd=str(src))


def listed(svc, timeout: float = TIMEOUT_S):
    """The rids whose `LoRa <rid>` the running node lists (its interface list), or None when it does not answer."""
    res = node_rpc(svc, "interface_stats", timeout=timeout)
    if res.returncode != 0:
        return None
    try:
        ifaces = json.loads(res.stdout or "{}").get("interfaces", [])
    except (ValueError, AttributeError):
        return None
    return {m.group(1) for i in ifaces if isinstance(i, dict) and (m := _LISTED.search(str(i.get("name", ""))))}


def check(svc, rid: str, block: str) -> str:
    """Why the interface would refuse `block` ("" = it accepts it): the daemon interface's own check program, run from
    the node's venv before the block is written or attached. A radio on another backend is not checked ("")."""
    if instances.backend_of(svc, STACK_ID, _comp(svc), rid) != "daemon":
        return ""
    src = svc._lifecycle().source_dir(_comp(svc))
    path = _config_dir(svc) / f".check-{rid}"
    try:
        runtime_fs.atomic_write(svc._paths, path, block, 0o600)
        res = svc._system.runner.run([str(src / ".venv" / "bin" / "loraham-rns-check-section"), str(path)],
                                     timeout=TIMEOUT_S, cwd=str(src))
    finally:
        path.unlink(missing_ok=True)
    if res.returncode == 0:
        return ""
    line = (res.stdout or "").strip().splitlines()
    return line[0] if res.returncode == 1 and line else "the interface's section check is unavailable"


def owner_record(svc):
    """The running node's owner launch record (`node_owner`), or None."""
    life = svc._lifecycle()
    return next((r for r in life.owned_records(NODE_ID, role=None)
                 if r.get(instances.NODE_OWNER) is True and life.verify_owned(r)[0]), None)


def member_record(svc, rid: str):
    """`rid`'s member record, or None. It can be left from a node that is gone."""
    life = svc._lifecycle()
    return next((r for r in life.owned_records(NODE_ID, role=None, rid=rid) if r.get(instances.MEMBER_OF)), None)


def _member_records(svc, rid: str) -> list:
    return [r for r in svc._lifecycle().owned_records(NODE_ID, role=None, rid=rid) if r.get(instances.MEMBER_OF)]


def _same_process(rec, own) -> bool:
    """`rec` names the running owner's process (pid + starttime): a record of a node that crashed does not."""
    return own is not None and (rec.get("pid"), rec.get("starttime")) == (own.get("pid"), own.get("starttime"))


def joining(svc, inst) -> str:
    """The radio a start of `inst` joins to the running node: its saved member_of names the running owner (and it is
    not that owner), else "". A join attaches its rns step and starts none of the node's clients."""
    rid = commands.own_rid(inst)
    owner = instances.member_of(svc, STACK_ID, rid) if rid else ""
    own = owner_record(svc) if owner else None
    return rid if own is not None and own.get("rid") == owner != rid else ""


def _block(svc, owner, rid: str, overrides=None, panel=None) -> tuple[str, str]:
    """(rid's block as the node file renders it, why not), rendered in memory. `overrides` ({file param: value}) and
    `panel` ({rid: section values}) are a save's values that are not committed yet."""
    inst = instances.copy_of(svc, STACK_ID, owner)[0]
    writes = svc.write_config_files(NODE_ID, getattr(inst, "band", ""), inst=inst, overrides=overrides,
                                    _render_only=True, _panel=panel)
    text = next((w.detail for w in writes if w.component == NODE_ID and w.status == "rendered"), "")
    block = reticulum_node.section_text(text, rid)
    why = next((w.detail for w in writes if w.component == NODE_ID and w.status == "member-skipped" and w.path == rid),
               "") or next((w.detail for w in writes if w.component == NODE_ID and w.status in ("failed", "no-base")), "")
    return block, ("" if block else why or f"no interface section could be made for {rid}")


def _node_file(svc):
    return _config_dir(svc) / "config"


def forget_paths(svc, text: str) -> None:
    """Before `text` is written as the node's config, at a start: when it limits the internet's announces and the last
    start's config did not, Reticulum's saved path list goes, as every station in it counts as known. A last config that
    is missing or cannot be read counts as one without the limit: the list then goes once more, and the paths have
    to be learned again. The delete is on disk before the config is, so a break between the two repeats it."""
    if not reticulum_interfaces.limits_announces(text):
        return
    try:
        last = runtime_fs.read_text(svc._paths, _node_file(svc))
    except (OSError, PathContainmentError):
        last = ""
    if not reticulum_interfaces.limits_announces(last):
        runtime_fs.unlink(svc._paths, _config_dir(svc) / "storage" / "destination_table", durable=True)


def _has_block(svc, rid: str) -> bool:
    path = _node_file(svc)
    return path.exists() and bool(reticulum_node.section_text(path.read_text(), rid))


def framed(svc, rid: str) -> bool:
    """Whether the running node uses RNode framing on `rid`, as its file says: a start, a join and a reload write it, while
    the saved switch can be one that waits for the restart. After a `reload` that ends "not verified" the interface can
    differ from the file until the node starts again."""
    path = _node_file(svc)
    block = reticulum_node.section_text(path.read_text(), rid) if path.exists() else ""
    return bool(re.search(r"^\s*rnode_framing = yes\s*$", block, re.MULTILINE))


def _write_block(svc, rid: str, block: str) -> None:
    path = _node_file(svc)
    runtime_fs.atomic_write(svc._paths, path, reticulum_node.replace_section(path.read_text(), rid, block), 0o400)


def _save_intent(svc, rid: str, owner: str) -> None:
    update_stack_config(svc._paths, STACK_ID, {instances.MEMBER_OF: owner}, inst=commands.Instance(rid))
    svc._invalidate_config()


def attach(svc, owner: str, rid: str) -> str:
    """Bring `rid` up as a member of the running node on `owner`, its intent already saved: render its block, check it,
    write it and its member record, attach it and look for it in the node's interface list. "" = connected, else why. A
    failure after the block is written goes through `teardown`, which keeps block and record while the node cannot
    confirm that the interface is gone."""
    own = owner_record(svc)
    if own is None or own.get("rid") != owner:
        return f"the Reticulum node on {owner} is not running"
    if any(_same_process(r, own) for r in _member_records(svc, rid)) and rid in (listed(svc) or set()):
        return ""                                   # already connected
    block, why = _block(svc, owner, rid)
    if not why:
        why = check(svc, rid, block)
    if why:
        return why
    _write_block(svc, rid, block)
    if not _one_record(svc, own, owner, rid):
        return _left("the member's ownership record could not be written", teardown(svc, rid, clear_intent=False))
    name = reticulum_node.name(rid)
    res = node_rpc(svc, "attach_interface", name)
    if (now := listed(svc) if res.returncode == 0 else set()) is not None and rid in now:
        return ""
    if res.returncode != 0:                                # refused / attached, not confirmed / attached, not listed
        why = f"the node did not attach {name}: {(res.stdout or res.stderr or '').strip()}".rstrip(": ")
    elif now is None:
        why = f"the node attached {name} but does not answer whether it runs"
    else:
        why = f"the node attached {name} but does not list it"
    kept = teardown(svc, rid, clear_intent=False)
    return _left(why, kept) if kept or now is not None else f"{why}; {name} is gone from the node"


def _one_record(svc, own, owner: str, rid: str) -> bool:
    """Leave `rid` with a member record on the running owner's process (pid + starttime): one that is there is kept,
    those of other processes are removed, and one is written when there is none. False = it could not be written."""
    life = svc._lifecycle()
    mine = False
    for rec in _member_records(svc, rid):
        if _same_process(rec, own):
            mine = True
        else:
            life._remove_record(rec)
    if mine:
        return True
    band = next((r.band for r in instances.radios.load(svc._paths).radios if r.id == rid), "")
    ident = procident.proc_identity(own["pid"])
    return ident is not None and ident.get("starttime") == own.get("starttime") and life.record_launch(
        svc.stack(STACK_ID), _comp(svc), own["pid"], band=band, ident=ident,
        extra={"rid": rid, instances.MEMBER_OF: owner})


def _left(why: str, kept: str) -> str:
    """A failure's text, with `teardown`'s refusal when there is one."""
    return f"{why}; {kept} — it may still be live and stays tracked" if kept else why


def failed_state(svc, rid: str) -> str:
    """How a failed attach of `rid` left it: "not verified" while it has a member record (`teardown` keeps it when the
    node cannot confirm that the interface is gone), else "not connected"."""
    return "not verified" if member_record(svc, rid) is not None else "not connected"


def reconcile(svc, owner: str, deadline: float) -> list[tuple[str, str]]:
    """After an owner's start: wait for the node's RPC until `deadline` (time.monotonic), then attach each intended
    member without a record on this node's process. [(rid, "" | why)]."""
    out, own = [], owner_record(svc)
    members = [m.rid for m in instances.node_members(svc, STACK_ID, owner)              # a crashed node's records do
               if not any(_same_process(r, own) for r in _member_records(svc, m.rid))]  # not count
    if not members:
        return out
    while listed(svc) is None and time.monotonic() < deadline:
        time.sleep(RPC_RETRY_S)
    for rid in members:
        out.append((rid, attach(svc, owner, rid)))
    return out


def teardown(svc, rid: str, clear_intent: bool = True) -> str:
    """Take member `rid` off the node. While the node runs, an interface that it lists, or does not answer about, is
    detached; block and records go only once its interface list answers without it. The node is not asked for a radio
    with neither a record nor a block. `clear_intent` False keeps the saved intent. "" = gone, else why: then block,
    records and intent are as before."""
    recs = _member_records(svc, rid)
    if (recs or _has_block(svc, rid)) and owner_record(svc) is not None:
        name = reticulum_node.name(rid)
        if (now := listed(svc)) is None or rid in now:
            res = node_rpc(svc, "detach_interface", name)
            if (now := listed(svc)) is None or rid in now:
                out = (res.stdout or res.stderr or "").strip() if res.returncode != 0 else ""
                return (f"the node did not detach {name}" + (f": {out}" if out else "")
                        + (" (the node does not answer)" if now is None else ""))
    if _node_file(svc).exists():
        _write_block(svc, rid, "")
    for rec in recs:
        svc._lifecycle()._remove_record(rec)
    if clear_intent:
        update_stack_config(svc._paths, STACK_ID, {instances.MEMBER_OF: ""}, inst=commands.Instance(rid))
        svc._invalidate_config()
    return ""


def end_node(svc, owner: str, intents: bool = True) -> None:
    """After the owner's stop: remove the member records that name it. `intents` also clears the saved intents that
    name it (an operator's Stop). A restart passes False: the `reconcile` after its start needs them."""
    life = svc._lifecycle()
    for rec in [r for r in life.owned_records(NODE_ID, role=None) if r.get(instances.MEMBER_OF) == owner]:
        life._remove_record(rec)
    if not intents:
        return
    for inst in instances.stored_insts(svc, STACK_ID):          # every radio with saved settings, in the hardware list or not
        if inst.rid != owner and instances.member_of(svc, STACK_ID, inst.rid) == owner:
            update_stack_config(svc._paths, STACK_ID, {instances.MEMBER_OF: ""}, inst=inst)
    svc._invalidate_config()


def _file_values(merged: dict) -> dict:
    """A stack settings dict's file-param values by param name (flat `file_<name>` and component-scoped)."""
    scoped = f"__f__{NODE_ID}__"
    return {**{k[len("file_"):]: v for k, v in merged.items() if k.startswith("file_")},
            **{k[len(scoped):]: v for k, v in merged.items() if k.startswith(scoped)}}


def save_refusal(svc, sid: str, current: dict, merged: dict, inst) -> str:
    """Why a save of a node member's settings is refused ("" = fine). While its node runs, the section that changed
    file values give must render and pass `check` before the save commits. With the node stopped, `attach` checks it
    later."""
    rid = commands.own_rid(inst)
    owner = str(merged.get(instances.MEMBER_OF, "") or "") if sid == STACK_ID and rid else ""
    own = owner_record(svc) if owner and _file_values(merged) != _file_values(current) else None
    if own is None or own.get("rid") != owner:
        return ""
    block, why = _block(svc, owner, rid, overrides=_file_values(merged))
    why = why or check(svc, rid, block)
    return f"{sid}@{rid}: the interface would refuse these settings: {why}" if why else ""


def panel_refusal(svc, rid: str, section: dict) -> tuple[str, bool]:
    """A daemon panel save of `rid`, before it commits: (why the interface would refuse the `section` it gives, "" = it
    accepts it; whether `rid` owns the running node). ("", False) when `rid` is neither the running node's owner nor
    saved as its member."""
    own = owner_record(svc)
    owner = str(own.get("rid", "")) if own is not None else ""
    if not owner or (rid != owner and instances.member_of(svc, STACK_ID, rid) != owner):
        return "", False
    block, why = _block(svc, owner, rid, panel={rid: section})
    why = why or check(svc, rid, block)
    return (f"the interface would refuse these settings: {why}" if why else ""), rid == owner


def reload(svc, rid: str) -> str:
    """Bring a member's saved settings to the running node: render its section again, reload it and look for it in the
    node's interface list. When that is not confirmed, the previous section goes back and is reloaded; when that is not
    confirmed either, `teardown`. "" = reloaded, else what happened. The saved settings stay saved."""
    owner = instances.member_of(svc, STACK_ID, rid)
    old = reticulum_node.section_text(_node_file(svc).read_text(), rid)
    new, why = _block(svc, owner, rid)
    if why:
        return f"not reloaded: {why}"

    def _round(block):                                 # "" = reloaded and listed, else what the node said
        _write_block(svc, rid, block)
        res = node_rpc(svc, "reload_interface", reticulum_node.name(rid))
        if res.returncode != 0:
            return f"refused: {(res.stdout or res.stderr or '').strip()}".rstrip(": ")
        now = listed(svc)
        return ("" if rid in now else "reloaded, the node does not list it") if now is not None else \
            "reloaded, the node does not answer whether it runs"
    if not (first := _round(new)):
        return ""
    if not (second := _round(old)):
        return f"the new settings were not confirmed ({first}); the previous section is back and attached"
    kept = teardown(svc, rid, clear_intent=False)
    why = f"neither the new settings ({first}) nor the previous ones ({second}) were confirmed"
    return f"not verified: {why}; {kept} — it may still be live and stays tracked" if kept else \
        f"not connected: {why}; {reticulum_node.name(rid)} is gone from the node"


def after_save(svc, target: str, inst) -> list[str]:
    """The detail lines of a saved member's live reload (none when it is no live member), under the node lock and its radio's
    claim, which a live SET there holds: while one is held it stays saved, not reloaded."""
    from . import radio_start
    from .reslock import ResourceBusy
    rid = commands.own_rid(inst)
    if svc.stack_of(target) != STACK_ID or not rid or member_record(svc, rid) is None:
        return []
    try:
        with svc._keys_guard("reload", STACK_ID, [NODE_LOCK, "claim." + radio_start.claim_key(svc._paths, rid)]):
            why = reload(svc, rid)
    except ResourceBusy:
        return [f"  [member] {rid}: saved, not reloaded (the node or this radio is busy) — it applies at its next connect"]
    return [f"  [member] {rid}: " + (why or "reloaded live (no restart)")]


def save_join(svc, sid: str, inst) -> tuple[bool, str]:
    """Connect, step 1 (`lhpc stack start reticulum@<rid> --join`, the card's [Connect]): save `member_of` = the running
    owner, so the ordinary start of the instance joins the node (`joining`). (ok, why not)."""
    rid = commands.own_rid(inst)
    own = owner_record(svc)
    if sid != STACK_ID or not rid:
        return False, "--join connects a radio to the running Reticulum node: reticulum@<rid>"
    if own is None:
        return False, "Reticulum is not running: start it on one radio first (that radio owns the node)"
    if rid == own["rid"]:
        return False, f"{sid}@{rid} is the node's owner"
    try:
        _save_intent(svc, rid, own["rid"])
    except (OSError, ConfigError) as exc:
        return False, f"could not save {rid}'s membership: {exc}"
    return True, ""


def drop_join(svc, inst, saved_before: str) -> None:
    """After a Connect: a radio without a member record goes through `teardown`, its saved intent included; one with a
    record stays as it is, and so does one whose saved intent is what it was before this Connect (`saved_before`).
    While another operation holds the node lock only the intent goes, under the config lock; with that lock busy too,
    it stays. `reconcile` does not call this, so a member that fails there keeps its intent."""
    from .reslock import ResourceBusy
    if instances.member_of(svc, STACK_ID, commands.own_rid(inst)) == saved_before:
        return
    try:
        with svc._keys_guard("disconnect", STACK_ID, [NODE_LOCK]):
            if member_record(svc, inst.rid) is None:
                teardown(svc, inst.rid)
    except ResourceBusy:
        with contextlib.suppress(ConfigLockBusy), config_lock(svc._paths):
            if member_record(svc, inst.rid) is None:
                update_stack_config(svc._paths, STACK_ID, {instances.MEMBER_OF: ""}, inst=inst, hold_lock=False)
        svc._invalidate_config()


def listed_cached(svc):
    """`listed` with a page's short timeout, memoized for the request: the cards of a page share one answer."""
    return svc._request_memo(("reticulum-listed",), lambda: listed(svc, timeout=VIEW_TIMEOUT_S))


def member_entries(svc, band: str) -> list[dict]:
    """Home's entries for the member radios of `band`: the radios with a member record or a saved intent, one card each;
    `member` = {node, live, why}."""
    from . import daemon_control
    stack = svc.stack(STACK_ID)
    if stack is None:
        return []
    cand = []
    for r in (r for r in instances.radios.load(svc._paths).radios if r.band == band):
        rec, intent = member_record(svc, r.id), instances.member_of(svc, STACK_ID, r.id)
        if rec is not None or intent:
            cand.append((r.id, rec, rec[instances.MEMBER_OF] if rec is not None else intent))
    if not cand:
        return []                                       # no such radio on the band: the node is not asked
    own = owner_record(svc)
    lst = listed_cached(svc) if own is not None else None
    out = []
    for rid, rec, node in cand:
        live = rec is not None and lst is not None and rid in lst
        if live:
            why = ""
        elif own is None or own.get("rid") != node:
            why = f"the node on {node} is not running"
        elif lst is None:
            why = "the node does not answer"
        elif (instances.backend_of(svc, STACK_ID, _comp(svc), rid) == "daemon"
              and not daemon_control.read_view(svc._system, rid).ready):
            why = f"daemon@{rid} is not ready"
        else:
            why = "not attached — see the Reticulum log"
        out.append({"id": f"{STACK_ID}@{rid}", "sid": STACK_ID, "rid": rid, "name": stack.name, "main": stack.main,
                    "components": [], "multi_band": False, "ident": "", "license": stack.license,
                    "member": {"node": node, "live": live, "why": why}})
    return out


def members_signature(svc) -> str:
    """The dashboard signature's part for the members: each radio's saved intent and whether it has a member record. The
    node's RPC is not asked."""
    facts = [(r.id, instances.member_of(svc, STACK_ID, r.id), member_record(svc, r.id) is not None)
             for r in instances.radios.load(svc._paths).radios]
    return ",".join(f"{rid}>{intent}{'+' if rec else ''}" for rid, intent, rec in facts if intent or rec)


def owner_members(svc, rid: str) -> list[str]:
    """The radios that a Stop of the running node's owner `rid` disconnects; [] when `rid` does not own it."""
    own = owner_record(svc)
    if own is None or own.get("rid") != rid:
        return []
    life = svc._lifecycle()
    return sorted(r["rid"] for r in life.owned_records(NODE_ID, role=None) if r.get(instances.MEMBER_OF) == rid)
