"""The MeshCore repeater settings LHPC shares with openHop (`ROWS`), kept in openHop's own configuration file
(`file_path`; docs/openhop-on-lhpc.md).

LHPC reads and renders the file through the host's helper (`python -m meshcore_host.openhop_file` in the stack venv)
and does not write it while the repeater runs or its stop is unverified (`blocked`). A Settings save commits the rows
as one target of its own config transaction (`rows_target`). Before a repeater-mode start `ensure` fills the rows the
file lacks, from LHPC's own stores or minted.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import subprocess
import time
from pathlib import Path

from . import commands
from . import config as cfgmod
from . import meshcore_identity as _mci
from .meshcore_mode import NODE_ID, STACK_ID

# param name -> (openHop key, scale): the LHPC Settings row and where it lives in the file.
# `airtime` is a percentage in LHPC and milliseconds per minute in openHop's duty_cycle section.
ROWS = {
    "repeater_name": ("repeater.node_name", None),
    "repeater_mode": ("repeater.mode", None),
    "airtime": ("duty_cycle.max_airtime_per_minute", 600),
    "dashboard_password": ("repeater.security.admin_password", None),
    "repeater_key": ("repeater.identity_key", None),
}
_SECRET_ROWS = {"dashboard_password": _mci.REPEATER_ADMIN_FILENAME,
                "repeater_key": _mci.REPEATER_IDENTITY_FILENAME}
RUNNING = "the repeater is running: change it in openHop"
# The host's text for the same refusal at start (meshcore_host/repeater.py CHAT_NAME_TAKEN).
CHAT_NAME_TAKEN = ("An openHop companion already uses this name with a different identity key; "
                   "remove the old entry in openHop or choose another name.")
UNVERIFIED = ("The repeater stop is not verified; try again after the stop is verified. "
              "(lhpc status meshcore)")
TIMEOUT_S = 20
LOGIN_TICKET_S = 30


class OneStoreError(ValueError):
    """openHop's file could not be read, written or prepared for a start."""


def file_path(paths, inst) -> Path:
    """openHop's file of `inst` (the template's when None): state/openhop/config.yaml, a listed instance's under state/<rid>/."""
    from .commands import TEMPLATE
    return Path(paths.runtime_root) / (inst or TEMPLATE).subst("state/{instance_dir}openhop") / "config.yaml"


def _inst(svc, inst):
    """The MeshCore instance a caller means: its own, else the one instances.store_inst gives."""
    from . import instances
    return instances.store_inst(svc, STACK_ID, "", inst)


def _python(svc) -> Path:
    st = svc.stack(STACK_ID)
    comp = st.component(NODE_ID) if st is not None else None
    root = svc._lifecycle().source_dir(comp) if comp is not None else None
    py = Path(root) / ".venv" / "bin" / "python" if root else None
    if py is None or not py.exists():
        raise OneStoreError("the MeshCore stack is not built (its venv carries openHop's file helper)")
    return py


def _helper(svc, *args: str, stdin: str = "") -> str:
    proc = subprocess.run([str(_python(svc)), "-m", "meshcore_host.openhop_file", *args],
                          input=stdin, capture_output=True, text=True, timeout=TIMEOUT_S,
                          check=False)
    if proc.returncode != 0:
        raise OneStoreError(proc.stderr.strip() or f"openhop_file {args[0]} failed")
    return proc.stdout


def read(svc, keys, inst) -> dict:
    if not file_path(svc._paths, _inst(svc, inst)).exists():
        return dict.fromkeys(keys)
    return json.loads(_helper(svc, "get", str(file_path(svc._paths, _inst(svc, inst))), *keys))


def to_row(name: str, value):
    """openHop's value as the LHPC row shows it ('' when the file has none)."""
    if value is None:
        return ""
    scale = ROWS[name][1]
    if not scale or isinstance(value, bool):
        return str(value)
    try:
        return str(round(value / scale))
    except (TypeError, ValueError, OverflowError):    # NaN, +inf, text: shown as the file holds it
        return str(value)


def to_file(name: str, text: str):
    scale = ROWS[name][1]
    return round(float(text) * scale) if scale else text


def _own_node_runs(svc, inst) -> bool:
    """Whether the node of `inst` runs."""
    from . import instances
    return instances.instance_runs(svc, svc.stack(STACK_ID).component(NODE_ID), inst,
                                   instances.resolve(svc, f"{STACK_ID}@{inst.rid}")[2])


