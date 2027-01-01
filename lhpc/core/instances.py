"""Stack instances: a stack has one instance `<stack>@<rid>` on each radio radios_of gives, each with its radio's
paths and ports; a fixed-ports-only stack shares one set of ports."""
from __future__ import annotations

import contextlib
import dataclasses
import functools
import hashlib
import json
import re

from . import commands, platforms, radio_models, radios, resources


def stack_bands(stack) -> tuple:
    """The bands a stack can run on, from its manifest: a component's `bands`, else its components' fixed bands."""
    for c in stack.components:
        if c.bands:
            return tuple(c.bands)
    return tuple(sorted({c.band for c in stack.components if getattr(c, "band", "")}))


def radio_refusal(stack, radio, models=None, access: str = "") -> str:
    """Why `stack` may not START on `radio` ("" = it may): access "spi" drives the radio itself, so an SPI model
    only, or a model with one of its `backend` param's `spi_chips`, on SPI or USB; "daemon" (the default) reaches any
    radio through the daemon. `access`: the instance's (instances.access), else the stack's radio_access. `models`: the
    caller's one table snapshot."""
    if (access or stack.radio_access) != "spi":
        return ""
    model = (radio_models.load() if models is None else models).get(radio.model)
    who = stack.id if stack.radio_access == "spi" else f"{stack.id} with backend spi"
    if chips := spi_chips(stack):
        chip = getattr(model, "chip", "")
        return "" if chip in chips else (f"{who} drives {_chip_names(chips)} radios only, {radio.id} is an "
                                         f"{_chip_names([chip]) if chip else 'unknown'} radio")
    have = getattr(model, "transport", "")
    return "" if have == "spi" else f"{who} drives SPI radios only, {radio.id} is a {(have or 'unknown').upper()} radio"


BACKEND = "backend"          # a component's per-instance backend param (e.g. daemon | spi)


def spi_chips(stack) -> tuple:
    """The radio chips `stack`'s backend `spi` drives itself, on the SPI bus or a USB stick (its `backend` param's
    `spi_chips`); () when it drives any model on the SPI bus."""
    return next((p.spi_chips for c in stack.components for p in c.run_params if p.spi_chips), ())


def _chip_names(chips) -> str:
    return " or ".join("SX" + c[2:] for c in chips)


def keyed(comp) -> bool:
    """True when `comp` has entries made only for one backend (a `backend` key, `backend_depends` or `spi_chips`)."""
    return bool(comp.backend_depends or any(r.backend for r in comp.resources) or any(q.backend for q in comp.requires)
                or any(p.spi_chips for p in comp.run_params))


def for_backend(comp, backends):
    """`comp` as the backends `backends` (a set) run it: its unkeyed claims and requirements, the keyed ones of those
    backends, and their `backend_depends` before its depends_on. An unkeyed component is returned as is."""
    if not keyed(comp):
        return comp
    extra = backend_extra(comp, backends)
    return dataclasses.replace(
        comp, resources=tuple(r for r in comp.resources if not r.backend or r.backend in backends),
        requires=tuple(q for q in comp.requires if not q.backend or q.backend in backends),
        depends_on=tuple(dict.fromkeys((*extra, *comp.depends_on))), backend_depends=())


def on_radio(svc, comp, rid: str):
    """`comp` as it runs on radio `rid`, or without a radio ("") on the radios of the hardware list: a claim with
    `claims_if` and a requirement with `needs_if` are kept only when they name the transport of that radio (of one of
    them); all are kept when `transports` cannot tell."""
    if not any(r.claims_if for r in comp.resources) and not any(q.needs_if for q in comp.requires):
        return comp
    have = transports(svc, (rid,) if rid else None)
    if not have:
        return comp
    return dataclasses.replace(
        comp, resources=tuple(r for r in comp.resources if not r.claims_if or r.claims_if in have),
        requires=tuple(q for q in comp.requires if not q.needs_if or q.needs_if in have))


def transports(svc, rids=None) -> set:
    """The transports ("spi", or "usb" for a USB model) of the radios `rids` (None: every radio of the hardware list);
    empty when it lists none of them or one is of an unknown model."""
    models = radio_models.load()
    have = {getattr(models.get(r.model), "transport", "").split("-")[0]
            for r in radios.load(svc._paths, models).radios if rids is None or r.id in rids}
    return set() if "" in have else have


def _needed(svc, stack, comp) -> tuple:
    """The requirements of keyed `comp`, without a `needs_if` one whose transport none of the radios saved on its backend
    has (kept when `transports` cannot tell)."""
    if not any(q.needs_if for q in comp.requires):
        return comp.requires
    on = {r: backend_of(svc, stack.id, comp, r) for r in radios_of(stack, svc._paths)}
    have = {b: transports(svc, [r for r, saved in on.items() if saved == b]) for b in set(on.values())}
    return tuple(q for q in comp.requires if not q.needs_if or q.needs_if in (have.get(q.backend) or {q.needs_if}))


def backend_extra(comp, backends) -> list:
    """The component ids `comp`'s `backend_depends` adds for the backends `backends` (a set), in manifest order."""
    return [d for b, deps in comp.backend_depends if b in backends for d in deps]


def backend_of(svc, sid: str, comp, rid: str) -> str:
    """The backend instance `<sid>@<rid>` of keyed `comp` runs: its saved `backend`, else the static default (no
    radio, no file, an unreadable file or a value not among the choices: the static default; the start path fails
    closed on a bad file by itself). Saved config only: no reader reads the binary (backend_marker)."""
    from .config import ConfigError
    if not rid:
        return _saved_backend(svc, sid, comp, {})
    view = getattr(getattr(svc, "_snapshot_state", None), "first_start", None)
    if view and view[0] == (sid, rid):
        return view[1]                    # a start's dry run: what its apply saves first (first_start_view)
    try:
        return _saved_backend(svc, sid, comp, svc._stack_config_cached(sid, "", commands.Instance(rid)), rid)
    except (ConfigError, OSError):
        return _saved_backend(svc, sid, comp, {}, rid)


def radio_backend(svc, stack, rid: str) -> str:
    """How `<stack>@<rid>` reaches its radio: its keyed component's backend (meshtastic, reticulum, meshcore: daemon | spi),
    else the stack's radio_access."""
    comp = next((c for c in stack.components if keyed(c)), None)
    return (backend_of(svc, stack.id, comp, rid) if comp is not None else "") or stack.radio_access


def support_warnings(svc, sid: str, inst) -> list:
    """The start's `[warning]` lines from the platform support list: "<sid>: unsupported on x86_64 (needs SPI)" when
    this machine cannot run the instance's backend. Never a refusal; [] everywhere else."""
    stack = svc.stack(sid)
    if stack is None:
        return []
    why = platforms.unsupported(platforms.kernel_arch(svc._system.fs), sid,
                                radio_backend(svc, stack, commands.own_rid(inst)))
    return [f"{sid}: {why}"] if why else []


def device_reason(svc, stack, req) -> str:
    """Why a device requirement of `stack` (its backends in use) has no remedy on this machine: the support list's
    reason, plus the switch to the stack's daemon backend when it has one. "" when the device can exist here or `req`
    names no device. The install gate and the dependency report both read it, so they say the same."""
    if stack is None or not (req.check_file or "").startswith("/dev/"):
        return ""
    why = platforms.unsupported(platforms.kernel_arch(svc._system.fs), stack.id,
                                req.backend or radio_backend(svc, stack, ""))
    if not why:
        return ""
    daemon = any(p.name == BACKEND and "daemon" in p.choices for c in stack.components for p in c.run_params)
    return why + (f"; use the daemon backend: lhpc config {stack.id}@<rid> backend daemon" if daemon else "")


def warns_unsupported(install):
    """The service's `install`, whose result (plan or applied) ends with the support list's `[warning]` lines for
    each stack it covers that this machine cannot run (no instance yet: the stack's default backend). Never a
    refusal."""
    @functools.wraps(install)
    def wrapped(svc, stack_id=None, *args, **kwargs):
        res = install(svc, stack_id, *args, **kwargs)
        sids = [stack_id] if stack_id else [st.id for st in svc.stacks()]
        warns = [f"  [warning] {w}" for sid in sids for w in support_warnings(svc, sid, None)]
        return dataclasses.replace(res, details=[*res.details, *warns]) if warns else res
    return wrapped


def support_doctor_lines(svc) -> list:
    """The doctor's support-list findings for this machine (platforms.doctor_lines)."""
    return platforms.doctor_lines(platforms.kernel_arch(svc._system.fs))


def _stored_backend(svc, sid: str, comp, stored: dict):
    """(the `backend` param of `comp` or None, the value `stored` saves for it or None)."""
    prm = next((p for p in comp.run_params if p.name == BACKEND), None)
    if prm is None:
        return None, None
    count = sum(1 for c in svc.stack(sid).components for p in c.run_params if p.name == BACKEND)
    return prm, svc._resolve_stored(stored, "r", comp.id, BACKEND, count)[0]


MACHINE_ID = "/etc/machine-id"    # the box's identity, read through the injected System ({instance_mac})
BLUETOOTH = "/sys/class/bluetooth/hci0"   # meshtasticd's MAC source when its YAML sets none (PortduinoGlue getMacAddr)


