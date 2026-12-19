"""Mixin of ControllerService: the MeshCore mode, identity guard and position."""
from __future__ import annotations

from . import commands, runtime_fs
from . import instances as _instances
from . import meshcore_mode as _meshcore_mode
from .config import ConfigError
from .paths import PathContainmentError
from .service_params import MESHCORE_COMPONENT
from .snapshot_memo import invalidates_snapshot


class MeshcoreModeMixin:

    def meshcore_identity_candidates(self, inst=None) -> tuple:
        """Files that may already hold the MeshCore identity, in the order they are tried, from the manifest: the
        generated config, then, without a radio, the base file it is built from, where an operator may have pinned the
        identity by hand."""
        hit = self._component_index().get(MESHCORE_COMPONENT)
        comp = hit[1] if hit else None
        fc = getattr(comp, "config_file", None) if comp else None
        if fc is None:
            return ()
        out = []
        inst = self._meshcore_inst(inst)
        rid = commands.own_rid(inst)
        own = inst.subst(fc.path_template) if rid and fc.path_template else fc.path
        # the shared base is one file for every radio: two instances could adopt one key
        for raw, is_base in ((own, False),) + (() if rid else ((fc.base, True),)):
            if not raw:
                continue
            # An asset base ships with LHPC: no operator's identity is in it.
            if is_base and raw.startswith("{asset}"):
                continue
            try:
                dest = self._resolve_config_dest(comp, raw, for_base=is_base)
            except (OSError, PathContainmentError, ValueError):
                continue
            if dest.status == "ok" and dest.path is not None:
                out.append(dest.path)
        return tuple(out)

    def meshcore_position(self, target: str, inst=None) -> tuple[dict | None, str]:
        """The static coordinates for a MeshCore start, `(position, message)`:

          * `({...}, "")`: write these coordinates into the config;
          * `({}, "")`: write none;
          * `(None, reason)`: refuse the start.

        Only a `fixed` source gives coordinates. A live one comes through the `meshcore-gps` bridge, and a snapshot
        written beside it would be a stale fallback once that feed ages out."""
        from .gps import CONSUMER_MESHCORE, plan_from_config
        # `_run_order` is None for an unknown target.
        if not any(c.id == MESHCORE_COMPONENT for _s, c in (self._run_order(target, inst) or ())):
            return {}, ""                              # not a MeshCore start
        if not self._meshcore_consumes_position(self.gps_owner_stack(target)):
            return {}, ""                              # repeater-only: nothing reads it
        if not self.gps_enabled_for(target, inst):
            return {}, ""                              # use_gps off
        plan = plan_from_config(self.config())
        if not plan.valid:
            # A broken [gps] table is no "off": the operator asked for a position.
            return None, (f"the global position source is not usable: "
                          f"{plan.reason or 'invalid [gps] configuration'}")
        if plan.needs_bridge(CONSUMER_MESHCORE):
            return {}, ""                              # the live feed owns the position
        if plan.is_fixed:
            # Normalised: `float()` accepts "007.6", which TOML refuses as a number.
            try:
                return ({"lat": f"{float(plan.fixed_lat):.7f}",
                         "lon": f"{float(plan.fixed_lon):.7f}"}, "")
            except (TypeError, ValueError):
                return None, ("the configured fixed position is not a pair of numbers — "
                              "set it again with `lhpc gps --lat <n> --lon <n>`")
        return {}, ""

    @invalidates_snapshot
    def meshcore_identity_guard(self, comps) -> str:
        """Rescue the MeshCore identity before an operation replaces or removes its source: "" to proceed, else the
        reason to refuse. Call it with the operation's locks held, before the first source or config deletion: an
        identity that lives only in a file about to go would be lost with it.

        It adopts and never mints: an update or uninstall of a MeshCore that never ran must not leave a new key. A
        candidate that is present but invalid refuses."""
        if not any(getattr(c, "id", "") == MESHCORE_COMPONENT for c in comps):
            return ""
        from . import meshcore_identity
        try:
            from .commands import stack_instances
            for inst in stack_instances(self._component_index()[MESHCORE_COMPONENT][0], self._paths):
                meshcore_identity.adopt_identity(self._paths, self.meshcore_identity_candidates(inst), rid=inst.rid)
        except meshcore_identity.MeshCoreIdentityError as exc:
            return str(exc)
        except (OSError, PathContainmentError) as exc:
            return f"could not preserve the MeshCore identity: {exc}"
        return ""

    def _controller_secret(self, name: str, inst=None) -> str:
        """The value of a `secret_file` FileParam, created on first use. For config generation; the identity guard only
        adopts. An unusable existing key raises and is not replaced."""
        from . import meshcore_identity
        rid = inst.rid if inst is not None and inst.rid else ""       # the instance's own
        if name == meshcore_identity.IDENTITY_FILENAME:
            return meshcore_identity.ensure_identity(self._paths, self.meshcore_identity_candidates(inst), rid=rid)
        if name == meshcore_identity.REPEATER_JWT_FILENAME:
            return meshcore_identity.ensure_password(self._paths, name, rid)
        raise ValueError(f"unknown controller secret {name!r}")

    def meshcore_mode(self, inst=None) -> str:
        """The saved mode (`meshcore_mode.MODES`), the one the next start runs in, from the node's `mode` setting; the
        default when the stack or the setting is absent. A corrupt stack config raises `ConfigError`, so a start does
        not run in the default mode by mistake."""
        from . import meshcore_mode as _mm
        hit = self._component_index().get(_mm.NODE_ID)
        fc = getattr(hit[1], "config_file", None) if hit else None
        if fc is None or not any(p.name == "mode" for p in fc.params):
            return _mm.DEFAULT_MODE
        if commands.own_rid(inst):          # an instance's own store
            return _mm.normalize(self.file_config_values(_mm.NODE_ID, "", inst).get("mode", _mm.DEFAULT_MODE))
        return _mm.normalize(self._resolved_param_value(_mm.STACK_ID, "file", _mm.NODE_ID, "mode"))

    def _meshcore_inst(self, inst=None):
        """The MeshCore instance whose files a caller means: its own; without a radio the one instances.copy_of picks
        for the band."""
        if commands.own_rid(inst):
            return inst
        return _instances.copy_of(self, _meshcore_mode.STACK_ID, band=getattr(inst, "band", "") or "")[0] or inst

    def _meshcore_running_role(self, inst=None):
        """The node's running mode: the `[repeater] role` of its generated config, not the saved setting, which may be
        newer; None when the role cannot be read."""
        import tomllib
        hit = self._component_index().get(_meshcore_mode.NODE_ID)
        fc = getattr(hit[1], "config_file", None) if hit else None
        inst = self._meshcore_inst(inst)
        if fc is not None:
            try:
                dest = self._resolve_config_dest(hit[1], inst.subst(fc.path_template) if commands.own_rid(inst) and fc.path_template else fc.path, for_base=False)
                if dest.status == "ok" and dest.path is not None:
                    raw = runtime_fs.read_bytes(self._paths, dest.path)
                    role = (tomllib.loads(raw.decode("utf-8", "replace"))
                            .get("repeater", {}) or {}).get("role")
                    if role:
                        return _meshcore_mode.normalize(role)
            except (OSError, PathContainmentError, ValueError, UnicodeError):
                pass                       # unreadable/absent generated file: unknown
        return None

    def meshcore_running_mode(self, inst=None) -> str:   # the running role, else the saved mode
        return self._meshcore_running_role(inst) or self.meshcore_mode_display(inst) or _meshcore_mode.DEFAULT_MODE

    def meshcore_mode_display(self, inst=None) -> str:
        """The saved mode for read-only surfaces: "" when the stack config cannot be read, so one broken MeshCore file
        does not break them; `meshcore_mode()` raises."""
        try:
            return self.meshcore_mode(inst)
        except ConfigError:
            return ""