def blocked(svc, inst) -> str:
    """'' when LHPC may write the file (no node process, no unverified stop), else the reason. With a radio id the
    instance's own process and records count, and a running node no instance claims; without one, the stack's."""
    svc.build_snapshot(fresh=True)
    inst = _inst(svc, inst)                              # the instance whose file it is
    rid = inst.rid if inst is not None and inst.rid else None
    if rid is None and svc.stack_running(STACK_ID):
        return RUNNING
    if rid is not None:
        from . import instances
        if _own_node_runs(svc, inst) or (svc.stack_running(STACK_ID) and instances.unclaimed(
                svc, svc.stack(STACK_ID).component(NODE_ID))):                      # fail-safe: maybe this one
            return RUNNING
    # A record stamped with another boot is a reboot's leftover, not an unverified stop. An unstamped or same-boot
    # record counts, and each record when this boot's id cannot be read.
    from .lifecycle import current_boot_id
    boot = current_boot_id()
    if any(not (boot and rec.get("boot_id") and rec["boot_id"] != boot)
           for rec in svc._lifecycle().owned_records(NODE_ID, rid=rid)):
        return UNVERIFIED
    return ""


def _set(svc, values: dict, inst) -> None:
    _helper(svc, "set", str(file_path(svc._paths, _inst(svc, inst))), stdin=json.dumps(values))


_ROWS_SEEN: dict = {}          # file path -> ((inode, mtime_ns, size), every row key's value)


def _rows(svc, inst) -> dict:
    """Every row key's value in one helper call (a subprocess), reused while the file's inode, mtime and size stay
    the same."""
    p = file_path(svc._paths, _inst(svc, inst))
    st = p.stat()
    stamp = (st.st_ino, st.st_mtime_ns, st.st_size)
    seen = _ROWS_SEEN.get(str(p))
    if seen is None or seen[0] != stamp:
        seen = _ROWS_SEEN[str(p)] = (stamp, read(svc, [k for k, _s in ROWS.values()], inst))
    return seen[1]


def row_value(svc, name: str, legacy: str, inst) -> str:
    """The row's value: openHop's file if it can be read and holds the key, else `legacy` (the caller's own value)."""
    try:
        value = _rows(svc, inst).get(ROWS[name][0])
    except (OSError, OneStoreError):
        value = None
    return to_row(name, value) if value is not None else legacy


def chat_name_taken(svc, name: str, inst) -> bool:
    """A companion in openHop's file other than LHPC's chat node (told apart by the chat node's identity key) already
    carries `name`. False without a file or a name."""
    if not name or not file_path(svc._paths, _inst(svc, inst)).exists():
        return False
    companions = read(svc, ["identities.companions"], inst).get("identities.companions") or []
    mine = _mci.read_secret(svc._paths, _mci.IDENTITY_FILENAME, inst.rid if inst and inst.rid else "")
    return any(isinstance(c, dict) and c.get("name") == name
               and str(c.get("identity_key") or "").strip().lower() != mine
               for c in companions)


def rows_target(svc, values: dict, inst) -> tuple:
    """The config-transaction target that writes the named rows into openHop's file; its render refuses while the
    repeater runs or its stop is unverified."""
    keys = {ROWS[n][0]: to_file(n, v) for n, v in values.items()}

    def render(_paths):
        why = blocked(svc, inst)
        if why:
            raise cfgmod.ConfigError(why)
        try:
            return _helper(svc, "render", str(file_path(svc._paths, _inst(svc, inst))), stdin=json.dumps(keys))
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise cfgmod.ConfigError(f"openHop's config file: {exc}") from exc
    return ("openhop", file_path(svc._paths, _inst(svc, inst)), render, 0o600)


def save_rows(svc, values: dict, inst) -> str:
    """The rows alone, as their own transaction. '' on success, else the refusal."""
    try:
        cfgmod.apply_config_transaction(svc._paths, [rows_target(svc, values, inst)])
    except cfgmod.ConfigError as exc:
        return str(exc)
    return ""