def instance_mac(svc, rid: str) -> str:
    """`{instance_mac}` of radio `rid`: commands.instance_mac of the box's machine-id. r1 (and the TEMPLATE) on a host
    with Bluetooth gets "" and keeps that adapter's MAC, as meshtasticd takes it; without Bluetooth meshtasticd has no
    MAC and refuses to start, so r1 gets its own too. "" also when the machine-id is unread or missing."""
    fs = svc._system.fs
    if not commands.instance_index(rid) and fs.exists(BLUETOOTH):
        return ""
    return commands.instance_mac(fs.read_text(MACHINE_ID, 64).strip(), rid)


def backend_value(svc, sid: str, comp, p, inst):
    """File param `p`'s value from the backend instance `inst` of keyed `comp` runs (None: `p` follows no backend):
    `from_backend` = that backend's value (a `{rid}` socket names THIS radio; without one it is blank), `only_backend`
    on another backend = "" (the key is left out, config.omits)."""
    rid = commands.own_rid(inst)
    if getattr(p, "from_backend", ()):
        v = dict(p.from_backend).get(backend_of(svc, sid, comp, rid), "")
        return "" if "{rid}" in v and not rid else (inst.subst(v) if rid else commands.TEMPLATE.subst(v))
    if getattr(p, "only_backend", "") and p.only_backend != backend_of(svc, sid, comp, rid):
        return ""
    return None


def _saved_backend(svc, sid: str, comp, stored: dict, rid: str = "") -> str:
    """The backend a stack settings dict `stored` of radio `rid` gives keyed `comp`: its value when among the choices,
    else the static default (static_default); "" for a component without the param."""
    prm, val = _stored_backend(svc, sid, comp, stored)
    if prm is None:
        return ""
    return str(val) if str(val or "") in prm.choices else static_default(svc._paths, prm, rid)


def static_default(paths, prm, rid: str) -> str:
    """THE default of param `prm` on radio `rid` before anything is saved: its `spi_radio_default` when `rid` is an
    SPI-model radio, else its manifest default. Every reader of the default takes it from here (backend_of, the
    settings views and the overrides-only save), so they never disagree."""
    if prm.spi_radio_default and rid:
        row = next((r for r in radios.load(paths).radios if r.id == rid), None)
        if row is not None and getattr(radio_models.load().get(row.model), "transport", "") == "spi":
            return prm.spi_radio_default
    return prm.default


_MARKERS: dict = {}       # (path, needle) -> (st_mtime_ns, st_size, found)


def marker_ok(path, needle: str) -> bool:
    """`needle` is inside file `path` (a byte search in chunks, never a mapping a concurrent rewrite could fault, cached
    by the file's (st_mtime_ns, st_size)); a missing, empty or unreadable file is not ok."""
    try:
        st = path.stat()
        hit = _MARKERS.get((str(path), needle))
        if hit is not None and hit[:2] == (st.st_mtime_ns, st.st_size):
            return hit[2]
        found, want, tail = False, needle.encode(), b""
        with open(path, "rb") as fh:
            while not found and (chunk := fh.read(1 << 20)):
                found, tail = want in tail + chunk, (tail + chunk)[-len(want):]
    except OSError:
        return False
    _MARKERS[(str(path), needle)] = (st.st_mtime_ns, st.st_size, found)
    return found


def _marker_comp(stack):
    """The keyed component of `stack` that declares a `backend_marker`, else None."""
    return next((c for c in stack.components if keyed(c) and c.backend_marker), None) if stack is not None else None


def _marker_file(root, path: str):
    """The file `marker_path` names. In a venv (`<venv>/lib/python3*/...`) it is the one of the Python that the venv runs
    now: after a system upgrade the folder of the Python before it is still there, with an older or a newer build."""
    venv, sep, rest = path.partition("/lib/python3*/")
    return root / venv / "lib" / (root / venv / "bin/python").resolve().name / rest if sep else root / path


def _marker_present(svc, comp, backend: str) -> bool:
    """`backend`'s marker of `comp` is inside the file that `marker_path` names (a backend without a marker: True)."""
    needle = dict(comp.backend_marker).get(backend)
    return not needle or marker_ok(_marker_file(svc._paths.runtime_root, comp.marker_path), needle)


def first_start_backend(svc, sid: str, rid: str) -> str:
    """The backend the start of `<sid>@<rid>` saves first ("" = nothing to save): only for an instance that does not
    run and has NO saved `backend`, whose keyed component declares `backend_marker`: the param's default when the
    radio's static default is another one (an SPI-model radio) and the default's marker is in the binary. Otherwise
    the static default is what it reads, and that is never stored (overrides-only). The binary is read only here (for
    a start and for first_start_note) and in marker_refusal (the start path)."""
    from .config import ConfigError
    comp = _marker_comp(svc.stack(sid)) if rid else None
    if comp is None:
        return ""
    try:
        prm, val = _stored_backend(svc, sid, comp, svc._stack_config_cached(sid, "", commands.Instance(rid)))
    except (ConfigError, OSError):
        return ""                                 # a bad file: the start refuses on it by itself
    if prm is None or val is not None or f"{sid}@{rid}" in running_keys(svc, sid):
        return ""
    static = static_default(svc._paths, prm, rid)
    return prm.default if static != prm.default and _marker_present(svc, comp, prm.default) else ""


def first_start_note(svc, sid: str, prm, rid: str) -> str:
    """What the settings say beside the value of `prm`, a backend that is not saved ("" = the start runs the one shown)."""
    shown = getattr(prm, "spi_radio_default", "")
    first = first_start_backend(svc, sid, rid) if shown else ""
    return first and f"not saved: the next start takes {first}; to keep {shown}: lhpc config {sid}@{rid} {prm.name} {shown}"


@contextlib.contextmanager
def first_start(svc, sid: str, inst, apply: bool):
    """A start's backend step for `<sid>@<inst.rid>`: the apply saves first_start_backend's value through the
    per-instance save; a dry run reads that value (first_start_view) and writes nothing. Then the marker refusal and
    radio_start.direct_refusal on the backend it runs. Yields the refusal (an ActionResult) or None; the start runs inside the block."""
    from . import radio_start
    from .service_base import ActionResult
    rid = commands.own_rid(inst)
    first = first_start_backend(svc, sid, rid)
    with first_start_view(svc, sid, rid, first) if first and not apply else contextlib.nullcontext():
        res = save_each(svc, sid, [(inst, {BACKEND: first}, {})]) if first and apply else None
        why = "" if res is not None and not res.ok else (
            marker_refusal(svc, sid, rid) or radio_start.direct_refusal(svc, svc.stack(sid), rid))
        yield (ActionResult(False, f"Refusing to start: {res.summary}", details=res.details) if res is not None
               and not res.ok else ActionResult(False, f"Refusing to start: {why}") if why else None)


@contextlib.contextmanager
def first_start_view(svc, sid: str, rid: str, backend: str):
    """While a start's dry run runs: backend_of(`<sid>@<rid>`) reads `backend`, what its apply saves first, so the
    plan shows what the apply does; nothing is written. Thread-local (Waitress threads share the service); the
    snapshot memo is dropped on entry and exit so no view leaks into another read."""
    st = svc._snapshot_state
    svc.invalidate_snapshot()
    st.first_start = ((sid, rid), backend)
    try:
        yield
    finally:
        st.first_start = None
        svc.invalidate_snapshot()


def marker_refusal(svc, sid: str, rid: str) -> str:
    """Why `<sid>@<rid>` may not start on its backend ("" = it may): that backend's `backend_marker` is not inside the
    component's `marker_path` file (the component's `marker_note` says what is needed)."""
    comp = _marker_comp(svc.stack(sid)) if rid else None
    if comp is None:
        return ""
    b = backend_of(svc, sid, comp, rid)
    return "" if _marker_present(svc, comp, b) else f"{sid}@{rid}: backend {b} needs {comp.marker_note}"


def backend_save_refusal(svc, sid: str, current: dict, merged: dict, inst) -> str:
    """Why a save of `<sid>@<rid>`'s settings (`current` -> `merged`, read under the config lock) must be refused
    ("" = fine): a changed `backend` while that instance runs (it takes effect at its next start, so what runs and
    what is saved never differ), or `spi` on a radio it does not drive (radio_refusal)."""
    stack, rid = svc.stack(sid), commands.own_rid(inst)
    comp = next((c for c in stack.components if keyed(c)), None) if stack is not None and rid else None
    if comp is None:
        return ""
    new = _saved_backend(svc, sid, comp, merged, rid)
    if new == _saved_backend(svc, sid, comp, current, rid):
        return ""
    if f"{sid}@{rid}" in running_keys(svc, sid):
        return (f"{sid}@{rid} runs: its backend changes at its next start — stop {sid}@{rid} first "
                f"(lhpc stack stop {sid}@{rid})")
    radio = next((r for r in radios.load(svc._paths).radios if r.id == rid), None)
    why = radio_refusal(stack, radio, None, new) if radio is not None else ""
    return f"{sid}@{rid}: {why}: keep backend = daemon" if why else ""


def in_use(svc, stack, comp) -> set:
    """The backends keyed `comp` of `stack` is configured with: those of every instance (radios_of), the default
    when it has none: what the install, deps and doctor readers count."""
    return {backend_of(svc, stack.id, comp, r) for r in radios_of(stack, svc._paths)} or {backend_of(svc, stack.id, comp, "")}


def live(svc, stack, comp) -> set:
    """The backends keyed `comp` of `stack` runs with now: those of its running instances (verified launch records),
    else in_use."""
    return {backend_of(svc, stack.id, comp, r) for r in recorded(svc, stack.id)} or in_use(svc, stack, comp)


def stacks_in_use(svc) -> tuple:
    """The stacks as configured: each backend-keyed component with the backends its instances use (in_use)."""
    return tuple(stack_as(svc, s, in_use) for s in svc.stacks())


