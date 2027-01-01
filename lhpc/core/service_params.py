"""Param and config resolution, config saves and reset, file config values, boot restore, hardware setup, remotes.

Mixin of ControllerService (state/constants on the facade). """
from __future__ import annotations

from typing import ClassVar

from . import commands, config_save, listeners, manual_pin, validators
from . import instances as _instances
from . import meshcore_identity as _meshcore_identity
from . import meshcore_mode as _meshcore_mode
from . import openhop_store as _openhop_store
from . import radio_start as _radio_start
from . import reticulum_interfaces as _reticulum_interfaces
from . import reticulum_members as _reticulum_members
from . import rflog as _rflog
from .config import (
    ConfigError,
    ConfigLockBusy,
    _load_runtime_toml,
    _patch_local_table,
    _stack_config_path,
    apply_config_transaction,
    failed_save,
    merge_stack_values,
    render_local_tables,
    render_stack_config,
)
from .gps import USE_GPS_PARAM, use_gps_default
from .model import UP_STATES, band_default
from .paths import PathContainmentError
from .service_base import ActionResult
from .snapshot_memo import invalidates_snapshot

# The switches that are one per stack and not one per component: a save stores each under its one key, whatever shape
# (flat or component-scoped) the submitted key had, since their readers look at that key only. The default is the
# manifest's.
_STACK_SWITCHES = (
    config_save.Switch(
        USE_GPS_PARAM, kept="on", other="off",
        matches=lambda k: k == USE_GPS_PARAM or k.endswith(f"__{USE_GPS_PARAM}"),
        default=lambda stacks, sid: use_gps_default(stacks, sid) if sid else "off",
        key=lambda sid: USE_GPS_PARAM),
    config_save.Switch(
        _rflog.RF_LOG_PARAM, kept=_rflog.OFF, other=_rflog.ON, matches=_rflog.is_switch_key,
        default=lambda stacks, sid: _rflog.switch_default(stacks, sid) if sid else _rflog.ON,
        key=_rflog.switch_key),
)
_UNREAD = object()  # restart_marker_payload: read the committed marker itself


def _derived(p) -> bool:
    """A hidden row that LHPC computes from the instance (its sockets, ports, paths), or takes from the daemon panel or
    from another row (`reticulum_interfaces.ANNOUNCE_LIMITS`): a save refuses it, `stack_config` and
    `file_config_values` ignore a stored value. Secret rows are not derived."""
    return bool(getattr(p, "hidden", False) and not getattr(p, "secret_file", "")
                and (getattr(p, "default_template", "") or any(t in str(p.default) for t in ("{rid}", "{instance_mac}", "{radio_preset}", "{usb_device}")) or getattr(p, "from_panel", "")
                     or p.name in _reticulum_interfaces.ANNOUNCE_LIMITS))

# MeshCore's position comes from the global GPS plan, not from saved config or a start override.
MESHCORE_COMPONENT = "meshcore-node"
# The repeater's secrets that LHPC makes (meshcore_identity).
_REPEATER_SECRETS = _meshcore_identity.REPEATER_SECRETS
_IDENTITY_SECRET = _meshcore_identity.IDENTITY_FILENAME      # the Companion's key
_POSITION_PARAMS = ("lat", "lon")


def _commit_config(paths, targets: list, held: bool) -> None:
    """Commit a save's targets as one journalled transaction. `held`: this thread has the config lock exclusively
    (`_holds_config_exclusive`), so the body that expects a held lock is used; taking the lock again would fail as
    busy."""
    if held:
        from .config import _apply_config_transaction_locked
        _apply_config_transaction_locked(paths, targets)
    else:
        apply_config_transaction(paths, targets)