def ensure(svc, legacy, airtime_default: str, inst) -> None:
    """Before a repeater-mode start: fill the rows the instance's openHop file lacks, then run the host's `sync` and
    `check` on it. `legacy` maps a row name to the value in LHPC's stack config (None: read here, inside the config
    lock, so a save committed before it counts); a secret row comes from the instance's own config/secrets/<rid>/
    file. A row without a value is minted (`_mint`); without a repeater name the start is refused. The stack-config
    copies are removed after the check; the secret files stay."""
    inst = _inst(svc, inst)
    with cfgmod.config_lock(svc._paths):
        why = blocked(svc, inst)
        if why:
            raise OneStoreError(why)
        if legacy is None:
            svc._invalidate_config()                     # the committed store, read under the lock
            legacy = {n: svc._stored_param_value(STACK_ID, "file", NODE_ID, n, inst=inst)     # the instance's own
                      for n in ("repeater_name", "repeater_mode", "airtime")}
        have = read(svc, [k for k, _s in ROWS.values()], inst)
        missing = {}
        for name, (key, _scale) in ROWS.items():
            if have.get(key) is not None:
                continue
            rid = commands.own_rid(inst)
            # a secret row: the instance's own file (config/secrets/<rid>/), not a shared one
            value = ((_mci.read_secret(svc._paths, _SECRET_ROWS[name], rid) if rid else "") if name in _SECRET_ROWS
                     else legacy.get(name, ""))
            if not value:
                value = _mint(name, airtime_default)
            if value:
                missing[key] = to_file(name, value)
        if missing.get("duty_cycle.max_airtime_per_minute") == 0:
            # a stored 0 % is below the setting's minimum: refuse before the write and name LHPC's own setting
            raise OneStoreError("LHPC Settings › Duty-cycle limit is 0 %; set 1-100 %, then start again")
        if have.get("repeater.node_name") is None and "repeater.node_name" not in missing:
            raise OneStoreError("set the repeater name in LHPC Settings (Repeater) first")
        if missing:
            _set(svc, missing, inst)
        _helper(svc, "sync", str(file_path(svc._paths, _inst(svc, inst))))
        # the host's own check passes before the stack-config copies go
        _helper(svc, "check", str(file_path(svc._paths, _inst(svc, inst))))
        cfgmod.remove_stack_keys(svc._paths, STACK_ID, NODE_ID, [n for n in ROWS if n not in _SECRET_ROWS], inst=inst)


def _mint(name: str, airtime_default: str):
    if name == "repeater_key":
        return _mci.mint_identity()
    if name == "dashboard_password":
        return _mci.mint_password(_mci.REPEATER_ADMIN_FILENAME)
    if name == "airtime":
        return airtime_default
    if name == "repeater_mode":
        return "forward"
    return ""


def for_start(svc, target: str, inst) -> bool:
    """Does a start of `target` run the repeater (the one-store steps apply)?"""
    from .meshcore_mode import repeater_on
    return target in (STACK_ID, NODE_ID) and repeater_on(svc.meshcore_mode(inst))   # the instance's own mode


def start_ensure(svc, target: str, inst, nested: bool = False) -> None:
    """For a repeater start, run `ensure` under its exclusive config lock, not while the instance's node runs. Refuse a
    nested repeater start because a restart must run `restart_ensure` before its guard."""
    if not for_start(svc, target, inst):
        return
    if nested:
        raise OneStoreError("the openHop-file step must run before the config-stability guard: "
                            "a nested repeater start needs the restart's step first")
    if _own_node_runs(svc, _inst(svc, inst)):
        return                                       # the file is openHop's now, and this start launches no second node
    _c, p, _e = svc._param_ref(STACK_ID, "file", f"{NODE_ID}.airtime")
    try:
        ensure(svc, None, p.default if p is not None else "10", inst)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise OneStoreError(f"openHop's config file: {exc}") from exc