def stack_as(svc, stack, which):
    """`stack` with each keyed component through for_backend(comp, which(svc, stack, comp)) (`which`: in_use or live)
    and its requirements through _needed; the stack itself when none is keyed."""
    if stack is None or not any(keyed(c) for c in stack.components):
        return stack
    return dataclasses.replace(stack, components=tuple(
        for_backend(dataclasses.replace(c, requires=_needed(svc, stack, c)), which(svc, stack, c)) if keyed(c) else c
        for c in stack.components))


def access(svc, stack, rid: str) -> str:
    """How instance `<stack>@<rid>` reaches its radio: "spi" (drives it itself: the stack's radio_access, or a
    backend-keyed component saved as `backend = spi`) or "daemon"."""
    if stack.radio_access == "spi":
        return "spi"
    comp = next((c for c in stack.components if keyed(c)), None)
    return "spi" if comp is not None and backend_of(svc, stack.id, comp, rid) == "spi" else "daemon"


def eligible(stack, svc, rids=None, models=None) -> tuple:
    """The radios of `rids` (default radios_of) `stack` may be STARTED on: what offers, Start selects and suggestions
    read. What runs and what a Stop reaches stay radios_of and the running keys. An "spi" instance needs the radio's
    row."""
    if stack is None:
        return () if rids is None else tuple(rids)
    rids = radios_of(stack, svc._paths) if rids is None else tuple(rids)
    acc = {r: access(svc, stack, r) for r in rids}
    if "spi" not in acc.values():
        return rids
    rows, models = {r.id: r for r in radios.load(svc._paths).radios}, radio_models.load() if models is None else models
    return tuple(r for r in rids if r in rows and not radio_refusal(stack, rows[r], models, acc[r]))


def fixed_band(stack) -> str:
    """The one band of a fixed-band stack (no component declares `bands`, and it has exactly one band: meshcom,
    meshcore, chat), else "". Such a stack has no band to choose, so its launch records carry none: one means this."""
    bands = stack_bands(stack)
    return bands[0] if len(bands) == 1 and not any(c.bands for c in stack.components) else ""


def fixed_ports_only(stack) -> bool:
    """The stack has TCP listeners and every one has a fixed port (no `{port` template), so one set of ports serves
    whichever radio it runs on."""
    eps = [e for c in stack.components for e in c.endpoints if e.kind == "tcp"]
    return bool(eps) and not any("{port" in (getattr(e, "address_template", "") or "") for e in eps)


NODE_OWNER, MEMBER_OF = "node_owner", "member_of"   # a one-node stack's launch records: its owner, a member's owner rid


def recorded_radio(paths, sid: str, rids) -> str:
    """The radio of one-node stack `sid`'s owner among `rids`: its launch record that says `node_owner` (the ownership
    records as written; their pids are verified by every reader that acts on a process), in any record order; a
    member's record (`member_of`) never names it. "" without one."""
    from .lifecycle import Lifecycle
    recs = Lifecycle(paths, (), None, None).owned_inventory()[0]
    return next((r["rid"] for r in recs if r.get("stack") == sid and r.get("rid") in rids and r.get(NODE_OWNER) is True),
                "")


def member_of(svc, sid: str, rid: str) -> str:
    """The owner rid `<sid>@<rid>`'s saved intent names (`member_of` in its own settings); "" for none, an unknown
    stack, a stack that is not fixed-ports-only, no radio, or an unreadable file."""
    from .config import ConfigError
    stack = svc.stack(sid)
    if stack is None or not fixed_ports_only(stack) or not rid:
        return ""
    try:
        return str(svc._stack_config_cached(sid, "", commands.Instance(rid)).get(MEMBER_OF, "") or "")
    except (ConfigError, OSError):
        return ""


def node_members(svc, sid: str, owner: str) -> tuple:
    """The instances intended as members of the node owned by `owner`: the radios `sid` may start on
    now (eligible: enabled, its bands, its backend allowed on the radio) whose saved member_of is `owner`, in rid
    order, never `owner` itself."""
    stack = svc.stack(sid)
    if stack is None or not fixed_ports_only(stack):
        return ()
    bands = {r.id: r.band for r in radios.load(svc._paths).radios}
    return tuple(commands.Instance(r, band=bands[r]) for r in eligible(stack, svc)
                 if r != owner and member_of(svc, sid, r) == owner)


def start_rids(svc, sid: str, inst) -> list:
    """The radios a start of `<sid>@<rid>` puts to use: its own and, for the owner of a node, those of its members (on the
    owner's band: a node runs on one); none without a radio."""
    rid = commands.own_rid(inst)
    return [rid, *(m.rid for m in node_members(svc, sid, rid))] if rid else []


def radios_of(stack, paths, disabled: str = "") -> tuple:
    """The radios a stack has an instance on: every enabled radio of its bands (any radio for a stack without bands),
    in rid order. `disabled`: a disabled radio counted as enabled."""
    if stack is None:
        return ()
    bands = stack_bands(stack)                     # a stack without bands runs on every radio
    return tuple(r.id for r in sorted((r for r in radios.load(paths).radios
                                       if (r.enabled or r.id == disabled) and (not bands or r.band in bands)),
                                      key=lambda r: commands.rid_number(r.id)))


# ---- addressing an instance -------------------------------------------------------------------

def resolve(svc, target: str):
    """`<stack>@<rid>` -> (stack id, its instance, the radio's band, ""), or (stack id, None, "", why) when it cannot
    be started (see `copy_of`; a disabled radio's instance comes back WITH its why). A target without "@" ->
    (target, None, "", "")."""
    if not isinstance(target, str) or "@" not in target:
        return target, None, "", ""
    sid, _, rid = target.partition("@")
    if not rid:
        return sid, None, "", f"{sid}@ names no radio: use {sid}@<rid>"
    inst, why = copy_of(svc, sid, rid)
    return sid, inst, inst.band if inst is not None else "", why



def radios_able(svc, sid: str, band: str = "") -> list:
    """The enabled radios of `sid`'s bands (on `band` when given), by rid order (radios_of)."""
    rows = {r.id: r.band for r in radios.load(svc._paths).radios}
    return [r for r in radios_of(svc.stack(sid), svc._paths) if not band or rows.get(r) == band]


def one_radio(svc, sid: str, band: str) -> tuple:
    """(rid, "") of the one radio of `band` able to run `sid` (eligible), else ("", why): none or several is refused,
    never one picked."""
    rids = list(eligible(svc.stack(sid), svc, radios_able(svc, sid, band)))
    if len(rids) == 1:
        return rids[0], ""
    return "", (f"no radio on {band} MHz runs '{sid}'" if not rids else
                f"'{sid}' runs on {', '.join(rids)} ({band} MHz): name the radio, {sid}@<rid>")


def can_run_on(svc, stack) -> list:
    """The enabled radios `stack` can run on, by rid order: those of its bands (any band for a stack without one)."""
    return list(radios_of(stack, svc._paths))


def running_keys(svc, sid: str) -> list:
    """`<sid>@<rid>` of each running instance of the stack, by rid order: by its verified ownership record's radio or
    its own argv token (instance_processes)."""
    rids = recorded(svc, sid) | {rid for s, rid, _c, _p in instance_processes(svc, svc._system.procfs.cmdlines())
                                 if s == sid and rid}
    return [f"{sid}@{r}" for r in sorted(rids, key=commands.rid_number)]


def lacks_rid(svc, target: str, verb: str) -> bool:
    """A bare `<stack>` (or component) with a radio to name: its refusal is a usage error (`<stack>@<rid>`)."""
    sid = target if svc.stack(target) is not None else (svc.stack_of(target) or "")
    stack = svc.stack(sid) if sid else None
    return "@" not in target and stack is not None and bool(
        (verb in ("stop", "restart", "kill") and running_keys(svc, sid)) or eligible(stack, svc))


def running_insts(svc, sid: str):
    """The running instances of `sid` when that is known in full: every running key resolves to its instance and no
    process of the stack runs unclaimed (`unclaimed`). Otherwise None, unknown (none told, a key that does not
    resolve, an unclaimed process), never a partial set."""
    told, stack, table = [copy_of(svc, sid, k.partition("@")[2])[0] for k in running_keys(svc, sid)], svc.stack(sid), \
        svc._system.procfs.cmdlines()
    procs = instance_processes(svc, table)
    whole = told and all(told) and not any(c.process and unclaimed(svc, c, table, procs) for c in (stack.components if stack else ()))
    return told if whole else None



def listener_insts(svc, stack, running, started: bool, live_ports=()) -> tuple:
    """(configured, evidence): the instances whose listeners the Home box reads, running or not. Configured, one per
    rid in rid order at its saved ports (with_bases): stored_insts, the stack's instances, saved_insts and `running`
    (None: unknown). Evidence, at the ports they were seen on: observed_insts (`live_ports`) and launched_insts. None
    (the radio-less read) is added to configured when there is neither, or when a started stack's running set is
    unknown."""
    evidence = observed_insts(stack, live_ports) + launched_insts(svc, stack.id)
    configured = [with_bases(svc, stack.id, i) for i in sorted(
        {i.rid: i for i in (*stored_insts(svc, stack.id), *commands.stack_instances(stack, svc._paths),
                            *filter(None, saved_insts(svc, stack.id)), *(running or ()))}.values(), key=rid_order)]
    return configured + ([None] if not (configured or evidence) or (started and running is None) else []), evidence


