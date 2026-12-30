"""Mixin of ControllerService: the generation of each component's own config file."""
from __future__ import annotations

import os
import re
import sys
from contextlib import contextmanager
from pathlib import Path

from . import commands, runtime_fs, spi_mode, validators
from . import daemon_params as _dp
from . import instances as _instances
from . import meshcore_mode as _meshcore_mode
from . import openhop_store as _openhop_store
from . import radio_start as _radio_start
from . import reticulum_interfaces as _reticulum_interfaces
from . import reticulum_members as _reticulum_members
from . import reticulum_node as _reticulum_node
from . import rflog as _rflog
from . import web_client as _web_client
from .config import (
    ConfigError,
    load_secrets,
    render_keyval,
    update_ini,
    update_toml,
    update_yaml,
)
from .paths import PathContainmentError
from .service_base import ConfigWrite
from .service_params import (
    _IDENTITY_SECRET,
    _POSITION_PARAMS,
    _REPEATER_SECRETS,
    MESHCORE_COMPONENT,
)
from .snapshot_memo import invalidates_snapshot


class ConfigFilesMixin:

    @invalidates_snapshot
    def write_config_files(self, target: str, band: str = "",
                           overrides: dict | None = None,
                           position: dict | None = None, inst=None, _render_only: bool = False,
                           _panel: dict | None = None) -> list[ConfigWrite]:
        """(Re)generate the config file of each file-config component of `target` from its stored values. The results
        (written / no-base / failed / member-skipped) let a start block on a failure instead of launching with a stale
        or absent file. `_render_only` does not write the config file: its result `rendered` has the text.

        `overrides` ({param_name: value}) win over the stored values and are not saved here: a start's inherited
        identity (`_materialize_inherited_identity`) or a save's values while they are checked.
        `position` ({"lat": …, "lon": …} from `meshcore_position`): MeshCore's static position, for a `fixed` source;
        empty omits the coordinate keys, which also removes a stale pair.
        `inst`: the instance whose files these are; without one, the instance of `band` (`instances.copy_of`)."""
        inst = inst if commands.own_rid(inst) else _instances.copy_of(self, self.stack_of(target) or target, band=band)[0] or inst
        cfg = self.config()
        op = cfg.operator
        runtime = str(self._paths.runtime_root)
        # Secrets are a separate trust layer: read only when a parameter declares one, so an unreadable secrets.toml
        # does not break generation for a stack without secrets.
        _secrets_box = {}

        def secrets():
            if "v" not in _secrets_box:
                _secrets_box["v"] = load_secrets(self._paths)
            return _secrets_box["v"]
        cfg_band = self._config_band(target, band)
        # Injection guard, not identity policy: a corrupted callsign from local.toml must not reach a config file.
        # Empty stays empty: an identity param then renders its own value or nothing, never a placeholder.
        call = str(op.callsign or "").strip()
        if call and not re.fullmatch(r"[A-Za-z0-9/-]{1,11}", call):
            call = ""

        # The radio hardware setup is a controller setting (`[radio].hardware`), not a stack parameter.
        hardware = str(getattr(getattr(cfg, "radio", None), "hardware", "") or "")

        # The GPS device comes from the resolved GPS plan, like the lifecycle's. It is empty when GPS is off or the
        # consumer needs no device, and its `omit_if_empty` key is then left out.
        direct, no_stick = _radio_start.direct_tokens(self, target, inst)
        tokens = {**self._gps_config_values(target, inst), **direct,
                  "{instance_mac}": _instances.instance_mac(self, commands.own_rid(inst))}

        def subst(text: str) -> str:
            out = (text.replace("{callsign}", call)
                       .replace("{runtime}", runtime)
                       .replace("{hardware}", hardware)
                       .replace("{band}", cfg_band)     # for per-band config keys
                       .replace("{lhpc_python}", sys.executable))
            for token, value in tokens.items():
                out = out.replace(token, value)
            return out

        stored = self.file_config_values(target, band, inst)
        over = overrides or {}
        written: list[ConfigWrite] = []

        def _values(c, fc, inst, stored, rendered_mode, owner=True):
            """(values, why) of component `c`'s file params for one instance (`stored`: its saved values); a node
            member's (`owner` False) renders only its LoRa section, so the Internet interface's rules are the owner's."""
            values = {}
            secret_error, panel = "", None
            for p in fc.params:
                if getattr(p, "secret_ref", ""):
                    # Separate trust layer: never `over`, never `stored`, never a default.
                    table, _, key = p.secret_ref.partition(".")
                    try:
                        loaded = secrets()
                    except ConfigError as exc:
                        # A refused secrets file is reported as a failed generation, not raised.
                        secret_error = str(exc)
                        break
                    val = (loaded.get(table) or {}).get(key)
                    if not isinstance(val, str) or not val.strip():
                        # An empty secret would ship an unauthenticated interface that looks configured: leave the
                        # key out (the opt-in feature stays off) or block the write.
                        if getattr(p, "omit_if_empty", False):
                            values[p.name] = ""
                            continue
                        secret_error = f"required secret [{table}] {key} is missing or empty in config/secrets.toml"
                        break
                    values[p.name] = val
                    continue
                if p.hidden and p.name in _POSITION_PARAMS and c.id == MESHCORE_COMPONENT:
                    # Controller-owned: not read from `over` or `stored`, so a per-start override or a hand-edited
                    # stack config cannot put a position on the air that the GPS plan did not give.
                    values[p.name] = str((position or {}).get(p.name, "") or "")
                    continue
                if c.id == MESHCORE_COMPONENT and (_oh := _openhop_store.rendered(self, p.name, target, inst)) is not None:
                    values[p.name] = _oh                # openHop's rows: blank where its own file holds the value
                    continue
                if getattr(p, "secret_file", ""):
                    # Controller-managed secret (`secret_ref` is the operator's own): never from `over`, `stored` or a
                    # default; a missing one is created here. It is resolved only when the rendered mode runs the node
                    # that owns it, so a fault in an unused one does not block the start.
                    if c.id == MESHCORE_COMPONENT and (
                            (p.secret_file in _REPEATER_SECRETS
                             and not _meshcore_mode.repeater_on(rendered_mode))
                            or (p.secret_file == _IDENTITY_SECRET
                                and not _meshcore_mode.chat_identity_required(rendered_mode))):
                        values[p.name] = ""            # blank -> the base is left untouched
                        continue
                    try:
                        values[p.name] = self._controller_secret(p.secret_file, inst)
                    except (OSError, PathContainmentError, ValueError) as exc:
                        secret_error = str(exc)
                        break
                    continue
                if getattr(p, "from_panel", "") and self._panel_owned(target, inst):
                    # On the daemon backend the value is the daemon panel's.
                    sid = self._owner_stack_id(target)
                    if panel is None and (commands.own_rid(inst)) in (_panel or {}):
                        panel = _panel[inst.rid]        # the section a panel Save is checking, not saved yet
                    if panel is None:
                        panel, secret_error = _radio_start.panel_section(self, sid, commands.own_rid(inst), raw=fc.fmt == "env")
                        if secret_error:
                            break
                    values[p.name] = panel.get(_dp.SECTION_KEYS[p.from_panel], "")
                    if fc.fmt == "env":
                        values[p.name] = _dp.own_value(sid, p.from_panel, values[p.name], store=True)
                    elif c.id == "meshcore-node" and p.from_panel not in ("POWER", *_radio_start.instance_dp(self, sid, commands.own_rid(inst))):
                        values[p.name] = ""             # not saved on the card: the preset decides, also one picked for this start
                    continue
                if (bv := _instances.backend_value(self, self._owner_stack_id(target), c, p, inst)) is not None:
                    values[p.name] = bv                 # the instance's backend decides
                    continue
                if p.name == _rflog.MESHTASTIC_TRACE_PARAM and c.id == _rflog.entry("meshtastic").writer:
                    # Derived from the `rf_log` switch alone, never from `over` or `stored`: it decides whether
                    # meshtasticd gets a `Logging.TraceFile` path (off: the key is left out).
                    values[p.name], secret_error = _radio_start.meshtastic_trace(
                        self, runtime, _rflog.is_on(self._resolved_param_value(
                            target, "run", c.id, _rflog.RF_LOG_PARAM, band, inst=inst)), commands.own_rid(inst))
                    continue
                default = inst.subst(p.default_template) if inst is not None and inst.rid and p.default_template else p.default
                raw = over.get(p.name, stored.get(p.name, p.default))
                raw = default if raw == p.default else raw        # an instance's own controller paths
                raw, default = (v.replace("{rid}", commands.own_rid(inst) or "{rid}") if isinstance(v, str) else v for v in (raw, default))   # the default too: the fallback below
                if c.id == _web_client.DAEMON and p.key == "RootPath":
                    raw = _web_client.current_root(raw, runtime, p.default)
                try:
                    values[p.name] = validators.validate_param(p, raw)
                except validators.ValidationError:
                    # An airtime limit stays as stored: the check below names it.
                    values[p.name] = raw if p.name in _reticulum_interfaces.AIRTIME else default
            if not secret_error and c.id == _reticulum_interfaces.NODE_ID:
                values.update(_reticulum_interfaces.announce_limits(values))
                # Checked here, where the passphrase is known: an unusable airtime limit, an enabled Internet interface
                # with an incomplete endpoint or half an IFAC block the start with a message instead of giving RNS a
                # config it cannot construct, or an IFAC that silently passes nothing.
                secret_error = (_reticulum_interfaces.airtime_problem(values, self._panel_owned(target, inst))
                                or (_reticulum_interfaces.problem(values) if owner else ""))
            return values, secret_error

        for c in self._file_config_components(target):
            fc = c.config_file
            # The saved MeshCore mode, read before the rows because the identity row precedes the mode row.
            rendered_mode = ""
            if c.id == MESHCORE_COMPONENT:
                rendered_mode = _meshcore_mode.normalize(stored.get("mode", _meshcore_mode.DEFAULT_MODE))
            values, why = _values(c, fc, inst, stored, rendered_mode)
            secret_error = no_stick if no_stick and any(p.default == "{usb_device}" for p in fc.params) else why
            members = []                    # the node's other interfaces, each from its own store and band
            if not secret_error and c.id in (_reticulum_interfaces.NODE_ID, MESHCORE_COMPONENT) and inst is not None and inst.rid:
                secret_error = _radio_start.ensure_rf_dir(self, inst.rid)   # they write logs/<rid>/ and may run without its daemon
                for m in _instances.node_members(self, self._owner_stack_id(target), inst.rid):
                    if m_why := _radio_start.ensure_rf_dir(self, m.rid):
                        written.append(ConfigWrite(c.id, m.rid, "member-skipped", m_why))
                        continue
                    m_values, m_why = _values(c, fc, m, self.file_config_values(target, m.band, m), rendered_mode,
                                              owner=False)
                    if m_why:                       # that member is left out, never the owner's failure
                        written.append(ConfigWrite(c.id, m.rid, "member-skipped", m_why))
                        continue
                    # `{band}` is the one token the renderer's `subst` fills from the OWNER's band: a member's own here
                    members.append((m.rid, {k: v.replace("{band}", m.band) if isinstance(v, str) else v
                                            for k, v in m_values.items()}))
            if secret_error:
                # The message names the LOCATION of the secret, never its value.
                written.append(ConfigWrite(c.id, str(fc.path), "failed", secret_error))
                continue
            dest = self._resolve_config_dest(c, inst.subst(fc.path_template) if inst is not None and inst.rid and fc.path_template else fc.path)
            if dest.status != "ok":
                written.append(ConfigWrite(c.id, dest.detail_path, dest.status, dest.detail))
                continue
            out_path = dest.path
            if fc.fmt in ("toml-update", "yaml-update", "ini-update"):
                base = self._resolve_config_dest(c, fc.base, for_base=True)
                if base.status != "ok":
                    written.append(ConfigWrite(c.id, base.detail_path, "failed", base.detail))
                    continue
                try:
                    base_text = self._read_contained(c, base)
                except (OSError, PathContainmentError) as exc:
                    written.append(ConfigWrite(c.id, str(base.path), "no-base", str(exc)))
                    continue
                updater = {"toml-update": update_toml, "yaml-update": update_yaml,
                           "ini-update": update_ini}[fc.fmt]
                try:
                    if c.id == _reticulum_interfaces.NODE_ID and inst is not None and inst.rid and fc.fmt == "ini-update":
                        rendered = update_ini(_reticulum_node.expand(base_text, [inst.rid, *(r for r, _v in members)]),
                                              _reticulum_node.for_owner(fc.params, inst.rid), values, subst)
                        for rid, m_values in members:           # members: their own values, disabled (attached later)
                            rendered = update_ini(rendered, _reticulum_node.for_member(fc.params, rid), m_values, subst)
                    else:
                        rendered = updater(base_text, fc.params, values, subst)
                    text = spi_mode.render(fc.fmt, rendered)
                except ValueError as exc:
                    written.append(ConfigWrite(c.id, str(out_path), "failed", str(exc)))
                    continue
            elif fc.fmt == "env":
                # KEY=value (no spaces, no header) for split-on-'=' parsers.
                text = render_keyval(fc.params, values, subst, sep="=", comment=False)
            else:
                text = render_keyval(fc.params, values, subst)
            if _render_only:                                # the text as it would be written
                written.append(ConfigWrite(c.id, str(out_path), "rendered", text))
                continue
            try:
                if c.id == _reticulum_interfaces.NODE_ID:
                    _reticulum_members.forget_paths(self, text)
                if dest.policy == "runtime":
                    runtime_fs.atomic_write(self._paths, out_path, text, fc.mode)
                else:
                    # The relative path, so containment is proven before any directory is created.
                    self._write_source_config(c, dest.detail_path, text)
                written.append(ConfigWrite(c.id, str(out_path), "written"))
            except (OSError, PathContainmentError) as exc:
                # Reported, so a start can block instead of launching with a stale or absent config.
                written.append(ConfigWrite(c.id, str(out_path), "failed", str(exc)))
        return written

    def _resolve_config_dest(self, c, raw: str, for_base: bool = False):
        """Resolve a FileConfig path/base into one of four policies:
          * asset    — `{asset}/...`: a template SHIPPED as lhpc package data (bases only);
          * runtime  — `{runtime}/...` only, resolved through `Paths.under` (containment);
          * source   — a RELATIVE path under the managed source root;
          * (reject) — an arbitrary absolute path, unknown placeholder, or traversal.
        Returns a small result with `.status` ("ok"/"failed"),
        `.policy`, `.path`, `.detail`, `.detail_path`."""
        from types import SimpleNamespace
        if raw == "{asset}" or raw.startswith("{asset}/"):
            # A packaged base is read from lhpc's own data at generation time, so it always matches the installed
            # version. Package data is read-only: never a generated destination.
            rel = raw[len("{asset}"):].lstrip("/")
            parts = [p for p in rel.split("/") if p]
            if not for_base:
                return SimpleNamespace(status="failed", policy="reject", path=None, detail_path=raw,
                                       detail="{asset} is read-only package data — it cannot be a "
                                              "generated config destination")
            if not parts or any(p in ("..", ".") for p in parts):
                return SimpleNamespace(status="failed", policy="reject", path=None, detail_path=raw,
                                       detail="unsafe packaged-base path")
            return SimpleNamespace(status="ok", policy="asset", path=Path("/".join(parts)),
                                   detail="", detail_path=raw)
        if raw == "{runtime}" or raw.startswith("{runtime}/"):
            rel = raw[len("{runtime}"):].lstrip("/")
            parts = [p for p in rel.split("/") if p]
            try:
                p = self._paths.under(*parts) if parts else self._paths.runtime_root
            except PathContainmentError as exc:
                return SimpleNamespace(status="failed", policy="runtime", path=None,
                                       detail=f"runtime path escapes root: {exc}", detail_path=raw)
            return SimpleNamespace(status="ok", policy="runtime", path=p, detail="", detail_path=raw)
        if raw.startswith(("/", "{")) or ".." in raw.split("/"):
            return SimpleNamespace(status="failed", policy="reject", path=None, detail_path=raw,
                                   detail="config path must be {runtime}/... or a relative source path")
        # relative -> managed source destination
        if not c.source:
            return SimpleNamespace(status="failed", policy="reject", path=None, detail_path=raw,
                                   detail="a relative config path requires a managed source")
        src_dir = self._paths.resolve_source(c.source.path)
        return SimpleNamespace(status="ok", policy="source", path=src_dir / raw,
                               detail="", detail_path=raw)

    def _read_contained(self, c, dest) -> str:
        """Read a config base: a packaged one through importlib.resources, a runtime one through runtime_fs (no-follow),
        a source one through the no-follow walk of `_open_source_parent`."""
        if dest.policy == "asset":
            from .assets import asset_text
            return asset_text(str(dest.path))
        if dest.policy == "runtime":
            from . import runtime_fs
            return runtime_fs.read_text(self._paths, dest.path)
        return self._read_source_base(c, dest.detail_path)

    @contextmanager
    def _open_source_parent(self, c, rel_path: str):
        """Yield (parent_fd, leaf_name) in the managed source. Each directory below the runtime root is opened relative
        to its parent's fd with `O_DIRECTORY|O_NOFOLLOW`: a symlink is refused. The caller guards the leaf."""
        # The walk starts at the runtime root: opening the resolved source root in one os.open would guard its last
        # component only and follow a symlink swapped in above it (e.g. `src` -> /elsewhere).
        src_parts = [p for p in Path(c.source.path).parts if p not in ("", ".")]
        leaf_parts = [p for p in Path(rel_path).parts if p not in ("", ".")]
        parts = src_parts + leaf_parts
        if not leaf_parts or any(p in ("..", "/") for p in parts):
            raise PathContainmentError(f"unsafe source config path: {rel_path!r}")
        # The runtime root itself may be a symlink in the operator's setup (as in runtime_fs._walk_parent).
        fds = [os.open(str(self._paths.runtime_root), os.O_RDONLY | os.O_DIRECTORY)]
        try:
            for comp in parts[:-1]:
                try:
                    fds.append(os.open(comp, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                       dir_fd=fds[-1]))
                except OSError as exc:
                    raise PathContainmentError(
                        f"source config path component {comp!r} is a symlink or not a "
                        f"directory: {exc}") from exc
            yield fds[-1], parts[-1]
        finally:
            for fd in reversed(fds):
                try:
                    os.close(fd)
                except OSError:
                    pass

    def _read_source_base(self, c, rel_path: str) -> str:
        """Read a managed-source base file with O_NOFOLLOW at the leaf, anchored to its
        parent directory fd — no check-then-open."""
        with self._open_source_parent(c, rel_path) as (parent_fd, leaf):
            fd = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent_fd)
            with os.fdopen(fd, "rb") as fh:
                return fh.read().decode("utf-8")

    def _write_source_config(self, c, rel_path: str, text: str) -> None:
        """Write a generated config into the managed source tree through `runtime_fs.atomic_write`, whose no-follow walk
        from the runtime root refuses a symlink at any component, a linked external source included."""
        from . import runtime_fs
        leaf_parts = [p for p in Path(rel_path).parts if p not in ("", ".")]
        if not leaf_parts or any(p in ("..", "/") for p in leaf_parts):
            raise PathContainmentError(f"unsafe source config path: {rel_path!r}")
        target = self._paths.resolve_source(c.source.path)
        for p in leaf_parts:
            target = target / p
        runtime_fs.atomic_write(self._paths, target, text, 0o644)
