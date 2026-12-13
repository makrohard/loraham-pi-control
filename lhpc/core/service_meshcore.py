"""Mixin of ControllerService: the MeshCore mode, identity guard and position.

Adapters import lhpc.core.services only. Split from service_params.py unchanged."""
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
        """Files that may already hold the MeshCore identity, newest-authority first, from the MANIFEST (never
        hardcoded paths): the generated config, then (the template only) the upstream template it is built from, where
        an operator may have pinned the identity by hand. G1-K4B 2: an instance adopts only its own generated file."""
        hit = self._component_index().get(MESHCORE_COMPONENT)
        comp = hit[1] if hit else None
        fc = getattr(comp, "config_file", None) if comp else None
        if fc is None:
            return ()
        out = []
        inst = self._meshcore_inst(inst)
        rid = commands.own_rid(inst)
        own = inst.subst(fc.path_template) if rid and fc.path_template else fc.path
        # the shared base is one file for every radio: two instances could adopt one key (moved by hand, DEC-W384i)
        for raw, is_base in ((own, False),) + (() if rid else ((fc.base, True),)):
            if not raw:
                continue
            # An lhpc-shipped asset base is OUR read-only packaged file: it never
            # carries an identity, and resolving it against the runtime root would
            # (correctly) refuse containment — which must not block adoption.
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
        """The STATIC coordinates for a MeshCore start — `(position, message)`.

          * `({...}, "")`     — write these coordinates into the config;
          * `({}, note)`      — write none, and strip any stale pair;
          * `(None, reason)`  — REFUSE the start; nothing has been touched yet.

        Only `fixed` produces coordinates. Every LIVE source is served by the `meshcore-gps`
        bridge instead, which feeds NMEA to the node continuously — so its position follows
        the box instead of freezing at whatever it was when the stack started. Writing a
        snapshot as well would hand the node a stale fallback to revert to the moment the
        live feed aged out, defeating the staleness clearing on both sides.

        Liveness for a live source is therefore the FEED's business, gated by the bridge's
        readiness exactly as it is for Meshtastic and MeshCom — not by a refusal here.
        """
        from .gps import CONSUMER_MESHCORE, plan_from_config
        # `_run_order` is None for an unknown target — the caller reports that properly a
        # moment later, so say "no position" rather than raising out of the start path.
        if not any(c.id == MESHCORE_COMPONENT for _s, c in (self._run_order(target, inst) or ())):
            return {}, ""                              # not a MeshCore start
        if not self._meshcore_consumes_position(self.gps_owner_stack(target)):
            return {}, ""                              # repeater-only: nothing reads it
        if not self.gps_enabled_for(target, inst):
            return {}, ""                              # use_gps off — omit, never refuse
        plan = plan_from_config(self.config())
        if not plan.valid:
            # A broken [gps] table is NOT an ordinary "off": the operator asked for a
            # position and we cannot tell what they meant.
            return None, (f"the global position source is not usable: "
                          f"{plan.reason or 'invalid [gps] configuration'}")
        if plan.needs_bridge(CONSUMER_MESHCORE):
            return {}, ""                              # the live feed owns the position
        if plan.is_fixed:
            # NORMALISE, never pass the saved strings through: `[gps]` validates with
            # `float()`, which accepts forms TOML rejects — a European `fixed_lon = "007.6"`
            # is a valid position and an invalid TOML number.
            try:
                return ({"lat": f"{float(plan.fixed_lat):.7f}",
                         "lon": f"{float(plan.fixed_lon):.7f}"}, "")
            except (TypeError, ValueError):
                return None, ("the configured fixed position is not a pair of numbers — "
                              "set it again with `lhpc gps --lat <n> --lon <n>`")
        return {}, ""                                  # deliberately off

    @invalidates_snapshot
    def meshcore_identity_guard(self, comps) -> str:
        """Rescue the MeshCore identity before an operation replaces or removes its source.

        Returns "" to proceed, or a reason to REFUSE with. Call it after the authoritative
        refusal/running checks, with the operation's locks held, and before the first source
        or config deletion — an identity that still lives only in a file we are about to
        overwrite has to be copied out first, or the node silently comes back as a stranger.

        Adopts only: an operator updating or uninstalling a MeshCore they never ran must not
        end up with a freshly minted key. A candidate that is present but invalid refuses,
        rather than letting the destructive step proceed over an identity we could not read.
        """
        if not any(getattr(c, "id", "") == MESHCORE_COMPONENT for c in comps):
            return ""
        from . import meshcore_identity
        try:
            from .commands import stack_instances
            for inst in stack_instances(self._component_index()[MESHCORE_COMPONENT][0], self._paths):   # each its own
                meshcore_identity.adopt_identity(self._paths, self.meshcore_identity_candidates(inst), rid=inst.rid)
        except meshcore_identity.MeshCoreIdentityError as exc:
            return str(exc)
        except (OSError, PathContainmentError) as exc:
            return f"could not preserve the MeshCore identity: {exc}"
        return ""

    def _controller_secret(self, name: str, inst=None) -> str:
        """Resolve a `secret_file` FileParam to its value, creating it if this is first use.

        Config generation is the ONE place allowed to mint a MeshCore identity: every other
        caller adopts only. An unusable existing key raises rather than being replaced.
        """
        from . import meshcore_identity
        rid = inst.rid if inst is not None and inst.rid else ""       # 7f: the instance's own (13.8: no legacy adoption)
        if name == meshcore_identity.IDENTITY_FILENAME:
            return meshcore_identity.ensure_identity(self._paths, self.meshcore_identity_candidates(inst), rid=rid)
        if name == meshcore_identity.REPEATER_JWT_FILENAME:
            return meshcore_identity.ensure_password(self._paths, name, rid)
        raise ValueError(f"unknown controller secret {name!r}")

    def meshcore_mode(self, inst=None) -> str:
        """The MeshCore stack's SAVED (desired) mode (`meshcore_mode.MODES`), read from the node's
        `mode` setting exactly like every other param — the mode the next start runs in. `chat`
        (the default, the mode every box ran before the setting existed) when the stack or the
        param is absent (a synthetic manifest). A corrupt stack config raises `ConfigError` like
        every other read of it: the fail-closed contract, never a silent default."""
        from . import meshcore_mode as _mm
        hit = self._component_index().get(_mm.NODE_ID)
        fc = getattr(hit[1], "config_file", None) if hit else None
        if fc is None or not any(p.name == "mode" for p in fc.params):
            return _mm.DEFAULT_MODE
        if commands.own_rid(inst):          # 7f: an instance's own store's mode (DEC-W52)
            return _mm.normalize(self.file_config_values(_mm.NODE_ID, "", inst).get("mode", _mm.DEFAULT_MODE))
        return _mm.normalize(self._resolved_param_value(_mm.STACK_ID, "file", _mm.NODE_ID, "mode"))

    def _meshcore_inst(self, inst=None):
        """The MeshCore instance whose files a caller means: its own; without a radio (a band caller until K6) the one
        write_config_files writes for (instances.copy_of: its running radio, else the band's first)."""
        if commands.own_rid(inst):
            return inst
        return _instances.copy_of(self, _meshcore_mode.STACK_ID, band=getattr(inst, "band", "") or "")[0] or inst

    def _meshcore_running_role(self, inst=None):
        """The copy's node's RUNNING mode: the `[repeater] role` of its GENERATED config (written only by a start, so a
        saved-but-not-restarted change never flips a healthy node), or None when it cannot be read (G1-C40)."""
        import tomllib
        hit = self._component_index().get(_meshcore_mode.NODE_ID)
        fc = getattr(hit[1], "config_file", None) if hit else None
        inst = self._meshcore_inst(inst)
        if fc is not None:
            try:
                dest = self._resolve_config_dest(hit[1], inst.subst(fc.path_template) if commands.own_rid(inst) and fc.path_template else fc.path, for_base=False)   # the instance's own file
                if dest.status == "ok" and dest.path is not None:
                    raw = runtime_fs.read_bytes(self._paths, dest.path)
                    role = (tomllib.loads(raw.decode("utf-8", "replace"))
                            .get("repeater", {}) or {}).get("role")
                    if role:
                        return _meshcore_mode.normalize(role)
            except (OSError, PathContainmentError, ValueError, UnicodeError):
                pass                       # unreadable/absent generated file: unknown
        return None

    def meshcore_running_mode(self, inst=None) -> str:   # status and logic: the instance's running role, else saved
        return self._meshcore_running_role(inst) or self.meshcore_mode_display(inst) or _meshcore_mode.DEFAULT_MODE

    def meshcore_mode_display(self, inst=None) -> str:
        """The SAVED mode for read-only surfaces (status, the console, stop verification): ""
        when the stack config cannot be read. Those surfaces must keep working for every stack
        with one broken MeshCore file; the START path reads `meshcore_mode()` itself and fails
        closed on the same file."""
        try:
            return self.meshcore_mode(inst)             # K8f S4-2 (D2-CTX B1): the radio's own mode
        except ConfigError:
            return ""