def represented(rows) -> set:
    """The listeners Home's rows show: a raw row its (component, port); a proxied page row (`posture`) its proxy
    ("proxy", port) while that listens; a page row without a proxy its direct upstream (component, `direct_port`)."""
    out = set()
    for r in rows:
        if r["kind"] == "port":
            out.add((r["component"], r["port"]))
        elif r.get("posture"):
            out |= {("proxy", str(r["port"]))} if r["live"] else set()
        elif r.get("direct_port"):
            out.add((r["component"], r["direct_port"]))
    return out


def off_list_page_rows(svc, stk, configured, page_rows, snap, fw_status) -> list:
    """The page rows of a configured radio that has no page row now (disabled, removed from the hardware list, or of
    another band), only for a live listener the listed page rows do not show (their proxies and upstreams);
    `radio_off` says which."""
    from .model import web_pages
    off = [i for i in configured if i is not None and i.rid not in {p["rid"] for p in page_rows}]
    if not off:
        return []
    hw = {r.id: r for r in radios.load(svc._paths).radios}
    shown = represented(page_rows) | {(p["component"], p["direct_port"]) for p in page_rows if p.get("direct_port")}
    out = []
    for page in web_pages(stk, instances=off, paths=svc._paths):
        r = {**svc._dashboard_web_row(stk, page, snap, fw_status), "comp_state": ""}
        mine = {k for k in represented([r]) if k[0] == "proxy" or r["direct_scope"] not in ("absent", None, "")}
        if mine - shown:
            shown |= mine
            rad = hw.get(r["rid"])
            out.append({**r, "radio_off": "removed" if rad is None else "disabled" if not rad.enabled
                        else "on another band"})
    return out


def listener_rows(svc, stk, comps, snap, fw_status, get_argvs, pages, configured, evidence, page_rows) -> list:
    """The raw rows of one stack's Home box: a configured instance's row for every raw endpoint, at its saved ports;
    then an evidence instance's row for each raw or client endpoint, kept only for a live listener not yet shown by a
    radio's row or a page row (`represented`). In the box's order: by endpoint, then by radio."""
    eps = [(n, comp, ep) for n, (comp, ep) in enumerate((c, e) for c in stk.components for e in c.endpoints)
           if svc._is_raw_endpoint(ep) or (getattr(ep, "client", False) and ":" in ep.address)]

    def one(comp, ep, i):
        return svc._dashboard_port_row(stk, comp, ep, snap, fw_status, comp_state=comps.get(comp.id),
                                       get_argvs=get_argvs, inst=i, pages=pages)
    own = [(n, i, one(comp, ep, i)) for n, comp, ep in eps if svc._is_raw_endpoint(ep) for i in configured]
    shown = represented([r for _n, i, r in own if i is not None] + list(page_rows))   # a fallback names no radio
    seen = []
    for n, comp, ep in eps:
        for i in evidence:
            r = one(comp, ep, i)
            if r["live_scope"] != "absent" and (r["component"], r["port"]) not in shown:
                shown.add((r["component"], r["port"]))          # two evidence radios on one port: one row
                seen.append((n, i, r))
    return [r for _n, _i, r in sorted(own + seen, key=lambda t: (t[0], rid_order(t[1])))]


def launched_insts(svc, sid: str) -> list:
    """rN at the bases its launch recorded ("bases", lifecycle._observe_and_record), for each verified owned launch of
    `sid`, started or not: a listener left on an earlier saved port. A record without "bases" or with a bad one adds
    none; {} is a launch at the defaults. verify_owned runs only for such
    a record of `sid`."""
    life, out = svc._lifecycle(), {}
    recs = svc._request_memo(("owned-inventory",), life.owned_inventory)[0]
    for rec in recs:
        if rec.get("role") or not commands.is_rid(rec.get("rid")) or "bases" not in rec \
                or (rec.get("stack") or svc.stack_of(rec.get("component", ""))) != sid:
            continue
        bases = _record_bases(rec["bases"])
        if bases is not None and life.verify_owned(rec)[0]:
            out[(rec["rid"], tuple(sorted(bases.items())))] = commands.Instance(rec["rid"], bases=bases)
    return sorted(out.values(), key=rid_order)


def _record_bases(raw) -> dict | None:
    """A launch record's {"<base>": <port>} as {base: port}, or None when any entry is not two ports (1024..65535)."""
    if not isinstance(raw, dict):
        return None
    out = {}
    for k, v in raw.items():
        if not (isinstance(k, str) and k.isascii() and k.isdigit() and isinstance(v, int) and not isinstance(v, bool)
                and 1024 <= int(k) <= 65535 and 1024 <= v <= 65535):
            return None
        out[int(k)] = v
    return out


def rid_order(inst) -> int:
    """r1, r2, ... r10: the box's order; no radio last."""
    return commands.rid_number(commands.own_rid(inst)) if commands.own_rid(inst) else 1 << 30


def stored_insts(svc, sid: str) -> list:
    """rN for each `config/stacks/<sid>@rN.toml` on disk and each saved page proxy `<page>@rN` of `sid` ([stackweb]),
    whatever the hardware list holds now. Listed no-follow: a link is not a settings file."""
    import os

    from .model import web_pages
    from .paths import PathContainmentError
    try:
        with os.scandir(svc._paths.under("config", "stacks")) as it:
            names = [e.name for e in it if e.is_file(follow_symlinks=False)]
    except (OSError, PathContainmentError):
        names = []
    rids = {n[len(sid) + 1:-len(".toml")] for n in names if n.startswith(f"{sid}@") and n.endswith(".toml")}
    pages = {p.page_id for p in web_pages(svc.stack(sid), instances=[None])} if svc.stack(sid) is not None else set()
    rids |= {k.partition("@")[2] for k in svc.config().stackweb if k.partition("@")[0] in pages}
    return [commands.Instance(r) for r in sorted(rids) if commands.is_rid(r)]


def observed_insts(stack, live_ports) -> list:
    """rN for each live port that is rN's own port of one of `stack`'s templated endpoints (commands.rid_port read
    backwards from r1's), by rid: a listener left with no radio to name it still gets its own row."""
    rids = set()
    for e in (e for c in stack.components for e in c.endpoints if getattr(e, "address_template", "")):
        base = commands.Instance("r1").subst(e.address_template).rsplit(":", 1)[-1]
        if base.isdigit():
            rids |= {f"r{(p - int(base)) // commands.PORT_STEP + 1}" for p in live_ports if isinstance(p, int)
                     and 0 <= p - int(base) < commands.PORT_STEP * commands.PORT_RADIOS and (p - int(base)) % commands.PORT_STEP == 0}
    return [commands.Instance(r) for r in sorted(rids, key=commands.rid_number)]


def recorded(svc, sid: str) -> set:
    """The radios `sid`'s running instances were launched on, by their verified launch records: a running instance
    keeps its radio, whatever the hardware list says now."""
    return set(recorded_bands(svc, sid))


def recorded_bands(svc, sid: str) -> dict:
    """{rid: the band it was launched on} of `sid`'s running instances, by their verified launch records, not the
    hardware row as it reads now. A record without a band: the one band of a fixed-band stack (`fixed_band`), else
    ""; records of one rid that disagree: ""."""
    life, out = svc._lifecycle(), {}
    stack = svc.stack(sid)
    fixed = fixed_band(stack) if stack is not None else ""
    for rec in life.owned_inventory()[0]:
        if commands.is_rid(rec.get("rid")) and not rec.get("role") and (rec.get("stack") or svc.stack_of(rec.get("component", ""))) == sid \
                and life.verify_owned(rec)[0]:
            band = str(rec.get("band") or "") or fixed
            out[rec["rid"]] = band if out.setdefault(rec["rid"], band) == band else ""   # records that disagree: ""
    return out



def named(svc, target: str, inst=None, band: str = "") -> str:
    """`<target>@<rid>` for a command lhpc suggests: the instance's radio, else the one candidate: the band's one
    enabled radio when a band is given, else the stack's one running instance, else (none running) the one radio it
    can run on. With several candidates, or none, it keeps `<target>@<rid>` for the operator to fill in. A target
    that already names its radio is kept."""
    if not isinstance(target, str) or "@" in target:
        return target
    sid = target if svc.stack(target) is not None else (svc.stack_of(target) or "")
    stack = svc.stack(sid) if sid else None
    cands = ([inst.rid] if commands.own_rid(inst) else [] if stack is None else
             [r.id for r in radios.load(svc._paths).radios if r.enabled and r.band == band] if band else
             [k.partition("@")[2] for k in running_keys(svc, sid)] or can_run_on(svc, stack))
    return f"{target}@{cands[0] if len(cands) == 1 else '<rid>'}"


def instance_pids(svc, sid: str, inst, comp_id: str, get_argvs, pids) -> list:
    """Those of `pids` (component `comp_id`'s) that instance `inst` runs (instance_processes over the caller's one
    cmdline table, `get_argvs`: a callable or the table); all of them without an instance."""
    if inst is None or not pids:
        return list(pids)
    table = get_argvs() if callable(get_argvs) else (get_argvs or {})
    procs = svc._request_memo(("instance-processes",), lambda: instance_processes(svc, table))   # once per render
    return [p for s, r, c, p in procs if (s, r, c) == (sid, inst.rid, comp_id) and p in pids]