def restart_ensure(svc, target: str, inst) -> None:
    """A restart's step, before its shared config guard: the start nested under that guard cannot take the exclusive
    lock `ensure` needs. With every row in openHop's file only the host's `check` runs; otherwise `start_ensure`
    runs here, refused while the node runs or its stop is unverified. An unusable secret file of the mode (the chat
    node's key, the login-signing secret) is refused first: the start would fail on it after the stop."""
    from .meshcore_mode import chat_identity_required, repeater_on
    if target not in (STACK_ID, NODE_ID):
        return
    mode, rid = svc.meshcore_mode(inst), commands.own_rid(_inst(svc, inst))
    try:
        for name, used in ((_mci.IDENTITY_FILENAME, chat_identity_required(mode)),
                           (_mci.REPEATER_JWT_FILENAME, repeater_on(mode))):
            if used:
                _mci.read_secret(svc._paths, name, rid)
    except (OSError, ValueError) as exc:
        raise OneStoreError(str(exc)) from exc
    if not repeater_on(mode):
        return
    try:
        complete = file_path(svc._paths, _inst(svc, inst)).exists() and all(
            v is not None for v in read(svc, [k for k, _s in ROWS.values()], inst).values())
    except (OSError, ValueError, subprocess.SubprocessError):
        complete = False                             # unreadable: ensure reports it
    if complete:
        # the check a plain start runs; stack-config copies still there stay until `ensure` runs (the file wins)
        try:
            _helper(svc, "check", str(file_path(svc._paths, _inst(svc, inst))))
        except (OSError, subprocess.SubprocessError) as exc:
            raise OneStoreError(f"openHop's config file: {exc}") from exc
        return
    if blocked(svc, inst):
        raise OneStoreError("the first repeater-mode start moves the repeater settings into openHop's "
                            "file: stop the stack, then start it")
    start_ensure(svc, target, inst=inst)


def split_saves(svc, target: str, params: list, inst) -> tuple:
    """A settings save: with openHop's file there, the one-store rows go into it as one more target of the save's own
    transaction; an empty row is refused. Returns (refusal ActionResult or None, the params left for LHPC's own
    store, the targets to commit with them, a recheck for the save to run inside its lock: it refuses when the file
    was created or removed since this call)."""
    rows = [ch for ch in params if ch.kind == "f" and ch.comp.id == NODE_ID and ch.param.name in ROWS]
    had = bool(rows) and file_path(svc._paths, _inst(svc, inst)).exists()

    def recheck():
        if rows and file_path(svc._paths, _inst(svc, inst)).exists() != had:
            raise cfgmod.ConfigError("openHop's settings file was created or removed during this save "
                                     "(a repeater start or purge); nothing was saved, save again")
    if not rows or not had:
        return None, params, [], recheck
    if any(str(ch.value).strip() == "" for ch in rows):
        from .service_base import ActionResult
        return ActionResult(False, f"Config not saved for '{target}'.",
                            details=["a repeater setting kept in openHop's file cannot be cleared"]), [], [], recheck
    left = [ch for ch in params if ch not in rows]
    return None, left, [rows_target(svc, {ch.param.name: str(ch.value) for ch in rows}, inst)], recheck


def pending_rows(params: list) -> dict:
    """The one-store rows a settings save sets, by name."""
    return {ch.param.name: str(ch.value) for ch in params
            if ch.kind == "f" and ch.comp.id == NODE_ID and ch.param.name in ROWS}


def rendered(svc, name: str, target: str, inst):
    """The host-config value generation renders for a meshcore-node param of this feature, or
    None for any other param: '' for a one-store row (the host reads openHop's file);
    `openhop_use_gps` is derived from the stack's `use_gps` switch."""
    if name in ROWS:
        return ""
    if name == "openhop_use_gps":
        return "on" if svc.gps_enabled_for(target, inst) else "off"     # the instance's own switch
    if name == "chat_node_id":                          # the pure repeater's handle, never secret
        try:
            return key_id(_mci.read_secret(svc._paths, _mci.IDENTITY_FILENAME, inst.rid if inst and inst.rid else ""))
        except (OSError, ValueError):
            return ""                                    # no usable chat key: nothing is "mine"
    return None


def key_id(key_hex: str) -> str:
    """The chat key's non-secret handle; the host's openhop_file.key_id is the same rule."""
    import hashlib
    return hashlib.sha256(key_hex.strip().lower().encode()).hexdigest()[:16] if key_hex else ""


