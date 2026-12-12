"""Mixin of ControllerService: the generation of each component's own config file.

Adapters import lhpc.core.services only. Split from service_params.py unchanged."""
from __future__ import annotations

import os
import re
import sys
from contextlib import contextmanager
from pathlib import Path

from . import instances as _instances
from . import meshcore_mode as _meshcore_mode
from . import openhop_store as _openhop_store
from . import radio_start as _radio_start
from . import reticulum_interfaces as _reticulum_interfaces
from . import reticulum_node as _reticulum_node
from . import rflog as _rflog
from . import (
    runtime_fs,
    spi_mode,
    validators,
)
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
        """(Re)generate every file-config component's config file from the stored
        (per-band) values. Returns a STRUCTURED result per component (written /
        no-base / failed) so an auto-start can block on a generation
        failure rather than silently launching with stale or absent configuration.

        `overrides` ({param_name: value}, this launch only, never persisted) is the inherited
        identity overlay from `_materialize_inherited_identity` — the only launch-time value
        that is not saved configuration.

        `position` is MeshCore's STATIC position ({"lat": …, "lon": …}) from
        `meshcore_position`, set only for a `fixed` source. Absent or empty means "no static
        position" — a live source is fed by the meshcore-gps bridge instead — and the
        coordinate keys are then omitted, which also strips a stale pair from an earlier start. Without an instance (a
        band caller until K6) the files are its band's instance's (K4b: written where that instance reads them)."""
        inst = inst if getattr(inst, "rid", "") else _instances.copy_of(self, self.stack_of(target) or target, band=band)[0] or inst
        cfg = self.config()
        op = cfg.operator
        runtime = str(self._paths.runtime_root)
        # Secrets are a SEPARATE trust layer from local.toml — read only here, and
        # only if a parameter actually declares one: an unsafe or unreadable
        # secrets.toml must not break generation for a stack that has no secrets.
        _secrets_box = {}

        def secrets():
            if "v" not in _secrets_box:
                _secrets_box["v"] = load_secrets(self._paths)
            return _secrets_box["v"]
        cfg_band = self._config_band(target, band)
        # INJECTION guard only (not identity policy — enforcement already refused a start
        # that needs a callsign this box does not have): a corrupted local.toml value that no
        # callsign shape accepts must never reach a generated config file. Empty stays empty —
        # a licensed identity param then renders its own explicit local value or nothing,
        # never a hidden placeholder.
        call = str(op.callsign or "").strip()
        if call and not re.fullmatch(r"[A-Za-z0-9/-]{1,11}", call):
            call = ""

        # The radio hardware setup is a GLOBAL controller setting, not a per-stack
        # parameter: an operator picks the board with `lhpc hardware`, and the stack's
        # pins/chip follow from it. Injecting it here keeps it out of reach of saved or
        # ephemeral user values.
        hardware = str(getattr(getattr(cfg, "radio", None), "hardware", "") or "")

        # The GPS device a consumer should read, derived from the ONE resolved plan — the same
        # object lifecycle planning and the resource claims use, so a rendered config can never
        # describe a source the lifecycle did not plan for. Empty when GPS is off or when the
        # consumer needs no device (`fixed` uses the app's own fixed-position support), and the
        # param is `omit_if_empty`, so the key then vanishes rather than being written blank.
        tokens = {**self._gps_config_values(target, inst),            # K7: its instance's feed; M2d: rN's own MAC
                  "{instance_mac}": _instances.instance_mac(self, getattr(inst, "rid", "") or "")}

        # W3-13, K8d: a client's socket keys name its instance's radio; without one the token stays and the launch refuses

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
                        # A refused secrets file is a config-generation FAILURE, not an
                        # exception escaping to the caller: the start boundary catches
                        # OSError/PathContainmentError only, so it is caught HERE as a blocked,
                        # typed result (never a traceback / web 500).
                        secret_error = str(exc)
                        break
                    val = (loaded.get(table) or {}).get(key)
                    if not isinstance(val, str) or not val.strip():
                        # NEVER fall back to an empty value — that would silently ship an
                        # unauthenticated interface that looks configured. Either omit the
                        # key entirely (opt-in feature left off) or block the write.
                        if getattr(p, "omit_if_empty", False):
                            values[p.name] = ""
                            continue
                        secret_error = (f"required secret [{table}] {key} is missing or empty in "
                                        f"config/secrets.toml")
                        break
                    values[p.name] = val
                    continue
                if p.hidden and p.name in _POSITION_PARAMS and c.id == MESHCORE_COMPONENT:
                    # CONTROLLER-OWNED: only the start's snapshot may set these. Reading
                    # `over`/`stored` here would let a per-start override or a hand-edited
                    # stack config put a position on the air that the global plan never
                    # authorised. Empty -> `omit_if_empty` drops the key (and any stale one).
                    values[p.name] = str((position or {}).get(p.name, "") or "")
                    continue
                if c.id == MESHCORE_COMPONENT and (_oh := _openhop_store.rendered(self, p.name, target, inst)) is not None:
                    values[p.name] = _oh                # issue #5: one-store rows, derived use_gps
                    continue
                if getattr(p, "secret_file", ""):
                    # CONTROLLER-managed secret (vs secret_ref's operator-authored
                    # secrets.toml). Same trust rule: never `over`, never `stored`, never a
                    # default. The MeshCore node identity must EXIST by generation time — this
                    # is the one call site allowed to mint it. Each secret is resolved only when
                    # the rendered mode runs the node that owns it: the REPEATER's key and
                    # password only in the repeater modes, the CHAT identity only when the
                    # Companion runs. A mode with no use for a secret neither mints it nor can be
                    # blocked by a fault in its file — the same rule as the chat name, GPS and
                    # the clients: what does not run does not gate the start.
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
                    # reti B2: a daemon radio's value is its panel's (one source, plan §1b R7); on spi the ordinary
                    # value (a hidden one's is blank: left out)
                    if panel is None and (getattr(inst, "rid", "") or "") in (_panel or {}):
                        panel = _panel[inst.rid]        # B2b: a panel Save's would-be section (render only, its check)
                    if panel is None:
                        panel, secret_error = _radio_start.panel_section(self, self._owner_stack_id(target),
                                                                         getattr(inst, "rid", "") or "")
                        if secret_error:
                            break
                    values[p.name] = panel.get(p.key, "")
                    continue
                if (bv := _instances.backend_value(self, self._owner_stack_id(target), c, p, inst)) is not None:
                    values[p.name] = bv                 # B1 from_backend / only_backend: the instance's backend decides
                    continue
                if getattr(p, "panel_power", False):    # RADIO-POWER 3c: the panel's POWER; none refuses (never `power=`)
                    values[p.name], secret_error = _radio_start.panel_power(self, self._owner_stack_id(target), getattr(inst, "rid", ""))
                    if secret_error:
                        break
                    continue
                if p.name == _rflog.MESHTASTIC_TRACE_PARAM and c.id == _rflog.entry("meshtastic").writer:
                    # DERIVED, controller-owned: the public band-less `rf_log` switch decides
                    # whether meshtasticd gets a `Logging.TraceFile` path (off -> the key is
                    # omitted). Never `over`, never `stored`: the switch is the only input.
                    values[p.name], secret_error = _radio_start.meshtastic_trace(   # K7: own switch, file and dir
                        self, runtime, _rflog.is_on(self._resolved_param_value(
                            target, "run", c.id, _rflog.RF_LOG_PARAM, band, inst=inst)), getattr(inst, "rid", ""))
                    continue
                default = inst.subst(p.default_template) if inst is not None and inst.rid and p.default_template else p.default
                raw = over.get(p.name, stored.get(p.name, p.default))
                raw = default if raw == p.default else raw        # 7d: a listed instance's own controller paths
                raw, default = (v.replace("{rid}", getattr(inst, "rid", "") or "{rid}") if isinstance(v, str) else v for v in (raw, default))   # the default too: the fallback below
                if c.id == _web_client.DAEMON and p.key == "RootPath":     # Track F C3
                    raw = _web_client.current_root(raw, runtime, p.default)
                try:
                    values[p.name] = validators.validate_param(p, raw)
                except validators.ValidationError:
                    values[p.name] = default
            if not secret_error and c.id == _reticulum_interfaces.NODE_ID and owner:
                # CROSS-FIELD rules, checked where the passphrase is resolved and BEFORE the
                # file is written: an enabled Internet interface whose endpoint or IFAC is half
                # configured must block the start with a typed message, not hand RNS a config
                # it fails to construct (or, worse, an IFAC built from one half that silently
                # passes nothing). `lhpc config` refuses the endpoint half at save time too;
                # this is the authoritative check, and the only one that can see the secret.
                secret_error = _reticulum_interfaces.problem(values)
            return values, secret_error

        for c in self._file_config_components(target):
            fc = c.config_file
            # Every stored value is validated against its FileParam; an invalid one reverts to the (instance's) default, never
            # written raw. The inherited-identity overlay (`overrides`) takes precedence for THIS launch only.
            # The MeshCore mode this render describes — the SAVED mode (there is no per-launch
            # value of it), decided ONCE before the rows because
            # the identity row precedes the mode row in manifest order.
            rendered_mode = ""
            if c.id == MESHCORE_COMPONENT:
                rendered_mode = _meshcore_mode.normalize(
                    stored.get("mode", _meshcore_mode.DEFAULT_MODE))
            values, secret_error = _values(c, fc, inst, stored, rendered_mode)
            members = []                    # B3: the node's other interfaces, each from its own store and band
            if not secret_error and c.id == _reticulum_interfaces.NODE_ID and inst is not None and inst.rid:
                secret_error = _radio_start.ensure_rf_dir(self, inst.rid)   # each interface writes logs/<rid>/ (B3b)
                for m in _instances.node_members(self, self._owner_stack_id(target), inst.rid):
                    if m_why := _radio_start.ensure_rf_dir(self, m.rid):
                        written.append(ConfigWrite(c.id, m.rid, "member-skipped", m_why))
                        continue
                    m_values, m_why = _values(c, fc, m, self.file_config_values(target, m.band, m), rendered_mode,
                                              owner=False)
                    if m_why:                       # B5 (a25 B3 N1): that member is left out, never the owner's failure
                        written.append(ConfigWrite(c.id, m.rid, "member-skipped", m_why))
                        continue
                    # `{band}` is the one token the renderer's `subst` fills from the OWNER's band: a member's own here
                    members.append((m.rid, {k: v.replace("{band}", m.band) if isinstance(v, str) else v
                                            for k, v in m_values.items()}))
            if secret_error:
                # The message names the LOCATION of the secret, never its value.
                written.append(ConfigWrite(c.id, str(fc.path), "failed", secret_error))
                continue
            # THREE explicit destination policies (P1 generated-config containment):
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
            if _render_only:                                # B5: the text as it would be written (one member's block)
                written.append(ConfigWrite(c.id, str(out_path), "rendered", text))
                continue
            try:
                if dest.policy == "runtime":
                    runtime_fs.atomic_write(self._paths, out_path, text, fc.mode)
                else:
                    # Pass the RELATIVE path so containment is proven component-by-
                    # component before any directory is created (P1.1).
                    self._write_source_config(c, dest.detail_path, text)
                written.append(ConfigWrite(c.id, str(out_path), "written"))
            except (OSError, PathContainmentError) as exc:
                # NEVER silently continue — a config we could not write must be visible
                # so an auto-start can block rather than launch with stale/absent config.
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
            # A packaged base needs no clone and no seeding: it is read from lhpc's own data
            # at GENERATION time, so it can never go stale against the installed version (a
            # bootstrap-seeded copy would, since seeding preserves an existing file). Only a
            # BASE may be an asset — package data is read-only, never a generated destination.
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
        """Read a config base safely: a packaged base via importlib.resources (zip-safe, and
        outside the runtime root by construction — no traversal to guard); a runtime base via
        runtime_fs (no-follow); a managed source base via the SAME descriptor-anchored,
        O_NOFOLLOW traversal as the writer (no check-then-open — a base file or parent
        swapped to a symlink after a check cannot be followed)."""
        if dest.policy == "asset":
            from .assets import asset_text
            return asset_text(str(dest.path))
        if dest.policy == "runtime":
            from . import runtime_fs
            return runtime_fs.read_text(self._paths, dest.path)
        return self._read_source_base(c, dest.detail_path)

    @contextmanager
    def _open_source_parent(self, c, rel_path: str, *, create: bool):
        """Descriptor-anchored descent under the managed source root, immune to a symlink-
        swap race: each path component is opened RELATIVE TO ITS PARENT fd with
        `O_DIRECTORY|O_NOFOLLOW` (a component that is — or was just swapped to — a symlink
        or non-directory is refused at the syscall). With `create=True` intermediate dirs
        are created one component at a time. Yields (parent_fd, leaf_name)."""
        # Walk EVERY component from the runtime root — including the source path's own
        # parts (`src`, `<comp>`) — each opened O_NOFOLLOW relative to its parent fd, so a
        # symlink swapped in at an INTERMEDIATE dir (e.g. `src` -> /elsewhere) is refused
        # at the syscall. Opening the pre-resolved source root in one os.open would guard
        # only its final component and follow such an intermediate symlink (P1 escape).
        src_parts = [p for p in Path(c.source.path).parts if p not in ("", ".")]
        leaf_parts = [p for p in Path(rel_path).parts if p not in ("", ".")]
        parts = src_parts + leaf_parts
        if not leaf_parts or any(p in ("..", "/") for p in parts):
            raise PathContainmentError(f"unsafe source config path: {rel_path!r}")
        # The runtime ROOT is the trusted anchor — it may itself legitimately be a symlink
        # in the operator's setup (mirror runtime_fs._walk_parent), so it is NOT opened
        # O_NOFOLLOW; every component UNDER it (incl. `src`) is.
        fds = [os.open(str(self._paths.runtime_root), os.O_RDONLY | os.O_DIRECTORY)]
        try:
            for comp in parts[:-1]:
                if create:
                    try:
                        os.mkdir(comp, 0o755, dir_fd=fds[-1])
                    except FileExistsError:
                        pass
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
        with self._open_source_parent(c, rel_path, create=False) as (parent_fd, leaf):
            fd = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent_fd)
            with os.fdopen(fd, "rb") as fh:
                return fh.read().decode("utf-8")

    def _write_source_config(self, c, rel_path: str, text: str) -> None:
        """Atomically write a generated config into the managed SOURCE tree via the shared
        `runtime_fs.atomic_write`: a full parent NO-FOLLOW walk from the runtime root (a
        symlink swapped in at ANY component, incl. `src`, is refused at the syscall), a
        UNIQUE `O_EXCL`+random-nonce temp, mode-set, atomic rename, and a parent fsync for
        durability . Linked external sources fail the no-follow walk and are refused."""
        from . import runtime_fs
        leaf_parts = [p for p in Path(rel_path).parts if p not in ("", ".")]
        if not leaf_parts or any(p in ("..", "/") for p in leaf_parts):
            raise PathContainmentError(f"unsafe source config path: {rel_path!r}")
        target = self._paths.resolve_source(c.source.path)
        for p in leaf_parts:
            target = target / p
        runtime_fs.atomic_write(self._paths, target, text, 0o644)