def save_each(svc, sid: str, items, **kw):
    """Save each (instance, values, previous values) of stack `sid` in order (svc.save_config_bundle(.., inst=i, **kw)).
    A write that is refused or raises restores every instance written before it (restore_each) and is returned, naming
    each instance it could not restore. No item: nothing to write, ok."""
    from .service_base import ActionResult
    done, r = [], ActionResult(True, "")
    for inst, values, previous in items:
        r = _save_one(svc, sid, inst, values, kw)
        if not r.ok:
            left = restore_each(svc, sid, done, **kw)
            return ActionResult(False, r.summary + (f" (not restored: {', '.join(left)})" if left else ""), details=r.details)
        done.append((inst, previous))
    return r


def restore_each(svc, sid: str, pairs, **kw) -> list:
    """Put each (instance, previous values) of stack `sid` back, best effort, latest first: the instance keys whose
    restore was refused or raised."""
    return [key(sid, i) for i, prev in reversed(list(pairs)) if not _save_one(svc, sid, i, prev, kw).ok]


def _save_one(svc, sid: str, inst, values, kw):
    """One instance's save, a refusal named by its instance; an exception is its refusal (the caller restores what was
    written before). A failed save leaves its own file as it was: the commit is one journalled transaction that rolls
    every target back (config._apply_config_transaction_locked)."""
    from .service_base import ActionResult
    try:
        r = svc.save_config_bundle(sid, values=values, inst=inst, **kw)
    except Exception as exc:                             # any failure of one write is that write's refusal
        return ActionResult(False, f"{key(sid, inst)}: {exc}")
    return r if r.ok else ActionResult(False, f"{key(sid, inst)}: {r.summary}", details=r.details)


def launch_bands(svc, sid: str) -> set:
    """The launch bands of the running keys, from recorded_bands. Empty when there are no keys or any band is unknown:
    never a partial set."""
    told = recorded_bands(svc, sid)
    keys = {k.partition("@")[2] for k in running_keys(svc, sid)}
    return set() if not keys or any(not told.get(r) for r in keys) else {told[r] for r in keys}


def stop_keys(svc, sid: str) -> list:
    """A stack-wide remedy's instances: every running one; none when none runs."""
    return running_keys(svc, sid)


def holder_keys(svc, blocker: dict) -> list:
    """The instances holding a resource blocker: the one its claim's radio names (`loraham.radio.r2` -> daemon@r2),
    else the holder's running instance on the radio a same-radio blocker shares (`rid`), else every running instance
    of the holder on the claim's band, else the holder with `<rid>` for the operator to fill in."""
    sid = blocker.get("holder_stack", "")
    if m := re.search(rf"\.({commands.RID_PATTERN})$", str(blocker.get("resource", ""))):
        return [f"{sid}@{m.group(1)}"]
    if (rid := blocker.get("rid", "")) and f"{sid}@{rid}" in running_keys(svc, sid):
        return [f"{sid}@{rid}"]
    on = {r.id for r in radios.load(svc._paths).radios if r.band == blocker.get("band", "")}
    return [k for k in running_keys(svc, sid) if k.partition("@")[2] in on] or [f"{sid}@<rid>"]


def way_out(svc, holder: str, resource: str, band: str, rid: str = "") -> str:
    """A blocked start's way out: stop `holder`'s instances on `resource` (a radio claim: holder_keys; a key that
    names a radio, `voice.ui-r1`: that instance if it runs, else the stack; other keys: every running instance, else
    the stack), or, for a radio, use another radio."""
    sid = svc.stack_of(holder) or ""
    radio = resource.startswith("loraham.radio.")
    run, own = ([] if radio else stop_keys(svc, sid)), re.search(rf"[.-]({commands.RID_PATTERN})$", resource)
    keys = (holder_keys(svc, {"holder_stack": sid, "resource": resource, "band": band, "rid": rid}) if radio
            else ([k for k in run if k == f"{sid}@{own.group(1)}"] or [sid]) if own else run) or [sid]
    return f"stop {' and '.join(keys)}" + (" or use another radio" if radio else "")


def holder_stops(svc, blockers, daemon_sid: str) -> list:
    """The instances a start's stop_owners stops, in its order: the app holders first, then the daemon's radios;
    exactly the holders (holder_keys), a `<rid>` template only for a holder no other blocker names."""
    keys = dict.fromkeys(k for bl in sorted(blockers, key=lambda bl: bl["holder_stack"] == daemon_sid)
                         for k in holder_keys(svc, bl))
    known = {k.partition("@")[0] for k in keys if not k.endswith("@<rid>")}
    return [k for k in keys if not (k.endswith("@<rid>") and k.partition("@")[0] in known)]


def marker_keys(svc, target: str, inst=None) -> list:
    """The restart-required markers a start or stop of `target` satisfies: a radio's daemon its own `daemon@<rid>`,
    the whole daemon its own and every listed radio's, any other target its instance key."""
    if target != (svc.stack_of(svc.DAEMON_ID) or "daemon"):
        return [key(target, inst)]
    if commands.own_rid(inst):
        return [f"{target}@{inst.rid}"]
    return [target, *(f"{target}@{r.id}" for r in radios.load(svc._paths).radios)]


def parse_target(svc, target: str, verb: str = "start"):
    """The target of an operator entry: `<stack>@<rid>` (or `<component>@<rid>`: its stack's instance) -> (the stack
    or component id, Instance, its radio's band, ""), or (that id, None, "", why). A bare `<stack>` is refused with
    the radios it may start on ("kiss can run on r1 or r3: use kiss@r1 or kiss@r3"), one radio included; a bare stop,
    restart or kill of a running stack names its running instances. A disabled radio's instance comes back with its
    why (copy_of)."""
    name, at, rid = target.partition("@") if isinstance(target, str) else ("", "", "")
    sid = name if svc.stack(name) is not None else (svc.stack_of(name) or "")
    stack = svc.stack(sid) if sid else None
    if stack is None:
        return name, None, "", f"unknown stack or component {name!r}"
    out = parse_instance(svc, stack, name, at, rid, verb)
    return (name, *out[1:])


def parse_instance(svc, stack, name: str, at: str, rid: str, verb: str):
    """parse_target's rule for `name` (a stack or one of its components) of `stack`."""
    sid = stack.id
    if not at and verb in ("stop", "restart", "kill") and (run := running_keys(svc, sid)):
        named = [f"{name}@{k.partition('@')[2]}" for k in run]
        return sid, None, "", f"{name} runs as {' and '.join(named)}: name one ({named[0]})"
    if not at:
        can = eligible(stack, svc)
        if not can:
            return sid, None, "", f"{name} can run on no enabled radio of the hardware list: add one on the Hardware page"
        return sid, None, "", (f"{name} can run on {' or '.join(can)}: use " + " or ".join(f"{name}@{r}" for r in can))
    if not rid:                                  # `kiss@`: no radio named, refused
        return sid, None, "", f"{name}@: name a radio ({name}@<rid>)"
    run = recorded(svc, sid)
    inst, why = copy_of(svc, sid, rid, run=run)
    if inst is None and why.endswith("is not in the hardware list"):
        state = radios.load(svc._paths)
        if state.kind == radios.ABSENT:          # no hardware list: its reason and next step
            from . import radio_daemon
            t = radio_daemon._unstartable(state, radio_daemon.old_config_text(svc._paths))
            why = f"{name}@{rid}: {t.reason} (next: {t.next_command})"
        else:
            why = f"{name}@{rid}: {rid or '(no radio)'} is not in the hardware list"
    return sid, inst, inst.band if inst is not None else "", why



def radio_band(svc, target: str, inst, band: str = "") -> tuple:
    """An instance runs on its radio's band -> (band, why): a `<stack>@<rid>` takes its radio row's band, resolved by
    the rid, never a band the caller or the instance carries; without a row it is refused ("rN is not in the hardware
    list"). Without a radio the caller's band is kept."""
    if inst is None or not inst.rid:
        return band, ""
    row = next((r for r in radios.load(svc._paths).radios if r.id == inst.rid), None)
    return (row.band, "") if row is not None else ("", f"{target}@{inst.rid}: {inst.rid} is not in the hardware list")


def radio_changed(svc, target: str, inst, band: str) -> str:
    """Why a start that began on `band` is refused now: its radio was removed or is on another band; "" = neither."""
    now, why = radio_band(svc, target, inst, band)
    return why or (f"{target}@{inst.rid}: {inst.rid} runs on {now} MHz now" if band and now != band else "")


def removed_radio(svc, target: str, inst) -> str:
    """Why a save for `<target>@<rid>` is refused: a valid hardware list does not name the radio (it was removed while
    the save waited); "" = it does, or there is no valid list to ask."""
    state = radios.load(svc._paths)
    rid = commands.own_rid(inst)
    return (f"{target}@{rid}: {rid} is not in the hardware list"
            if rid and state.kind == radios.VALID and rid not in {r.id for r in state.radios} else "")


def no_radio(svc, sid: str, inst) -> str:
    """Why a save of stack `sid`'s settings for `inst` (saved_inst) is refused: without a radio they would go into a file
    that no instance reads; "" = `inst` has its radio."""
    if commands.own_rid(inst):
        return ""
    state = radios.load(svc._paths)
    return ("choose the radio hardware first" if state.kind == radios.ABSENT else
            f"the hardware list is not valid: {'; '.join(state.reasons)}" if state.kind == radios.INVALID else
            f"{sid} can run on no enabled radio of the hardware list: add or enable one on the Hardware page")


def key(target: str, inst) -> str:
    """The one instance-key formatter: `<target>@<rid>`; `<target>` only without a radio (the manifest's template)."""
    return f"{target}@{inst.rid}" if inst is not None and inst.rid else target