def chat_name_refusal(svc, current: dict, merged: dict, inst) -> str:
    """In chat+repeater the chat node is an entry of openHop's companion list, so a save that changes its name or
    turns that mode on is refused when another companion there carries the name (the host refuses the same at
    start). "" = fine; an unreadable file refuses."""
    from .meshcore_mode import normalize
    new, old = ({n: svc._resolve_stored(d, "f", NODE_ID, n, 1)[0] for n in ("mode", "node_name")}
                for d in (merged, current))
    if new == old or normalize(new["mode"]) != "chat+repeater":
        return ""
    try:
        return CHAT_NAME_TAKEN if chat_name_taken(svc, str(new["node_name"] or ""), inst) else ""
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return f"openHop's config file could not be read, so the chat node's name cannot be checked ({exc})"


def password_view(svc, comp, inst) -> dict | None:
    """The Password section once the instance's openHop file exists (it holds the dashboard password), else
    None (before its first repeater-mode start, and for any other component's password)."""
    if not comp.ui_password_file.endswith(_mci.REPEATER_ADMIN_FILENAME) or not file_path(svc._paths, _inst(svc, inst)).exists():
        return None
    try:
        value = read(svc, ["repeater.security.admin_password"], inst).get(
            "repeater.security.admin_password") or None
        exists, reason = value is not None, "" if value else "not set in openHop's config file"
        if isinstance(value, dict):
            value, reason = None, ("kept in openHop's credentials file; set a new one in its dashboard"
                                   if "credentials_file" in value else
                                   "stored hashed by openHop; set a new one in its dashboard")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        exists, value, reason = False, None, f"openHop's config file is unreadable ({exc})"
    return {"user": comp.ui_user or "admin", "path": str(file_path(svc._paths, _inst(svc, inst))),
            "exists": exists, "value": value, "reason": reason, "edit_command": "",
            "note": comp.ui_password_note}


def login_ticket(paths, rid: str) -> str:
    """A ticket that logs a browser in to the openHop dashboard of instance `rid`, once and within LOGIN_TICKET_S, or ""
    without a usable signing secret. Its other end is meshcore_host/login.py `Tickets`."""
    try:
        secret = _mci.read_secret(paths, _mci.REPEATER_JWT_FILENAME, rid)
    except (OSError, ValueError):
        return ""
    if not secret:
        return ""
    signed = f"{int(time.time()) + LOGIN_TICKET_S}.{secrets.token_hex(16)}"
    mac = hmac.new(secret.encode(), b"lhpc-login\0" + signed.encode(), hashlib.sha256).hexdigest()
    return f"{signed}.{mac}"


def login_address(svc, page_id: str, host: str) -> tuple[str, str]:
    """(the address at `host` that opens an openHop dashboard logged in, its `login_ticket`), the address "" when the page
    is no openHop dashboard or is not proxied now (the link: _stackweb.html). The ticket goes behind the `#`: no server
    gets that part."""
    view = svc.stack_web_view(page_id)
    if not view or view["component_id"] != NODE_ID or view["posture"]["run"] != "proxied":
        return "", ""
    return f"{view['posture']['scheme']}://{host}:{view['live_port']}/lhpc/login", login_ticket(svc._paths, view["rid"])


def login_secret_path(svc, page_id: str) -> Path:
    """The file with the login-signing secret of the openHop dashboard `page_id`."""
    return _mci.secret_path(svc._paths, _mci.REPEATER_JWT_FILENAME, svc.stack_web_view(page_id)["rid"])


def start_warnings(svc, target: str, inst) -> list:
    """The `[warning]` lines of a repeater-mode start for two values in openHop's file: a repeater name equal to the
    operator callsign, a plain-text dashboard password outside LHPC's rule. [] when the file is missing or cannot be
    read."""
    if not for_start(svc, target, inst) or not file_path(svc._paths, _inst(svc, inst)).exists():
        return []
    try:
        got = read(svc, ["repeater.node_name", "repeater.security.admin_password"], inst)
    except (OSError, ValueError, subprocess.SubprocessError):
        return []
    out = []
    name = str(got.get("repeater.node_name") or "").strip()
    call = str(svc.config().operator.callsign or "").strip()
    if name and call and name.casefold() == call.casefold():
        out.append("Repeater name equals the operator callsign (set in openHop): give the repeater "
                   "its own name")
    password = got.get("repeater.security.admin_password")
    if password and not isinstance(password, dict) and not _mci._normalize_password(password):   # a dict: its hash
        out.append("Dashboard password (set in openHop) is outside LHPC's rule: 15-128 printable "
                   "ASCII characters, no spaces; 15 characters also fit openHop's own rule")
    return out