class ParamsConfigMixin:

    # A run/file param whose validator marks it the stack's operator identity: a "callsign"
    # validator => LICENSED (refuse empty / N0CALL); a "node" validator => UNLICENSED (refuse only
    # empty, the default name is accepted).
    _IDENTITY_ENFORCE: ClassVar[dict] = {
        "callsign": "licensed", "callsign_voice": "licensed", "callsign_meshcom": "licensed",
        "node": "unlicensed", "node_long": "unlicensed", "node_short": "unlicensed"}

    def _has_daemon_params(self, target: str) -> bool:
        """True when `target` gets a daemon-param panel: the daemon, or a daemon client's stack or component (by its
        owner stack)."""
        from . import daemon_params
        return daemon_params.is_client(self._owner_stack_id(target)) or self._is_daemon_target(target)

    # -- component-scoped persisted keys (collision-free, inside the owner stack config) ---------
    # A run/file value can be stored either FLAT (`<name>` / `file_<name>`) or COMPONENT-
    # SCOPED (`__r__<comp>__<name>` / `__f__<comp>__<name>`). A direct component save writes SCOPED
    # keys; a stack save keeps FLAT keys. On read, a scoped value wins; else a flat value is
    # honoured ONLY when its param name is UNIQUE for that kind across the owner stack (otherwise it
    # is ambiguous and never silently applied — the start fails typed, see `_config_ambiguity`).

    @staticmethod
    def _scoped_key(kind: str, comp_id: str, name: str) -> str:
        return f"__{kind}__{comp_id}__{name}"

    def _owner_param_counts(self, owner) -> tuple[dict, dict]:
        """(run_counts, file_counts): how many owner-stack components declare each run/file param
        name — a name with count >= 2 is AMBIGUOUS for a flat value."""
        run_c: dict = {}
        file_c: dict = {}
        for c in (owner.components if owner is not None else ()):
            for p in c.run_params:
                run_c[p.name] = run_c.get(p.name, 0) + 1
            for p in (c.config_file.params if c.config_file else ()):
                file_c[p.name] = file_c.get(p.name, 0) + 1
        return run_c, file_c

    def _resolve_stored(self, stored: dict, kind: str, comp_id: str, name: str,
                        count: int) -> tuple:
        """(value_or_None, ambiguous). A component-SCOPED key wins; else a FLAT key ONLY when
        the name is UNIQUE (count <= 1). `ambiguous` is True when a flat value exists but the
        name is declared by >= 2 components and no scoped value overrides it — a value that must NOT
        be silently applied."""
        sk = self._scoped_key(kind, comp_id, name)
        if sk in stored:
            return stored[sk], False
        flat = name if kind == "r" else f"file_{name}"
        if flat in stored:
            if count <= 1:
                return stored[flat], False               # unique flat value
            return None, True                            # ambiguous flat -> never silently applied
        return None, False

    # Every editable value is (component_id, kind, name). A name that is unique within the target's components keeps its
    # bare form (`name`). A duplicated one is qualified, in the API and CLI key as `component_id.name`, in the form
    # field as `c_<component_id>__<name>` / `f_<component_id>__<name>`, so that two components' values stay apart.

    def _dup_names(self, target: str) -> tuple[set, set]:
        """(dup_run, dup_file): run/file parameter names declared by MORE THAN ONE component of the
        TARGET's own scope (a direct component target has one component, so never any duplicates)."""
        rc: dict = {}
        fc: dict = {}
        for c in self._target_components(target):
            for p in c.run_params:
                rc[p.name] = rc.get(p.name, 0) + 1
            for p in (c.config_file.params if c.config_file else ()):
                fc[p.name] = fc.get(p.name, 0) + 1
        return {n for n, k in rc.items() if k > 1}, {n for n, k in fc.items() if k > 1}

    def _param_key(self, target: str, kind: str, comp_id: str, name: str) -> str:
        """The API/CLI key for one (component, kind, name): bare `name` when unique, else the
        component-qualified `component_id.name`."""
        dup_run, dup_file = self._dup_names(target)
        dup = dup_run if kind == "run" else dup_file
        return f"{comp_id}.{name}" if name in dup else name

    def _config_field(self, target: str, kind: str, comp_id: str, name: str) -> str:
        """The permanent Config-page form field for one (component, kind, name): `c_<name>`/`f_<name>`
        when unique, else `c_<component_id>__<name>` / `f_<component_id>__<name>` (same qualification
        rule + canonical API key as the CLI)."""
        prefix = "c_" if kind == "run" else "f_"
        dup_run, dup_file = self._dup_names(target)
        dup = dup_run if kind == "run" else dup_file
        return f"{prefix}{comp_id}__{name}" if name in dup else f"{prefix}{name}"

    def _panel_owned(self, target: str, inst) -> bool:
        """Whether instance `inst` of `target` takes its `from_panel` params from its daemon panel (a client stack on
        the daemon backend); the Config page leaves them out then."""
        from . import daemon_params
        s = self.stack(self._owner_stack_id(target))
        return (s is not None and daemon_params.is_client(s.id)
                and _instances.access(self, s, commands.own_rid(inst)) == "daemon")

    def _shown_file_params(self, target: str, comp, inst) -> list:
        """`comp`'s config-file params the Config page shows for `inst`: not hidden, not shown on or only for the daemon panel."""
        panel = self._panel_owned(target, inst)
        return [p for p in (comp.config_file.params if comp.config_file else ())
                if not p.hidden and not (p.from_panel and (panel or p.only_backend == "daemon"))]

    def config_param_fields(self, target: str, inst=None) -> list[dict]:
        """The editable run and file params of the Config page as {component, name, kind ('run'|'file'), field
        (`c_`/`f_` scheme), key (the API key), flag, default}: a submitted field is mapped to its API key by them. []
        for a daemon target."""
        if self._is_daemon_target(target):
            return []
        out: list[dict] = []
        for c in self._target_components(target):
            for kind, p in ([("run", p) for p in self._form_run_params(c)]
                            + [("file", p) for p in self._shown_file_params(target, c, inst)]):
                out.append({
                    "component": c.id, "name": p.name, "kind": kind, "flag": p.kind == "flag",
                    "field": self._config_field(target, kind, c.id, p.name),
                    "key": self._param_key(target, kind, c.id, p.name),
                    "default": p.default})
        return out

    def config_param_groups(self, target: str, band: str = "", inst=None) -> list[dict]:
        """The Config page's rows per component, run params first, then file params, each with its own field, API key
        and component-scoped value. `is_dep`: the group is not the stack's main component. [] for a daemon target, whose
        radio params are on the daemon-parameter panel."""
        if self._is_daemon_target(target):
            return []
        s = self.stack(target)
        main_id = s.main if s is not None else None
        # An identity row shows the stored value, with an empty form default and the inheritance as its hint: the global
        # callsign in the input would be saved as a local override.
        id_rows = {(r["comp"], r["kind"], r["name"]): r
                   for r in self.identity_resolution(target, band, inst)}
        cfg_band = self._config_band(target, band, inst)
        groups: list[dict] = []
        for c in self._target_components(target):
            # Rows by settings sub-group ("" = the component's own block). A param's `group` (e.g. "Network exposure")
            # is a titled block of its own after that one.
            by_group: dict[str, list] = {}
            for kind, p in ([("run", p) for p in self._form_run_params(c)]
                            + [("file", p) for p in self._shown_file_params(target, c, inst)]):
                idrec = id_rows.get((c.id, kind, p.name))
                default = ("" if idrec else
                           self._op_subst(self._band_default(p, cfg_band or band, inst)))
                value = (self._stored_param_value(target, kind, c.id, p.name, cfg_band, inst)   # an instance's own
                         if idrec else
                         self._resolved_param_value(target, kind, c.id, p.name, cfg_band, inst))
                field = self._config_field(target, kind, c.id, p.name)
                key = self._param_key(target, kind, c.id, p.name)
                id_hint, id_note = self._identity_note(idrec, value)
                row = self._param_row(p, field, kind, value, value, default,
                                      idrec is not None, c.name, key, c.id, identity_hint=id_hint, identity_note=id_note,
                                      note=_instances.first_start_note(self, self._owner_stack_id(target), p, commands.own_rid(inst)))
                by_group.setdefault(getattr(p, "group", "") or "", []).append(row)
            is_dep = c.id != main_id
            common = {"is_dep": is_dep, "optional": bool(c.optional),
                      "rule_before": False, "rule_after": False}
            default_rows = by_group.pop("", [])
            if default_rows:
                groups.append({"id": c.id, "name": c.name, "rows": default_rows, **common})
            for gname, grows in by_group.items():           # named sub-groups, stable order
                groups.append({"id": f"{c.id}::{gname}", "name": gname, "rows": grows, **common})
        # A rule before the first dependency group and after the last one sets them apart from the main component.
        dep_idx = [i for i, g in enumerate(groups) if g["is_dep"]]
        if dep_idx:
            groups[dep_idx[0]]["rule_before"] = True
            groups[dep_idx[-1]]["rule_after"] = True
        # An OPTIONAL component's settings (e.g. the MeshCom GPS relay, KISS serial) are
        # additionally separated from the preceding group by their own rule.
        for i, g in enumerate(groups):
            if g["optional"] and i > 0:
                g["rule_before"] = True
        return groups

    def _param_ref(self, target: str, kind: str, key: str):
        """Resolve an API/CLI override key to (component, param, err). A `component_id.name` key is
        component-qualified; a bare key is the NAME and must be UNIQUE within the target's scope — a
        duplicated bare name is a TYPED error (the caller must qualify it). `err` is None on success."""
        comps = self._target_components(target)

        def _pget(c, nm):
            ps = (c.run_params if kind == "run"
                  else (c.config_file.params if c.config_file else ()))
            return next((p for p in ps if p.name == nm), None)

        if "." in key:
            cid, nm = key.split(".", 1)
            c = next((c for c in comps if c.id == cid), None)
            p = _pget(c, nm) if c is not None else None
            if p is None:
                return self._dep_param_ref(target, kind, key)
            return c, p, None
        owners = [(c, _pget(c, key)) for c in comps if _pget(c, key) is not None]
        if not owners:
            return self._dep_param_ref(target, kind, key)
        if len(owners) == 1:
            return owners[0][0], owners[0][1], None
        return None, None, (f"{kind} parameter {key!r} is declared by multiple components — qualify "
                            f"it as '<component>.{key}'")

    def _dep_param_components(self, target: str) -> list[tuple[str, object]]:
        """(dep_stack_id, component) pairs that a stack target's start pulls up from other stacks (its run order,
        without the daemon and test fixtures). [] for a component target, which keeps its own scope."""
        if self.stack(target) is None:
            return []
        sid = self.stack_of(target)
        out: list[tuple[str, object]] = []
        seen: set[str] = set()
        for _, c in self._run_order(target):
            dsid = self.stack_of(c.id)
            if (not dsid or dsid == sid or self._is_daemon_target(dsid)
                    or c.id in seen or getattr(c, "test_fixture", False)):
                continue
            seen.add(c.id)
            out.append((dsid, c))
        return out

    def _dep_param_ref(self, target: str, kind: str, key: str):
        """`_param_ref` for a key the target's own scope does not resolve: a stack target's start also takes values for
        the dependency components its run order pulls up (kiss under graywolf), by `component_id.name` or by a bare name
        that is unique among them."""
        deps = self._dep_param_components(target)

        def _pget(c, nm):
            ps = (c.run_params if kind == "run"
                  else (c.config_file.params if c.config_file else ()))
            return next((p for p in ps if p.name == nm), None)

        if "." in key:
            cid, nm = key.split(".", 1)
            c = next((c for _s, c in deps if c.id == cid), None)
            p = _pget(c, nm) if c is not None else None
            if p is None:
                return None, None, f"unknown {kind} parameter {key!r}"
            return c, p, None
        owners = [(c, _pget(c, key)) for _s, c in deps if _pget(c, key) is not None]
        if not owners:
            return None, None, f"unknown {kind} parameter {key!r}"
        if len(owners) == 1:
            return owners[0][0], owners[0][1], None
        return None, None, (f"{kind} parameter {key!r} is declared by multiple dependency "
                            f"components — qualify it as '<component>.{key}'")

    def _overrides_for_comp(self, target: str, kind: str, overrides, comp_id: str) -> dict:
        """The launch-time values (by API key) that name a param of `comp_id`, as {name: value}: a qualified value of a
        duplicated name reaches its own component and no sibling."""
        out: dict = {}
        for k, v in (overrides or {}).items():
            if v is None:
                continue
            c, p, err = self._param_ref(target, kind, k)
            if err is None and c.id == comp_id:
                out[p.name] = v
        return out

    def _stored_param_value(self, target: str, kind: str, comp_id: str, name: str,
                            band: str = "", inst=None) -> str:
        """The saved value, or "" when nothing is saved. Not the default, so that an inherited identity is not taken for
        a saved local one."""
        cfg_band = self._config_band(target, band, inst)
        owner = self._owner_stack(target)
        stored = _instances.store(self, self._owner_stack_id(target), cfg_band, inst)
        rc, fc = self._owner_param_counts(owner)
        k = "r" if kind == "run" else "f"
        count = (rc if kind == "run" else fc).get(name, 0)
        val, _amb = self._resolve_stored(stored, k, comp_id, name, count)
        return "" if val is None else str(val)

    def _resolved_param_value(self, target: str, kind: str, comp_id: str, name: str,
                              band: str = "", inst=None) -> str:
        """The component's OWN persisted value (component-scoped, else a UNIQUE flat) or its
        operator-substituted default — never masked by a same-named sibling."""
        cfg_band = self._config_band(target, band, inst)
        owner = self._owner_stack(target)
        stored = _instances.store(self, self._owner_stack_id(target), cfg_band, inst)
        rc, fc = self._owner_param_counts(owner)
        k = "r" if kind == "run" else "f"
        count = (rc if kind == "run" else fc).get(name, 0)
        val, _amb = self._resolve_stored(stored, k, comp_id, name, count)
        if val is None:
            _c, p, _e = self._param_ref(target, kind, f"{comp_id}.{name}")
            bd = self._band_default(p, cfg_band or band, inst) if p is not None else ""
            val = self._op_subst(bd)
        if kind == "file" and comp_id == MESHCORE_COMPONENT and name in _openhop_store.ROWS:
            return _openhop_store.row_value(self, name, str(val), inst)    # the file wins
        return str(val)

    def _band_default(self, p, band: str, inst=None) -> str:
        """model.band_default with the pin preset and the power default of the instance's radio row (without an
        instance: of its band's first radio). A param with an `spi_radio_default` goes by its radio's model
        (instances.static_default)."""
        if po := _instances.port_of_default(self, p, inst):
            return po                                       # the other stack's port on that radio, as the start takes it
        if getattr(p, "spi_radio_default", ""):
            return _instances.static_default(self._paths, p, commands.own_rid(inst))
        rid = commands.own_rid(inst) or _instances.band_radio(self._paths, band) if getattr(p, "preset_defaults", ()) or getattr(p, "radio_power", False) else ""
        return band_default(p, band, *((_radio_start.row_preset(self._paths, rid), _radio_start.power_window(self, rid)[0]) if rid else ("", None)))

    def _param_default_canon(self, p, cfg_band: str, band: str, inst=None) -> str:
        """The canonical default of a run or file param on a band: `save_config_bundle` does not store a value equal to
        it. A default that does not validate is compared as its substituted string."""
        eff = self._op_subst(self._band_default(p, cfg_band or band, inst))
        if p.kind == "int" and eff.strip() == "":
            return ""                                   # an unset optional int
        try:
            return str(validators.validate_param(p, eff))
        except validators.ValidationError:
            return eff

    def _config_ambiguity(self, target: str, order, band: str = "", inst=None):
        """The message for the first started component with an ambiguous value: a flat one whose name several components
        of the owner stack declare, with no component-scoped value beside it. None when there is none. The start refuses
        on it, since the value could be meant for the other component. `order` is the resolved [(stack, comp), …] launch
        order."""
        owner = self._owner_stack(target)
        if owner is None:
            return None
        stored = _instances.store(self, self._owner_stack_id(target), self._config_band(target, band), inst)
        run_counts, file_counts = self._owner_param_counts(owner)
        owner_comp_ids = {c.id for c in owner.components}
        for _stack, comp in order:
            if comp.id not in owner_comp_ids:
                continue                                     # a dependency from another stack
            for p in comp.run_params:
                _v, amb = self._resolve_stored(stored, "r", comp.id, p.name,
                                               run_counts.get(p.name, 0))
                if amb:
                    return (f"run parameter '{p.name}' is ambiguous — declared by more than one "
                            f"component and stored only as a flat value; set a "
                            f"component-scoped value for '{comp.id}'")
            for p in (comp.config_file.params if comp.config_file else ()):
                _v, amb = self._resolve_stored(stored, "f", comp.id, p.name,
                                               file_counts.get(p.name, 0))
                if amb:
                    return (f"file parameter '{p.name}' is ambiguous — declared by more than one "
                            f"component and stored only as a flat value; set a "
                            f"component-scoped value for '{comp.id}'")
        return None

    def stack_config(self, target: str, band: str = "", inst=None) -> dict:
        """The run config of `target`: each param's component-scoped saved value, else a unique flat one, else its
        default, with the operator's `{callsign}` filled in there. An ambiguous flat value is not applied
        (`_config_ambiguity`)."""
        cfg_band = self._config_band(target, band, inst)
        owner = self._owner_stack(target)
        stored = _instances.store(self, self._owner_stack_id(target), cfg_band, inst)
        run_counts, _ = self._owner_param_counts(owner)
        op = self.config().operator

        def _op_subst(v: str) -> str:
            return str(v).replace("{callsign}", op.callsign or "")

        out = {}
        for c in self._target_components(target):
            for p in c.run_params:
                val = None if _derived(p) else self._resolve_stored(stored, "r", c.id, p.name, run_counts.get(p.name, 0))[0]
                if val is not None:
                    out[p.name] = str(val)                    # saved value (scoped/unique), verbatim
                elif (po := _instances.port_of_default(self, p, _instances.store_inst(self, owner.id, cfg_band, inst))):
                    out[p.name] = po                          # the other stack's port on that radio
                else:
                    bd = self._band_default(p, cfg_band or band, inst)
                    out[p.name] = _op_subst(bd)               # default with operator tokens
        return out

    def config_view(self, target: str, band: str = "", rid: str = "") -> dict:
        """The Config page's data of `target`: run and file params per component with their values, optional components
        and sources. `band` or `rid` selects whose config is shown."""
        s = self.stack(target)
        members = s.components if s else ()
        comps = [c for c in members if c.run_params]
        # The daemon's run params are not edited on its Config page.
        if s is not None and s.main == self.DAEMON_ID:
            comps = []
        cfg = self.config()
        # An instance's view is its own in every part, its auto-start ticks too.
        inst = _instances.copy_of(self, self._owner_stack_id(target) or target, rid)[0] if rid else None
        cfg_band = self._config_band(target, band, inst)
        stored = self._stack_config_cached(target, "", inst)
        live = {cid: st.run_state for ss in self.build_snapshot().stacks
                for cid, st in ss.components.items()}
        def runs(c) -> bool:
            return live.get(c.id) in UP_STATES and (inst is None or _instances.instance_runs(self, c, inst, cfg_band))
        # `optional_role` decides the row: hidden (library/firmware/feed/fixture), listed (run on
        # demand, no auto-start control) or tickable (the `autostart_<id>` checkbox).
        optional = [{"id": c.id, "name": c.name, "purpose": c.purpose,
                     "autostart": self._autostart_on(c, stored),
                     "running": runs(c),
                     "startable": self.optional_role(c) == "tickable"}
                    for c in members if self.optional_role(c) != "hidden"]
        main = s.main_component if s else None
        sources = manual_pin.fields(cfg, self.stacks(), members)
        bands = self.stack_bands(target)
        view = {
            # Each component carries its OWN field-name map (`fields`) and its OWN
            # component-scoped value map (`values`) so duplicate run/file names across components
            # never share a form field nor flatten into one value.
            "components": [{"id": c.id, "name": c.name, "params": rparams,
                            "fields": {p.name: self._config_field(target, "run", c.id, p.name)
                                       for p in rparams},
                            "values": {p.name: self._resolved_param_value(target, "run", c.id,
                                                                          p.name, cfg_band, inst)
                                       for p in rparams}}
                           for c in comps
                           for rparams in (self._form_run_params(c),) if rparams],
            "optional": optional,
            "sources": sources,
            # File params GROUPED by component (like run params) — each with its own fields/values.
            "file_components": [{"id": c.id, "name": c.name,
                                 "params": self._shown_file_params(target, c, inst),
                                 "fields": {p.name: self._config_field(target, "file", c.id, p.name)
                                            for p in c.config_file.params},
                                 "values": {p.name: self._resolved_param_value(target, "file", c.id,
                                                                               p.name, cfg_band, inst)
                                            for p in c.config_file.params}}
                                for c in members if self._shown_file_params(target, c, inst)],
            "file_params": [p for c in members for p in self._shown_file_params(target, c, inst)],
            "file_values": self.file_config_values(target, cfg_band, inst),
            "bands": list(bands),       # allowed bands ([] = single-band stack)
            "band": cfg_band,           # the band currently being edited
            "values": self.stack_config(target, cfg_band, inst=inst),
            "running": bool(main and runs(main)),
            "radios": [],
        }

        # The daemon's page carries the live settings of one radio.
        if s is not None and s.main == self.DAEMON_ID:
            # The hardware setup selector, also without a configured setup, so that a fresh box can be set up here.
            view["hardware"] = self.hardware_setup()
            view["hardware_configured"] = self.hardware_configured()
            view["hw_setups"] = self.hw_setups()
            active = self.radio_bands()
            view["high_power"] = []
            if active:                                   # only a configured setup has tunable radios
                live_band = (_radio_start.daemon_radio(self, rid)[1] if rid else "") or (band if band in active else active[0])
                # The shown radio: `rid` when it is enabled, else the first enabled radio of the band.
                rid = rid if rid and not _radio_start.daemon_radio(self, rid)[2] else next(iter(_radio_start.band_rids(self._paths, live_band)), "")
                view["bands"], view["band"], view["live_band"] = list(active), live_band, True   # the LIVE band
                dv = self.daemon_view(live_band, rid)
                view["radios"] = [{"band": live_band, "rid": rid, "reachable": dv.reachable, "ready": dv.ready,
                                   "radio_state": dv.radio_state, "error": dv.error}]
                # The shown radio's high-power grant beside its daemon's report, from the same read.
                view["high_power"] = [self.high_power_state(live_band, view=dv, rid=rid)] if rid else []
        return view

    @invalidates_snapshot
    def save_config(self, target: str, values: dict,
                    band: str = "", inst=None) -> ActionResult:
        """Save the stack's run parameters (`save_config_bundle`). The global operator callsign is not settable here:
        `set_operator_identity` commits it together with the restart-required markers."""
        return self.save_config_bundle(target, values=values, band=band, inst=inst)

    @invalidates_snapshot
    def save_config_bundle(self, target: str, *, values: dict | None = None,
                           band: str = "", remotes: dict | None = None, pins: dict | None = None,
                           inst=None, chosen: bool = False, confirm_ssh_port: bool = False,
                           _allow_managed_params: frozenset = frozenset()) -> ActionResult:
        """Validate a whole Config-page submission, then write it as one transaction: with one bad value or unknown
        field nothing is written. `_allow_managed_params` names the HMAC-managed run params (`password_file`) this call
        may write (`hmac_set_secret`); they are refused from other submissions, where a blank one would bring back open
        auth."""
        owner = self._owner_stack(target)
        if owner is None:
            return self._unknown_stack(target)
        # A component target saves into its owner stack's config, its own run and file fields alone: remotes and
        # autostart need a stack target.
        is_stack_target = self.stack(target) is not None
        sid = owner.id
        # NORMALIZE (config_save, before the lock): submitted names -> identified parameters.
        clean_params, clean_auto, errors = config_save.normalize_values(
            values or {}, lambda kind, key: self._param_ref(target, kind, key),
            own_ids={c.id for c in self._target_components(target)},
            optional_ids=({c.id for c in owner.components if c.optional} if is_stack_target else set()),
            stack_of=self.stack_of,
            refused=lambda c, p: (self._HMAC_MANAGED_PARAM_MSG
                                  if self._is_hmac_managed_param(c, p)
                                  and p.name not in _allow_managed_params
                                  else f"{p.name}: derived: LHPC computes it" if _derived(p) else ""))
        # Not the global operator callsign (`set_operator_identity`): of local.toml this save writes `[remotes]` and `[pins]`.
        remote_patch, pin_patch, source_notes, source_errors = manual_pin.normalize(
            self.stacks(), target, owner.components if is_stack_target else (), remotes or {}, pins or {})
        inst = _instances.saved_inst(self, sid, self._config_band(target, band), inst)   # a band caller's: its band's
        if values and (_why := _instances.no_radio(self, sid, inst)):
            return ActionResult(False, f"Config not saved for '{target}': {_why}", next_commands=["lhpc hardware"],
                                data={"reason": "no-radio"})
        cfg_band = self._config_band(target, band, inst)                 # the defaults of the instance's band
        def _filled(changes):
            return config_save.fill_blanks(changes, switches=_STACK_SWITCHES, default_of=lambda p: self._param_default_canon(
                p, cfg_band, band, inst))
        errors += source_errors + listeners.param_conflicts(self, _filled(clean_params), inst)   # its instance's
        errors = errors or ([] if confirm_ssh_port else listeners.ssh_port_warning(self, _filled(clean_params), inst))
        # A new pin, or one whose address is new, is looked up here: the config lock never waits for the network.
        errors = errors or manual_pin.refused(self._system.runner.run, self._paths, seen := self.config(), self.stacks(), pin_patch, remote_patch)
        if errors:                                  # reject the whole bundle — zero mutation
            return ActionResult(False, f"Config not saved for '{target}'.", details=errors)
        _ohs_pending = _openhop_store.pending_rows(clean_params)
        _no, clean_params, targets, _ohs_recheck = _openhop_store.split_saves(self, target, clean_params, inst)
        if _no is not None:
            return _no
        clean_params = _filled(clean_params)               # after the split: openHop's file refuses a blank row
        local_path = self._paths.runtime_root / "config" / "local.toml"
        if remotes is not None or pins is not None:
            def _render_local(p, remote_patch=remote_patch, pin_patch=pin_patch):
                # Read inside the transaction lock and merged: the other tables and remotes stay. A malformed local.toml
                # raises, and the transaction rolls back.
                existing = _load_runtime_toml(self._paths, local_path)   # no-follow; ConfigError on corrupt
                manual_pin.refuse_joined(seen, self.config())
                data = dict(existing)                     # keep root scalars + every other table
                # The named components' keys alone (None clears). A `remotes` or `pins` that is no table raises.
                for table, asked, patch in (("remotes", remotes, remote_patch), ("pins", pins, pin_patch)):
                    if asked is not None:
                        _patch_local_table(self._paths, data, table, {vid: (val or None) for vid, val in patch.items()})
                return render_local_tables(data)          # type-safe, preserves root scalars
            targets.append(("local", local_path, _render_local, 0o600))
        # The apply modes for the hints: the marker decision fills them in inside the transaction
        # (`_restart_marker_target`), so that the hints and the marker go by the same changes.
        modes: set = set()
        _live_seen: dict = {}
        # Overrides alone are stored: a value equal to its default is not, so it follows the manifest when that default
        # changes. One that differs is stored, an empty one too. Of a component target, and of a name that several
        # components declare, the key is component-scoped (`__r__/__f__<comp>__<name>`), else flat.
        dup_run, dup_file = self._dup_names(target)

        def _store_key(kind, c, p):
            dup = dup_run if kind == "r" else dup_file
            if is_stack_target and p.name not in dup:
                return p.name if kind == "r" else f"file_{p.name}"          # unique -> flat
            return self._scoped_key(kind, c.id, p.name)                     # scoped

        # An identity param's default is empty (inherit, or required). Compared with the substituted {callsign}, a local
        # value equal to the global one would not be stored, and a later change of the global would change it.
        _counts = self._owner_param_counts(owner)

        def _default(ch):        # a stored or `chosen` (the CLI's set) spi_radio_default param has none
            if getattr(ch.param, "spi_radio_default", "") and (chosen or _instances.is_stored(
                    self, sid, cfg_band, inst, ch, _counts[ch.kind == "f"].get(ch.param.name, 0))):
                return None
            return ("" if getattr(ch.param, "validator", "") in self._IDENTITY_ENFORCE
                    else self._param_default_canon(ch.param, cfg_band, band, inst))
        stack_set, stack_remove, switched = config_save.plan_store(
            clean_params, clean_auto, key_of=lambda ch: _store_key(ch.kind, ch.comp, ch.param), default_of=_default,
            switches=_STACK_SWITCHES, stacks=self.stacks(), sid=sid,
            auto_on={c.id for st in self.stacks() for c in st.components if c.autostart_default})
        _gps_now = USE_GPS_PARAM in switched
        _want, _gps_default = switched.get(USE_GPS_PARAM, ("", ""))
        # A switch that flips under a running stack leaves its feed, claims and generated config on the old plan.
        # Refused here before anything is written, and checked again inside the transaction (`_gps_recheck`), as a start
        # can come in between.
        if _gps_now and _want != ("on" if self.gps_enabled_for(sid, inst) else "off"):
            # The rule of the recheck, on the snapshot at hand; the fresh one is taken inside the transaction.
            _live = self.gps_liveness_blockers([sid], snap=self._snapshot_or_none())
            if _live:
                return ActionResult(
                    False, f"Config not saved for '{target}': cannot change use_gps until stopped: "
                           f"{', '.join(_live)}.",
                    details=["  its feed, claims and generated config came from the "
                             "CURRENT setting"],
                    next_commands=[f"lhpc stack stop {k}" for k in _instances.stop_keys(self, sid)])

        def _gps_recheck(_pth=None):
            """The check again, inside the exclusive config transaction, for a start that came after the first one and
            took its feed, claims and config from the old switch: the saved value is read again and the snapshot is
            fresh. A snapshot that cannot be built refuses the save too. Raising rolls the transaction back."""
            if not _gps_now:
                return
            try:
                _cur = str(_load_runtime_toml(
                    self._paths, _stack_config_path(self._paths, sid, inst)       # the instance's own switch
                ).get(USE_GPS_PARAM, "")).strip().lower() or _gps_default
            except (OSError, ValueError, KeyError, ConfigError) as exc:
                raise ConfigError(f"could not re-read the saved use_gps for '{sid}': {exc}") from exc
            if _cur == _want:
                return                              # not a change -> nothing to serialize against
            # Judged over the stack's consumers and feeds and not by its main component: a feed can run on its own and
            # hold the receiver.
            _blockers = self.gps_liveness_blockers([sid], snap=self._gps_fresh_snapshot())
            if _blockers:
                raise ConfigError(
                    f"cannot change use_gps until stopped: {', '.join(_blockers)} ("
                    + "; ".join(f"lhpc stack stop {k}" for k in _instances.stop_keys(self, sid)) + ")")
        # Rendered inside the transaction lock as a merge into the stored file: the overrides over it, then the keys at
        # their default dropped. A raise rolls the transaction back.
        def _render_stack(pth, tgt=sid, b=cfg_band, setv=stack_set, rmv=stack_remove, i=inst):
            _gps_recheck(pth)               # no-op unless this save touches the switch
            _ohs_recheck()                  # openHop's file appeared or vanished since split_saves
            if _why := _instances.removed_radio(self, sid, i):
                raise ConfigError(_why)
            current = _load_runtime_toml(pth, _stack_config_path(pth, tgt, i))
            merged = config_save.overlay(current, setv, rmv)
            if sid == _meshcore_mode.STACK_ID and (_why := _meshcore_mode.save_refusal(self, merged, _ohs_pending, inst)):
                raise ConfigError(_why, reason=_meshcore_mode.REASON_REPEATER_NAME_REQUIRED)   # rolls the submission back, like identity
            if sid == _meshcore_mode.STACK_ID and (_why := _openhop_store.chat_name_refusal(self, current, merged, inst)):
                raise ConfigError(_why)                                    # same rollback
            if sid == _reticulum_interfaces.STACK_ID and (
                    _why := self._reticulum_internet_save_refusal(merged)):
                raise ConfigError(_why, reason=_reticulum_interfaces.REASON_ENDPOINT_INCOMPLETE)   # same rollback
            if _why := _instances.backend_save_refusal(self, sid, current, merged, i):
                raise ConfigError(_why)                                     # same rollback
            if _why := _reticulum_members.save_refusal(self, sid, current, merged, i):
                raise ConfigError(_why)                                     # a member's section checked first
            return render_stack_config(tgt, merged)
        targets.append(("stack", _stack_config_path(self._paths, sid, inst), _render_stack, 0o644))
        # The restart-required marker is a target of the same transaction: when it cannot be written the save rolls
        # back, so that a running stack does not hold changed restart-mode settings without the warning. What changes
        # and whether the stack runs is decided inside the lock (`_restart_marker_target`): a start can come in while
        # the save waits for it.
        if clean_params:                                # the instance's own restart marker
            targets.append(self._restart_marker_target(target, sid, band, cfg_band, clean_params,
                                                       modes, _live_seen, inst))
        try:
            _commit_config(self._paths, targets, held=self._holds_config_exclusive())
        except (ConfigError, PathContainmentError, OSError) as exc:      # OSError: a full or read-only disk
            return ActionResult(False, failed_save(exc, f"Config saved for '{target}'", f"Config not saved for '{target}'") + ".",
                                details=[str(exc)], data={"reason": exc.reason} if getattr(exc, "reason", "") else {})
        self._invalidate_config()               # saved operator/remotes visible immediately
        return ActionResult(True, f"Config saved for '{target}'.",
                            details=self._apply_hints(target, modes,
                                                      live=_live_seen.get("v")) + source_notes
                            + _reticulum_members.after_save(self, target, inst),
                            next_commands=[f"lhpc stack start {_instances.named(self, target, inst)}"])

    def boot_restore_enabled(self) -> tuple[bool, str]:
        """(enabled, reason). FAIL-CLOSED: enabled only when the [boot] config is VALID and
        restore is true — a malformed/mistyped switch disables restoration with the reason."""
        cfg = self.config().boot
        if not cfg.valid:
            return False, cfg.reason or "invalid [boot] config"
        return bool(cfg.restore), "" if cfg.restore else "disabled by [boot] restore"

    @invalidates_snapshot
    def set_boot_restore(self, enabled: bool) -> ActionResult:
        """Persist the boot auto-restore switch (applies at the NEXT boot)."""
        from .config import ConfigError, save_boot_restore
        if not isinstance(enabled, bool):
            return ActionResult(False, "boot restore switch must be a boolean")
        try:
            save_boot_restore(self._paths, enabled)
        except (OSError, ConfigError) as exc:
            return ActionResult(False, f"could not save the boot restore switch: {exc}")
        self._invalidate_config()
        state = "ON" if enabled else "OFF"
        return ActionResult(True, f"Boot auto-restore switched {state} — applies at the next boot.")

    @invalidates_snapshot
    def set_hardware_setup(self, setup_id: str | None = None) -> ActionResult:
        """Set the radio hardware setup (`[radio].hardware`, e.g. 'loraham'); no arg reports it. Without a hardware
        list, the list is written first from the setup (radio_start.setup_radios); an existing one is kept."""
        from . import config as _config
        setups = dict(self.hw_setups())
        if setup_id is None:
            cur = self.hardware_setup()
            return ActionResult(True, f"hardware setup: {cur} ({setups.get(cur, cur)})",
                                details=[f"  served band(s): {', '.join(self.radio_bands()) or '(none)'}",
                                         "  choose from: " + ", ".join(setups), *_radio_start.radio_list_lines(self)])
        if type(setup_id) is not str or setup_id not in setups:     # a list or dict is not hashable
            why = "" if type(setup_id) is str else f": a setup is named by a string (got {type(setup_id).__name__})"
            return ActionResult(False, f"unknown hardware setup {setup_id!r}{why}", details=["  choose from: " + ", ".join(setups)])
        rows_ok, rows_line = _radio_start.setup_radios(self._paths, setup_id)     # the hardware list first
        if not rows_ok:
            return ActionResult(False, f"hardware setup not set: {rows_line}")
        try:
            _config.save_hardware_setup(self._paths, setup_id)
        except (OSError, _config.ConfigError) as exc:
            return ActionResult(False, f"could not save hardware setup: {exc}", details=[f"  {rows_line}"])
        self._invalidate_config()
        return ActionResult(True, f"hardware setup set to {setup_id}", details=[f"  served band(s): {', '.join(self.radio_bands()) or '(none)'}", f"  {rows_line}"])

    def _snapshot_or_none(self):
        """The CURRENT (possibly memoized) snapshot, or None when it cannot be built — the
        callers treat that as a blocker rather than as "nothing is running"."""
        try:
            return self.build_snapshot()
        except Exception:
            return None

    @invalidates_snapshot
    def save_stack_config(self, target: str, values: dict, band: str = "") -> ActionResult:
        """Save a stack's run and file configuration through `save_config_bundle`. The keys of `values` are the API
        keys: `name` / `file_<name>`, or `component.name` / `file_<component.name>` when several components declare the
        name."""
        if self.stack(target) is None:
            return self._unknown_stack(target)
        return self.save_config_bundle(target, values=values, band=band)

    def _apply_hints(self, target: str, modes: set, live: bool | None = None) -> list[str]:
        """Human guidance on how a saved config change takes effect."""
        # `live`: what the restart-required marker found, so that the hint and the marker agree.
        running = self.stack_running(target) if live is None else live
        hints = []
        if "build" in modes:
            hints.append("Compile-time change — Rebuild (Build) the stack to apply.")
        if "restart" in modes:
            hints.append("Restart the stack to apply." if running
                         else "Start-time change — applies on the next Run.")
        if "live" in modes:
            hints.append("Runtime change — applied live.")
        return hints

    @invalidates_snapshot
    def save_component_remote(self, component_id: str, url: str) -> ActionResult:
        """Override a component's git remote, or clear it when `url` is blank. One repository has one
        remote, so every component of the same repository gets the change, in one locked write, and the result
        names the others."""
        from .config import save_component_remotes
        comp = next((c for st in self.stacks() for c in st.components
                     if c.id == component_id), None)
        group = ([d.id for d in manual_pin.repository(self.stacks(), comp)]
                 if comp is not None and comp.source else [component_id])
        if why := manual_pin.refused(self._system.runner.run, self._paths, self.config(), self.stacks(), {}, dict.fromkeys(group, url)):
            return ActionResult(False, "Remote override rejected.", details=why)
        try:
            save_component_remotes(self._paths, dict.fromkeys(group, url))
        except validators.ValidationError as exc:
            return ActionResult(False, "Remote override rejected.", details=[str(exc)])
        except ConfigLockBusy as exc:               # the config lock was refused: no file is malformed
            return ActionResult(False, "Remote override not saved.", details=[str(exc)])
        except ConfigError as exc:
            return ActionResult(False, "Remote override not saved.",
                                details=[f"local.toml is malformed and was preserved: {exc}"])
        self._invalidate_config()               # new remote visible to the next read
        extra = sorted(set(group) - {component_id})
        details = ([f"  one repository, one remote: it counts for {', '.join(extra)}"]
                   if extra else [])
        return ActionResult(True, "Remote override saved." if url.strip()
                            else "Remote override cleared.", details=details)

    # ---- file-based component config (the writer: service_config_files.py) -----

    def _file_config_components(self, target: str):
        # Owner-stack scoped for a stack target; JUST the targeted component for a direct component.
        return [c for c in self._target_components(target) if c.config_file]

    def file_config_values(self, target: str, band: str = "", inst=None) -> dict:
        """Stored file-config values (component-scoped `__f__<comp>__<name>`, else a UNIQUE flat
        `file_<name>`), falling back to the per-band default, then the FileParam default. An
        ambiguous flat value is NOT applied here (the start blocks; see `_config_ambiguity`)."""
        cfg_band = self._config_band(target, band, inst)
        owner = self._owner_stack(target)
        stored = _instances.store(self, self._owner_stack_id(target), cfg_band, inst)
        _, file_counts = self._owner_param_counts(owner)
        out = {}
        for c in self._file_config_components(target):
            for p in c.config_file.params:
                bd = self._band_default(p, cfg_band or band, inst)
                val = None if _derived(p) else self._resolve_stored(stored, "f", c.id, p.name, file_counts.get(p.name, 0))[0]
                out[p.name] = str(val) if val is not None else bd
        return out

    def _op_subst(self, text: str) -> str:
        op = self.config().operator
        return str(text).replace("{callsign}", op.callsign or "")

    def _reticulum_internet_save_refusal(self, merged: dict) -> str:
        """Why a Reticulum config save is refused, or "": an enabled Internet interface needs its endpoint in the same
        saved state, else each later start, a boot restore too, is blocked. The passphrase is in secrets.toml and not
        part of a save, so its pairing is checked when the config is generated."""
        vals = {}
        for name in (_reticulum_interfaces.ENABLED, _reticulum_interfaces.HOST,
                     _reticulum_interfaces.PORT):
            vals[name], _ = self._resolve_stored(merged, "f", _reticulum_interfaces.NODE_ID,
                                                 name, 1)
        return _reticulum_interfaces.endpoint_problem(vals)

    def operation_band(self, target: str, band: str = "") -> str:
        """The concrete band of a start or restart for a caller outside the locked launch section: the explicit one,
        else the running one, else an active GUI fallback's, else the primary, as a config band. "" for a stack without
        one. With one answer for all of them, a restart without a band does not show or save one band's identity beside
        another band's radio values."""
        # The daemon has no config store per band and keeps the hint (its radio's band). A fixed-band client has none
        # either and gets "": the band its manifest declares runs.
        hint = self._launch_band_hint(target, band)
        cb = self._config_band(target, hint)
        return cb or (hint if self._is_daemon_target(target) else "")

    def _form_run_params(self, comp):
        """The component's run params that the generic forms show. The HMAC-managed `password_file` is left out: a blank
        submission would bring back open auth, so the HMAC flow edits it."""
        return [p for p in comp.run_params if not self._is_hmac_managed_param(comp, p)]

    @staticmethod
    def _param_row(p, field: str, kind: str, value, saved: str, default: str, is_identity: bool,
                   comp_name: str = "", key: str = "", component: str = "",
                   locked: bool = False, locked_hint: str = "",
                   identity_hint: str = "", identity_note: str = "", note: str = "") -> dict:
        return {"field": field, "name": p.name, "key": key, "component": component,
                "kind": p.kind, "comp_name": comp_name,
                "group": getattr(p, "group", "") or "",      # the Settings card's sub-heading
                "locked": bool(locked), "locked_hint": locked_hint,
                "choices": list(p.choices), "label": p.label or p.name,
                "value": "" if value is None else str(value),
                "config_value": "" if saved is None else str(saved), "default": default,
                "advanced": bool(getattr(p, "advanced", False)),
                "validator": getattr(p, "validator", ""),
                "is_identity": bool(is_identity),
                "identity_hint": identity_hint, "identity_note": identity_note, "note": note,
                "min": getattr(p, "min", None), "max": getattr(p, "max", None)}

    @invalidates_snapshot
    def reset_config(self, target: str, band: str = "", inst=None) -> ActionResult:
        """Reset a stack's Config-page settings (run params, file config, autostart) to their defaults. Other keys in
        the file stay, as the daemon params (`dp_*`) and what the daemon panel alone shows (radio_start.card_keys),
        which has its own Reset."""
        if self.stack(target) is None:
            return self._unknown_stack(target)
        inst = _instances.saved_inst(self, target, self._config_band(target, band), inst)   # a band caller's
        cfg_band = self._config_band(target, band, inst)
        own = commands.own_rid(inst)
        if not own and not _instances.saved_insts(self, target):     # a list, but no radio of its bands
            return ActionResult(False, f"Config not reset: {target}: no radio of its bands in the hardware list")
        label = f"'{_instances.key(target, inst)}'" if own else f"'{target}'" + (f" ({cfg_band})" if cfg_band else "")
        # The generic Config form's run params: the HMAC-managed password_file is never reset here.
        run_names = {p.name for c in self.stack(target).components for p in self._form_run_params(c)}
        file_inst = inst if own else None                # one radio's own file, its ticks included
        cleared, _gps_busy = [], {}
        card = _radio_start.card_keys(self, target)

        def _normal(stored) -> list:
            return [k for k in stored if k not in card
                    and (k in run_names or k.startswith(("file_", "autostart_", "__r__", "__f__")))]

        def _render_reset(pth, i):
            # Rendered INSIDE the transaction lock from the LATEST file: clear ONLY the
            # normal-owned keys; dp_* + unrelated stay. Nothing to clear -> the file is not written.
            merged = merge_stack_values(pth, target, "", {}, inst=i)
            if not (normal := _normal(merged)):
                return None
            # Resetting use_gps is a GPS change and has the gate of a Settings save. Judged inside the lock, so that a
            # start cannot complete between the check and the write.
            if ("use_gps" in normal and str(merged["use_gps"]).strip().lower()
                    != use_gps_default(self.stacks(), target)):
                blockers = self.gps_liveness_blockers([target], snap=self._gps_fresh_snapshot())
                if blockers:
                    _gps_busy["v"] = blockers
                    raise ConfigError(f"use_gps in use by {', '.join(blockers)}")   # rolls back
            for k in normal:
                merged.pop(k)
            cleared.extend(normal)
            return render_stack_config(target, merged)
        # Every form param goes back to its default (the canon a save stores nothing for); the
        # marker renderer compares that with what the stack uses now, so only a param the reset
        # really changes reaches the restart-required marker — written in the same transaction.
        params = [(kind, c, p, "" if getattr(p, "validator", "") in self._IDENTITY_ENFORCE
                   else self._param_default_canon(p, cfg_band, band, inst))
                  for c in self.stack(target).components
                  for kind, ps in (("r", self._form_run_params(c)),
                                   ("f", c.config_file.params if c.config_file else ()))
                  for p in ps if kind == "r" or f"file_{p.name}" not in card]
        try:
            # ONE transaction for the instance's file and the marker: both are written, or neither is.
            apply_config_transaction(self._paths, [
                ("stack", _stack_config_path(self._paths, target, file_inst),
                 lambda pth: _render_reset(pth, file_inst), 0o644),
                self._restart_marker_target(target, target, band, cfg_band, params, set(), {}, inst)])
            if cleared:
                self._invalidate_config()
        except (ConfigError, PathContainmentError, validators.ValidationError, OSError) as exc:
            if (blockers := _gps_busy.get("v")):
                return ActionResult(False, f"Config reset blocked for {label}: cannot change "
                                    f"use_gps while {', '.join(blockers)} "
                                    f"{'is' if len(blockers) == 1 else 'are'} running "
                                    f"(lhpc stack stop {_instances.named(self, target, inst)})")
            return ActionResult(False, failed_save(exc, f"Config reset to defaults for {label}", f"Config reset blocked for {label}: "
                                                   "unsafe/malformed config (refused, not modified)") + f": {exc}")
        return ActionResult(True,
                            f"Config reset to defaults for {label}." if cleared
                            else f"{label} already at defaults.",
                            next_commands=[f"lhpc stack start {_instances.named(self, target, inst)}"])