def keys(svc, sid: str) -> list:
    """The stack's instance keys, one per radio it has (`key`)."""
    return [key(sid, i) for i in commands.stack_instances(svc.stack(sid), svc._paths)]



def instance_processes(svc, table: dict) -> list:
    """[(sid, rid, component, pid)], sorted, of each process an instance runs: a verified record with its radio, or an
    instance's own argv token in `table` (the caller's one cmdline table)."""
    from .probes.process import matches
    life, out = svc._lifecycle(), set()
    for rec in life.owned_inventory()[0]:
        if commands.is_rid(rec.get("rid")) and not rec.get("role") and life.verify_owned(rec)[0]:   # a post runner is no instance process
            cid = rec.get("component", "")
            out.add((rec.get("stack") or svc.stack_of(cid) or "", rec["rid"], cid, rec["pid"]))
    # an instance without a record: its own token, rendered only for a component a process matches (a token narrows
    # a spec match)
    live = {comp.id for stk in svc.stacks() for comp in stk.components
            if comp.process is not None and any(matches(comp.process, a, None) for a in table.values())}
    every = [(stk, inst) for stk in svc.stacks() if any(c.id in live for c in stk.components)
             for inst in commands.stack_instances(stk, svc._paths)]
    bands = {r.id: r.band for r in radios.load(svc._paths).radios} if every else {}
    for stk, inst in every:
        for comp in stk.components:
            tok = _token(svc, comp, inst, bands.get(inst.rid, "")) if comp.id in live else None
            if tok is not None:
                out.update((stk.id, inst.rid, comp.id, p) for p, a in table.items() if matches(comp.process, a, tok))
    return sorted(out)




def copy_of(svc, sid: str, rid: str = "", band: str = "", run=None):
    """The stack instance -> (Instance, why); (None, why) when there is none.
    `<sid>@<rid>`: an explicit band that contradicts its radio row is refused. A disabled radio's
    instance comes back with its why. Without `rid`: the operation band (svc.operation_band, else a fixed-band stack's
    one band) and, on it, the radio the stack runs on by its launch record, else the band's first enabled one
    (band_radio). `run` is the caller's recorded() snapshot when it has one."""
    stack = svc.stack(sid)
    if stack is None:
        return None, f"unknown stack {sid!r}"
    rows = radios.load(svc._paths).radios
    if not rid:
        run = recorded(svc, sid) if run is None else run
        bands = stack_bands(stack)                    # a fixed-band stack's operation band is "" (no store): its band
        band = svc.operation_band(sid, band) or (bands[0] if len(bands) == 1 else "")
        rid0 = next((r.id for r in rows if r.id in run and r.band == band), "") or band_radio(svc._paths, band)
        return commands.Instance(rid0, band=band), ""
    radio = next((r for r in rows if r.id == rid), None)
    bands = stack_bands(stack)
    # a running instance is its verified launch record's: when its radio left the list, or its row now names another
    # band than the launch's, it comes back with its launch band and the why; the current row decides only for an
    # instance that does not run
    launched = recorded_bands(svc, sid) if run is None or rid in run else {}
    moved = rid in launched and radio is not None and launched[rid] != radio.band
    acc = access(svc, stack, rid) if radio is not None else ""
    models = radio_models.load() if acc == "spi" else {}   # one snapshot
    refused = radio_refusal(stack, radio, models, acc) if radio is not None else ""
    alts = eligible(stack, svc, models=models) if refused else ()      # never the refused radio itself
    if radio is None or (bands and radio.band not in bands) or moved or refused:
        why = (f"{sid}@{rid}: {rid} is not in the hardware list" if radio is None else
               f"{sid}@{rid}: {sid} runs on {' or '.join(bands)} MHz, {rid} is on {radio.band} MHz"
               if bands and radio.band not in bands else
               f"{sid}@{rid}: it runs as launched on {launched[rid] or 'an unknown band'} MHz, {rid} is on "
               f"{radio.band} MHz now: stop it first" if moved else
               f"{sid}@{rid}: {refused}: " + ("use " + " or ".join(f"{sid}@{r}" for r in alts) if alts else
                                               f"add an {_chip_names(spi_chips(stack)) or 'SPI'} radio on the Hardware page"))
        if rid in launched:
            return commands.Instance(rid, band=launched[rid]), why
        if refused and not (bands and radio.band not in bands):    # addressed like a disabled radio's: never started
            return commands.Instance(rid, band=radio.band), why
        return None, why
    if band and band != radio.band:
        return None, f"{sid}@{rid}: {rid} is on {radio.band} MHz, not {band} MHz"
    if (owner := member_of(svc, sid, rid)) and rid not in launched and owner not in recorded(svc, sid):
        # a member is refused while its owner's node does not run
        return commands.Instance(rid, band=radio.band), (f"{sid}@{rid} is a member of the node on {owner}: start "
                                                         f"{sid}@{owner}, or remove {rid} from it")
    return commands.Instance(rid, band=radio.band), ("" if radio.enabled else f"{sid}@{rid}: {rid} is disabled")



def elsewhere(svc, target_rid: str):
    """One app stack per radio -> predicate(stack_id, comp): true when the running `comp` of `stack_id` is told on
    radios (`_told`) and `target_rid` is not among them, so it does not block that instance. A component not told on
    a radio (a process no instance claims, a daemon without --id) gets false (fail-safe)."""
    held = _held_radios(svc) if target_rid else {}

    def other(stack_id, comp) -> bool:
        rids = _told(svc, held, stack_id, comp)
        return bool(target_rid and rids and target_rid not in rids)
    return other


def _held_radios(svc) -> dict:
    """{(stack id, component id): radios} its running instances run on, by record or token; the daemon's by --id when
    every daemon process has one, and none when one has not (a record beside it tells only part: the whole band)."""
    from . import radio_start
    held = {}
    for s_id, r_id, c_id, _p in instance_processes(svc, svc._system.procfs.cmdlines()):
        held.setdefault((s_id, c_id), set()).add(r_id)              # per component, not per stack
    dprocs, daemon = radio_start._daemon_procs(svc), (svc.stack_of(svc.DAEMON_ID), svc.DAEMON_ID)
    if dprocs and all(p.kind == "id" for p in dprocs):
        held[daemon] = {p.rid for p in dprocs}
    elif dprocs:
        held.pop(daemon, None)
    return held


def _told(svc, held, stack_id, comp) -> set:
    """The radios `comp` of `stack_id` is told on (`held`), or none when a process of it no instance claims runs."""
    rids = held.get((stack_id, comp.id), set())
    return rids if rids and (comp.id == svc.DAEMON_ID or not unclaimed(svc, comp)) else set()


def as_running(svc):
    """-> f(stack_id, comp): the running `comp` with only the claims of the radios it is told on (`_told`): one keyed by
    `backend` or `claims_if` stays when it is one of these radios' backend and transport. Not told on a radio, it keeps
    what a start without a radio claims (on_radio)."""
    held = functools.cache(lambda: _held_radios(svc))

    def running(stack_id, comp):
        if not any(r.backend or r.claims_if for r in comp.resources):
            return comp
        rids = _told(svc, held(), stack_id, comp)
        if not rids:
            return on_radio(svc, comp, "")
        on = [(backend_of(svc, stack_id, comp, r) if keyed(comp) else "", transports(svc, (r,))) for r in rids]
        return dataclasses.replace(comp, resources=tuple(r for r in comp.resources if any(
            (not r.backend or r.backend == b) and (not r.claims_if or not t or r.claims_if in t) for b, t in on)))
    return running


def apart(svc, conflict) -> bool:
    """`conflict` is on a radio key and its two running holders are each told on radios (`_told`) and share none."""
    if not conflict.resource_key.startswith(resources.RADIO_KEY_PREFIX):
        return False
    held = _held_radios(svc)

    def told(cid) -> set:
        sid = svc.stack_of(cid)
        comp = svc.stack(sid).component(cid) if sid else None
        return _told(svc, held, sid, comp) if comp is not None else set()
    ra, rb = (told(h) for h in conflict.holders)
    return bool(ra and rb and not ra & rb)


def off_radio(svc, running, inst) -> list:
    """`running` with the radio claims dropped of each component that `elsewhere` tells on radios other than `inst`'s;
    one not told keeps them."""
    other = elsewhere(svc, commands.own_rid(inst))
    return [resources.limit_radio_claims(c, set()) if other(svc.stack_of(c.id) or "", c) else c for c in running]


def saved_insts(svc, sid: str) -> list:
    """The instances whose own settings a stack-wide entry means: every radio of the stack's bands (any radio for a
    stack without bands), a disabled one too, by rid order; [None] (the global store) without a hardware list; [] for
    a list without a radio of its bands."""
    state, bands = radios.load(svc._paths), stack_bands(svc.stack(sid))
    return [None] if state.kind == radios.ABSENT else [
        commands.Instance(r.id, band=r.band) for r in sorted(state.radios, key=lambda r: commands.rid_number(r.id))
        if not bands or r.band in bands]


def port_of_default(svc, p, inst) -> str:
    """A `{port_of:STACK:BASE}` default for instance `inst`: STACK's instance on the same radio
    listens on its saved base (the param whose default is `{port:BASE}`, in its own store) else BASE, + 133 x
    (n - 1); "" for any other default or without a radio."""
    m = commands._PORT_OF_RE.fullmatch(getattr(p, "default_template", "") or "")
    other = svc.stack(m.group(1)) if m and commands.own_rid(inst) else None
    if other is None:
        return ""
    return str(with_bases(svc, other.id, commands.Instance(inst.rid, band=inst.band)).port(int(m.group(2))))


def with_bases(svc, sid, inst):
    """`inst` with `sid`'s saved port bases: each run param whose default is `{port:B}` and that the instance's own
    store sets (a valid 1024..65535 port) moves base B; unchanged without one or without a radio. `sid` may be a list
    of stacks."""
    if inst is None or not inst.rid:
        return inst
    bases = dict(inst.bases)
    for stack in (svc.stack(s) for s in ([sid] if isinstance(sid, str) else sid)):
        if stack is not None:
            bases.update(_saved_bases(svc, stack, inst))
    return commands.Instance(inst.rid, band=inst.band, bases=bases) if bases != inst.bases else inst


def _saved_bases(svc, stack, inst) -> dict:
    stored, counts, bases = store(svc, stack.id, inst.band, inst), svc._owner_param_counts(stack)[0], {}
    for c in stack.components:
        for q in c.run_params:
            m = commands._PORT_RE.fullmatch(getattr(q, "default_template", "") or str(q.default))
            saved = str(svc._resolve_stored(stored, "r", c.id, q.name, counts.get(q.name, 0))[0] or "").strip() if m else ""
            if saved.isascii() and saved.isdigit() and 1024 <= int(saved) <= 65535:     # isdigit() takes '²'
                with contextlib.suppress(commands.CommandError):     # out of range on this radio: as if not saved
                    commands.rid_port(int(saved), inst.rid)
                    bases[int(m.group(1))] = int(saved)
    return bases


def store_inst(svc, sid: str, band: str = "", inst=None):
    """The instance whose own settings a caller means: its own; a band caller (no radio) its band's instance (copy_of:
    the running radio, else the band's first enabled one, else no radio)."""
    return inst if commands.own_rid(inst) else (copy_of(svc, sid, band=band)[0] or inst)


def saved_inst(svc, sid: str, band: str = "", inst=None):
    """store_inst for a save or a reset; a radio instance without a band gets its radio's band (copy_of)."""
    inst = store_inst(svc, sid, band, inst)
    return (copy_of(svc, sid, inst.rid)[0] or inst) if commands.own_rid(inst) and not inst.band else inst



def store(svc, sid: str, cfg_band: str, inst=None) -> dict:
    """The saved settings a component of stack `sid` reads: its instance's own `config/stacks/<sid>@<rid>.toml` (a
    band caller's: its band's instance's, store_inst); without a radio, the stack's global `<sid>.toml`."""
    return svc._stack_config_cached(sid, "", store_inst(svc, sid, cfg_band, inst))


def is_stored(svc, sid: str, cfg_band: str, inst, ch, count: int) -> bool:
    """Does the instance's own file (store) hold the posted param `ch`? A file that does not read holds nothing."""
    from .config import ConfigError
    try:
        saved = store(svc, sid, cfg_band, inst)
    except (ConfigError, OSError, ValueError):
        return False
    return svc._resolve_stored(saved, ch.kind, ch.comp.id, ch.param.name, count)[0] is not None



def instance_rels(paths, stack, rels, keep: int, base: tuple = ()) -> list:
    """`rels` first, then each rel with `<rid>` after its first `keep` segments for every `<rid>` entry found
    there (a state root state/<name> -> state/<rid>/<name> with keep=1; a secret file <name> -> <rid>/<name>
    with keep=0) when that path exists (`rels` are relative to the runtime directory `base`), whatever the hardware
    list holds. Read through runtime_fs's no-follow reads; a path that leaves the root adds nothing."""
    from . import runtime_fs
    from .paths import PathContainmentError
    parts, out = [r.split("/") for r in rels], list(rels)
    on_disk: dict = {}
    for q in parts:
        key = tuple(q[:keep])
        if key not in on_disk:
            try:
                on_disk[key] = [n for n, _link in runtime_fs.scandir_nofollow(paths, paths.under(*base, *key))
                                if commands.is_rid(n)]
            except PathContainmentError:
                on_disk[key] = []

    def present(rel):                              # no-follow and contained: a link out of the root is not ours
        try:
            return runtime_fs.stat_leaf_nofollow(paths, paths.under(*base, *rel.split("/"))) is not None
        except PathContainmentError:
            return False
    for q in parts:
        out += [rel for rid in on_disk[tuple(q[:keep])] if present(rel := "/".join([*q[:keep], rid, *q[keep:]]))]
    return out


def band_radio(paths, band: str) -> str:
    """The band's first enabled radio by rid order ("" when it has none); without a band, the first enabled radio."""
    return next((r.id for r in sorted(radios.load(paths).radios, key=lambda r: commands.rid_number(r.id))
                 if r.enabled and (r.band == band or not band)), "")


def _token(svc, comp, inst, band: str):
    """The (option, value) that names `inst` in the argv of `comp`'s process (its spec's instance_arg, resolved as
    its start renders it; kill.py's matcher), or None when the spec has none or it cannot be resolved."""
    spec = comp.process
    if spec is None or not spec.instance_arg:
        return None
    opt, tpl = spec.instance_arg
    src = str(svc._paths.resolve_source(comp.source.path)) if comp.source else str(svc._paths.runtime_root)
    try:
        return opt, commands.instance_value(tpl, comp, svc.stack_config(comp.id, band, inst), str(svc._paths.runtime_root),
                                            src, band, inst=inst)
    except Exception:          # an unresolvable value: the instance cannot be told by argv
        return None


def instance_runs(svc, comp, inst, band: str) -> bool:
    """`comp` runs AS `inst`: a verified ownership record of the instance's radio (every launch records its rid),
    or a process whose argv carries the instance's own token. Never "any process of the spec" (that is every
    instance at once)."""
    from .probes.process import matches
    life = svc._lifecycle()
    if any(rec.get("rid", "") == inst.rid and life.verify_owned(rec)[0] for rec in life.owned_records(comp.id)):
        return True
    tok = _token(svc, comp, inst, band)
    return tok is not None and any(matches(comp.process, argv, tok)
                                   for argv in svc._system.procfs.cmdlines().values())


def already_healthy(svc, target: str, order, radio: str, inst, band: str) -> bool:
    """The start's already-healthy check for instance `inst`: each component of `order` with a process (the daemon
    excepted) is judged as that instance (its run state and its own endpoints in place of the snapshot's), then
    `_all_components_healthy`. Without an instance: the snapshot check (`_order_already_healthy`)."""
    if inst is None or not inst.rid:
        return svc._order_already_healthy(order, radio)
    inst = with_bases(svc, {s.id for s, _c in order}, inst)     # its endpoints at its saved ports
    snap = svc.build_snapshot()
    idx = snap.component_states()
    for _s, comp in order:
        cs = idx.get(comp.id)
        if cs is None or comp.id == svc.DAEMON_ID or comp.process is None:
            continue
        idx[comp.id] = dataclasses.replace(cs, run_state=instance_state(svc, comp, inst, band, cs.run_state, cs),
                                           endpoints=endpoint_statuses(svc, cs, inst))
    return svc._all_components_healthy(order, idx, radio, inst.rid)



def running_claim_keys(svc, sid: str, comp, claim) -> set:
    """`claim`'s keys as stack `sid`'s running `comp` holds them: the key of each instance of it that runs
    (claim_key); the declared key when none runs."""
    keys = {claim_key(claim, with_bases(svc, sid, i)) for i in commands.stack_instances(svc.stack(sid), svc._paths)
            if instance_runs(svc, comp, i, resolve(svc, f"{sid}@{i.rid}")[2])}
    return keys or {claim.key}



def endpoint_statuses(svc, cs, inst, listeners=None, resolve_owner=True) -> list:
    """`cs`'s endpoint statuses as instance `inst` serves them: each TCP endpoint probed at its own address
    (endpoints_for); without an instance (a template caller): the snapshot's as they are. `listeners` and
    `resolve_owner` pass to tcp_endpoint_match (a caller's shared /proc snapshot; False = presence only)."""
    if inst is None or not inst.rid:
        return list(cs.endpoints or ())
    from . import meshcore_mode as _mm
    from .model import EndpointObservation
    from .probes.endpoints import tcp_endpoint_match
    inst = _based(svc, svc.stack_of(cs.component_id), inst)        # at its saved ports
    if cs.component_id == _mm.NODE_ID:            # the MeshCore node: its own mode and addresses
        return [EndpointObservation(e, *tcp_endpoint_match(svc._system, e.address, resolve_owner, listeners)) for e in node_endpoints(svc, [inst])]
    own = [dataclasses.replace(o, spec=e, present=tcp_endpoint_match(svc._system, e.address, resolve_owner, listeners)[0]) if e.kind == "tcp"
           else o for o in cs.endpoints or () for e in endpoints_for([o.spec], inst)]
    return list({(o.spec.kind, o.spec.address): o for o in own}.values())  # several instances' specs, one address


def endpoints_for(endpoints, inst) -> list:
    """The endpoints as instance `inst` serves them: each templated address rendered for its radio
    (inst.subst(address_template)); without an instance: unchanged."""
    if inst is None or not inst.rid:
        return list(endpoints)
    return [dataclasses.replace(e, address=inst.subst(e.address_template)) if getattr(e, "address_template", "")
            else e for e in endpoints]


def instance_state(svc, comp, inst, band: str, snap_state, cs=None):
    """A component's run state for one instance: RUNNING when it runs as that instance (its own endpoints judge
    DEGRADED, endpoint_statuses), the snapshot's when a process of the spec runs that no instance claims, else
    STOPPED. The daemon, a library/firmware/oneshot and a component without a process spec keep the snapshot's."""
    from .model import UP_STATES, ComponentKind, RunState
    if (comp.id == svc.DAEMON_ID or comp.process is None
            or comp.kind in (ComponentKind.LIBRARY, ComponentKind.FIRMWARE, ComponentKind.ONESHOT)):
        return snap_state
    inst = with_bases(svc, svc.stack_of(comp.id), inst)          # its endpoints at its saved ports
    if instance_runs(svc, comp, inst, band):
        if str(getattr(comp, "readiness", "")) == "endpoint":     # its own endpoints judge it, never the template's
            if cs is not None:                                    # the start's one view (endpoint_statuses)
                absent = any(not o.present for o in endpoint_statuses(svc, cs, inst) if o.spec.kind == "tcp" and o.spec.ready)
            else:
                from .probes.endpoints import tcp_endpoint_match
                absent = any(not tcp_endpoint_match(svc._system, e.address)[0]
                             for e in endpoints_for(comp.endpoints, inst) if e.kind == "tcp" and e.ready)
            return RunState.DEGRADED if absent else RunState.RUNNING
        # another readiness (a GPS feed's): the snapshot's DEGRADED is this instance's when only it runs comp
        return RunState.DEGRADED if snap_state == RunState.DEGRADED and _alone(svc, comp, inst) else RunState.RUNNING
    # Fail-safe: a process of the spec that no instance claims (no token, no record) keeps the snapshot's up state.
    return snap_state if snap_state in UP_STATES and unclaimed(svc, comp) else RunState.STOPPED


def _alone(svc, comp, inst) -> bool:
    """No other instance runs `comp` (instance_processes), so the snapshot's component state is this instance's."""
    return not any(c == comp.id and r != inst.rid for _s, r, c, _p in instance_processes(svc, svc._system.procfs.cmdlines()))


def unclaimed(svc, comp, table=None, procs=None) -> bool:
    """A process of `comp`'s spec runs that no instance claims (by record or token, instance_processes); `table` and
    `procs` are the caller's one cmdline table and its instance_processes, when it checks many components."""
    return bool(unclaimed_pids(svc, comp, table, procs))


def unclaimed_pids(svc, comp, table=None, procs=None) -> list:
    """The pids of `unclaimed`: a process of the spec no instance's record or token claims, an older argv included."""
    from .probes.process import matches
    table = svc._system.procfs.cmdlines() if table is None else table
    pids = [p for p, a in table.items() if matches(comp.process, a, None)]
    if not pids:
        return []
    procs = instance_processes(svc, table) if procs is None else procs
    return sorted(set(pids) - {p for _s, _r, c, p in procs if c == comp.id})


def orphan_note(svc, comp, inst, own_pid=None) -> str:
    """What a named stop of `inst` reports about unclaimed processes of `comp`'s spec, ""
    when there are none. The kill instruction comes only when `inst`'s radio is the one radio able to run the stack, on
    any band; else the process's radio is unknown and it is named for checking."""
    pids = [p for p in unclaimed_pids(svc, comp) if p != own_pid]
    if not pids:
        return ""
    head, rids = "a matching process is running but no instance claims it — ", \
        radios_able(svc, svc.stack_of(comp.id) or comp.id)
    if rids != [inst.rid]:
        return head + (f"its radio is unknown ({', '.join(rids) or 'no enabled radio'} can run it): check pid "
                       f"{' '.join(map(str, pids))} and stop it yourself if it is {inst.rid}'s")
    return head + f"stop it yourself: kill {' '.join(map(str, pids))}"



def start_state(svc, sid: str, comp, inst, band: str, snap_state, cs=None):
    """The state a start judges `comp` by: the instance's own (instance_state); the snapshot's without
    an instance (a template caller)."""
    if inst is None or not inst.rid:
        return snap_state
    return instance_state(svc, comp, inst, band, snap_state, cs)



def claim_key(claim, inst) -> str:
    """A resource claim's key for instance `inst`: its `key_template` rendered for the instance; without an instance
    or a key template: its key as declared."""
    if inst is None or not inst.rid or not getattr(claim, "key_template", ""):
        return claim.key
    return inst.subst(claim.key_template)



def stop_scope(svc, sid: str, comp, inst, band: str) -> dict:
    """The keyword arguments a component's Lifecycle.stop takes for one instance: its rid, its process
    token and its own endpoints; without an instance (a template caller) none (the whole component)."""
    if inst is None or not inst.rid:
        return {}
    rband = next((r.band for r in radios.load(svc._paths).radios if r.id == inst.rid), band)
    from .meshcore_mode import NODE_ID
    return {"rid": inst.rid, "token": _token(svc, comp, inst, rband),                       # saved ports; node mode
            "endpoints": node_endpoints(svc, [inst]) if comp.id == NODE_ID else endpoints_for(comp.endpoints,
                                                                                            with_bases(svc, sid, inst))}


def stop_instance(svc, life, sid: str, comp, inst, band: str):
    """Lifecycle.stop of one instance's component, scoped as the public stop scopes it (`stop_scope`: its rid, token
    and own endpoints; the daemon: its radio's process, as service_stop does); without an instance the whole
    component."""
    if comp.id == svc.DAEMON_ID:
        return life.stop(comp, band=band, rid=commands.own_rid(inst) or None)
    return life.stop(comp, band=band, **stop_scope(svc, sid, comp, inst, band))


def node_endpoints(svc, insts) -> list:
    """The MeshCore node endpoints instances `insts` serve, each by its own running mode at its own (saved-base)
    addresses."""
    from . import meshcore_mode as _mm
    comp = svc.stack(_mm.STACK_ID).component(_mm.NODE_ID)
    return [e for inst in insts for e in endpoints_for(_mm.expected_endpoints(comp, svc.meshcore_running_mode(inst)),
                                                       _based(svc, _mm.STACK_ID, inst))]


def status_endpoints(svc, table, owned) -> dict:
    """{component id: the endpoints status probes} of the stacks that run as instances, from one process table
    `table` and the verified records' pids `owned` ({component: [pid]}): the endpoints of the instances the component
    runs as, each at its own (saved-base) addresses, the MeshCore node in its own mode. A component without instances
    of its own takes the stack's running instances' when none of its processes is loose (unclaimed, or an owned pid
    no instance claims); a loose one adds the template's endpoints (default mode). A component left without instances
    is not listed."""
    from . import meshcore_mode as _mm
    procs = instance_processes(svc, table)
    claimed, runs = {(c, p) for _s, _r, c, p in procs}, {}
    for sid, rid, cid, _pid in procs:
        runs.setdefault(sid, {}).setdefault(cid, set()).add(rid)
    out = {}
    for stack in (svc.stack(sid) for sid in runs):
        by_comp, every = runs[stack.id], set().union(*runs[stack.id].values())
        for comp in (c for c in stack.components if c.endpoints):
            loose = bool(unclaimed_pids(svc, comp, table, procs)) or any((comp.id, p) not in claimed
                                                                           for p in owned.get(comp.id, ()))
            rids = by_comp.get(comp.id) or (set() if loose else every)
            eps = [e for r in sorted(rids, key=commands.rid_number) if (i := copy_of(svc, stack.id, r)[0]) is not None
                   for e in (node_endpoints(svc, [i]) if comp.id == _mm.NODE_ID
                             else endpoints_for(comp.endpoints, _based(svc, stack.id, i)))]
            if rids:
                eps += _mm.expected_endpoints(comp, _mm.DEFAULT_MODE) if loose else []
                out[comp.id] = list({(e.kind, e.address): e for e in eps}.values())
    return out


def _based(svc, sid, inst):
    """with_bases for a read-only view: an unreadable store keeps the instance's static ports (status and a stop's
    check never break on a malformed file)."""
    from .config import ConfigError
    try:
        return with_bases(svc, sid, inst)
    except ConfigError:
        return inst



def settings_choice(svc, sid: str, band: str, inst=None) -> dict:
    """The Settings page's radio chooser of stack `sid`: one entry ("rN · band") per enabled radio of its bands, the one
    of the shown instance selected if it is there (store_inst: a band caller's page shows its band's instance). No
    chooser for the daemon, nor with fewer than two entries."""
    stack = svc.stack(sid)
    rids = radios_of(stack, svc._paths) if not svc._is_daemon_target(sid) else ()     # the daemon: no chooser
    rows = [r for rid in rids for r in radios.load(svc._paths).radios if r.id == rid]
    shown = commands.own_rid(store_inst(svc, sid, band, inst)) if rows else ""
    out = [{"label": f"{r.id} · {r.band}", "radio": r.id, "band": "", "sel": r.id == shown, "disabled": False}
           for r in rows]
    return {"radio": shown, "radio_choices": out if len(out) > 1 else []}


def plan_hash(svc, op: str, target: str, inst=None, band: str = "", plan=None) -> str:
    """A confirm page's freshness token: the sha256 of the core's start/restart plan (`plan`: the one the page shows,
    else a dry run), the target's saved run config and its radio's row. The config is hashed with the first-start
    backend in it (first_start_backend), so the token reads the same before and after the start saves that value."""
    row = [dataclasses.asdict(r) for r in radios.load(svc._paths).radios if inst is not None and r.id == inst.rid]
    plan = dataclasses.asdict(plan or svc.run_action(op, target, apply=False, band=band, inst=inst))
    cfg, first = svc.stack_config(target, band, inst), first_start_backend(svc, svc._owner_stack_id(target),
                                                                          commands.own_rid(inst))
    blob = json.dumps([plan, {**cfg, BACKEND: first} if first else cfg, row], sort_keys=True, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()
