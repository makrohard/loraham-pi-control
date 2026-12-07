"""Structured command model — turns a component's typed launch spec into a real
argv list, environment, and controller-owned pre/post steps, with NO shell.

A run/build/test command is an argv TOKEN TEMPLATE: an ordered list where each
entry is either a literal token or a single whole placeholder. Placeholders:

    {param:NAME}      a run-param -> 0+ validated argv tokens (emit_param)
    {operator:callsign}   -> one validated token — the GLOBAL operator identity only
                             (standalone semantics; it never resolves a per-stack override,
                             and it FAILS the launch when the global is unset — stack
                             identities belong in an identity param, not this token)
    {band}            -> one token (the selected band)
    {port:BASE}       -> BASE + 133 x (n - 1) on rN (DEC-W348; r1: BASE), anywhere in a token
    {port_of:STACK:BASE} -> the port of STACK's instance on the same radio
    {daemon:power}    -> one token: the POWER the instance applies to its radio's daemon (the MeshCom bridge's
                         --max-power ceiling); a launch without that value is refused (`daemon=` of expand_argv)
    {instance_dir}    -> "<rid>/": a per-radio path level ("" for the manifest's TEMPLATE values only)
    {instance_suffix} -> "-<rid>": a per-radio file name in a shared directory
    {instance_index}  -> N - 1 on rN ("0" for r1 and the TEMPLATE): a helper's own instance number (meshcom's run.sh
                         --instance, K7); {instance_index_dir} -> "<N - 1>/" ("" for 0): that helper's run directory
                          (/dev/shm, where a per-radio directory could be pre-created by another user)
    {instance_mac}    -> the radio's own node MAC in a generated config file: rN (n >= 2) always, r1 only on a host
                         without Bluetooth; "" on r1 with Bluetooth and the TEMPLATE (the base's line is then kept)
    {runtime}/{source}  -> may appear INSIDE a literal token to build a path
                          (controller-derived, never user input)

A user value is always its own validated token and can never merge with an option,
change the executable/cwd/env, or become shell syntax. Tokens are executed with
`subprocess.Popen(argv, shell=False, cwd=..., env=...)`.
"""

from __future__ import annotations

import hashlib
import ipaddress
import math
import os
import re
import shlex
import shutil
from pathlib import Path

from . import runtime_fs, validators
from .model import emit_param

_PKG_RE = re.compile(r"[A-Za-z0-9._+-]+")
_ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class CommandError(Exception):
    """A command template / step could not be built safely."""


PORT_STEP, PORT_RADIOS = 133, 64     # DEC-W348: rN's port is base + 133 x (n - 1), for r1..r64
_RID_RE = re.compile(r"r[1-9][0-9]?")


def is_rid(value) -> bool:
    """`value` is an instance's radio id (r1..r99), the one rule an Instance is built under. A launch record's rid is
    read through it: a record with another rid is no instance's (STATUS-DEAD-SOCKET: a malformed one crashed status)."""
    return isinstance(value, str) and bool(_RID_RE.fullmatch(value))
_PORT_RE = re.compile(r"\{port:(\d{1,5})\}")
_PORT_OF_RE = re.compile(r"\{port_of:([a-z][a-z0-9_-]*):(\d{1,5})\}")


class Instance:
    """One stack instance, `<stack>@<rid>` (CLEANUP-DESIGN-v13, DEC-W327: no slots): its radio id and its radio's
    band. Its ports are its radio's (DEC-W348: base + 133 x (n - 1) for rN, r1 the base) and its paths sit under
    `<rid>/`; `{port_of:STACK:BASE}` follows the same rule. `Instance()` without a radio is only the manifest's
    template values (TEMPLATE: the bases, no `<rid>/`), never a running instance. Its key is
    `instances.key(<stack>, inst)`. `bases` ({manifest base: saved base}, DEC-W384ac): the stack's saved ports, so
    every use of a base (its endpoint, claim, a sibling's target) follows the saved value (instances.with_bases)."""

    __slots__ = ("band", "bases", "rid")

    def __init__(self, rid: str = "", *, band: str = "", bases=None):
        if rid and not _RID_RE.fullmatch(rid):
            raise CommandError(f"instance radio id must match r1..r99, got {rid!r}")
        self.rid, self.band, self.bases = rid, band, dict(bases or {})

    def port(self, base: int) -> int:
        if not 1024 <= base <= 65535:
            raise CommandError(f"port base {base} is outside 1024..65535")
        return rid_port(self.bases.get(base, base), self.rid)

    def subst(self, text: str) -> str:
        text = _PORT_OF_RE.sub(lambda m: str(self.port(int(m.group(2)))), text)
        text = _PORT_RE.sub(lambda m: str(self.port(int(m.group(1)))), text)
        text = text.replace("{instance_suffix}", f"-{self.rid}" if self.rid else "")
        n = instance_index(self.rid)
        text = text.replace("{instance_index_dir}", f"{n}/" if n else "").replace("{instance_index}", str(n))
        if self.rid:                                     # stage L5: a daemon client's sockets are its radio's (W3)
            text = text.replace("{rid}", self.rid)
        return text.replace("{instance_dir}", f"{self.rid}/" if self.rid else "")


def instance_index(rid: str) -> int:
    """rN's helper instance number, N - 1 (r1 and no radio: 0, a helper's single-instance layout; K7)."""
    return int(rid[1:]) - 1 if rid else 0


def instance_mac(machine_id: str, rid: str) -> str:
    """Radio `rid`'s own MAC for `{instance_mac}`: locally administered unicast, `02:` + the first five bytes of
    sha256(machine-id + rid), stable per box and radio. "" for the TEMPLATE and without a machine-id: the base's line is
    kept as it is. Which radios get one is instances.instance_mac's rule (the node number follows the node's key:
    meshtasticd v2.8.3, NodeDB.cpp:674-678)."""
    if not rid or not machine_id:
        return ""
    return "02:" + ":".join(f"{b:02X}" for b in hashlib.sha256((machine_id + rid).encode()).digest()[:5])


TEMPLATE = Instance()             # the manifest's template values (the bases, no `<rid>/`): never a running instance


def stack_instances(stack, paths=None) -> tuple:
    """The stack's instances (its firewall rows, its web pages): one on each radio the hardware list gives it
    (instances.radios_of). Without `paths` (a manifest-level caller), the template values only."""
    if paths is None:
        return (TEMPLATE,)
    from . import instances
    rids = instances.radios_of(stack, paths)
    if rids and instances.fixed_ports_only(stack):       # transitional: per-radio Reticulum (next week), DEC-W384h
        rids = (instances.recorded_radio(paths, stack.id, rids) or rids[0],)
    return tuple(Instance(rid) for rid in rids)


def _controller_python() -> str:
    """Absolute path of the interpreter running THIS controller.

    Controller-derived, exactly like `{runtime}` and `{source}` — it is never influenced by
    a saved or ephemeral user value. Components that are lhpc's own internal services (the
    GPS bridge) run through it, so they cannot pick up whatever `python3`/`lhpc` happens to
    be on PATH — the same reasoning as the managed Meshtastic CLI being invoked by absolute
    path in its post-steps.

    Prefers the sibling `python3` when it exists, so the running process's executable
    BASENAME is deterministic. Process identity is matched on that basename, and
    `sys.executable` is `.../bin/python` in a venv on some boxes and `.../bin/python3` on
    others — which silently made a live component read as stopped.
    """
    import os
    import sys
    exe = sys.executable or "python3"
    sibling = os.path.join(os.path.dirname(exe), "python3")
    if os.path.basename(exe) != "python3" and os.path.exists(sibling):
        return sibling
    return exe


def _paths_subst(text: str, runtime: str, source: str, band: str, inst: Instance = TEMPLATE) -> str:
    """Substitute ONLY controller-derived paths and the instance's ports into a literal token/value."""
    out = (inst.subst(text).replace("{runtime}", runtime)
               .replace("{source}", source)
               .replace("{controller_python}", _controller_python())
               .replace("{band}", band or ""))
    if "{" in out and "}" in out:
        raise CommandError(f"unresolved placeholder in token: {text!r}")
    return out


def rid_port(port: int, rid: str) -> int:
    """rN's port derived from the base (r1's, a saved or static port): + 133 x (n - 1) (DEC-W348); r1 and no radio keep
    it. A radio above r64, or a derived port that leaves 1024..65535, is refused by name (B3-D15)."""
    n = int(rid[1:]) if rid else 1
    if n > PORT_RADIOS:
        raise CommandError(f"radio {rid} has no ports: an instance with listeners runs on r1..r{PORT_RADIOS} "
                           f"(base + {PORT_STEP} x (n - 1))")
    derived = port + PORT_STEP * (n - 1)
    if not 1024 <= derived <= 65535:
        raise CommandError(f"port {port} on {rid} gives {derived}, outside 1024..65535")
    return derived


def _param_raw(p, params, inst: Instance) -> str:
    """A run param's raw value for one instance. The default is its template, rendered for the instance. A saved
    value of a radio-derived port param (its default a whole `{port:B}`) is the base (r1's) port; rN derives from it,
    + 133 x (n - 1) (DEC-W348): Instance.port, the rule the firewall rows follow (firewall.instance_port)."""
    saved = (params or {}).get(p.name)
    raw = str(p.default_template or p.default) if saved is None else str(saved)
    if saved is not None and _PORT_RE.fullmatch(p.default_template or str(p.default)) and raw.strip().isdigit():
        return str(rid_port(int(raw), inst.rid))          # the saved base itself, never mapped again (G2 4)
    raw = inst.subst(raw)
    if "{rid}" in raw:                               # W3-1: never a socket path without this instance's radio
        raise CommandError(f"{p.name}: needs this instance's radio (no radio id given)")
    return raw


_RFLOG = re.compile(r"\{runtime\}/logs/r[1-9][0-9]?/rf-daemon\.log")


def expand_argv(tokens, comp, params, op, runtime: str, source: str,
                band: str = "", *, inst: Instance = TEMPLATE, daemon: dict | None = None) -> list[str]:
    """Expand an argv token template to a validated argv list (no shell). `daemon`: the instance's daemon values
    for `{daemon:…}` ({"power": POWER}); none refuses a template that names one."""
    by_name = {p.name: p for p in comp.run_params}
    out: list[str] = []
    for tok in tokens:
        # `{asset}/...` -> a read-only packaged-data path, exactly as in build_step_argv and
        # the build launcher. Same placeholder, same meaning everywhere: without it a post-step
        # that runs a SHIPPED helper (graywolf's provisioning) would die at start with
        # "unresolved placeholder" while the identical token works in a build step. Resolved
        # first because it is controller-derived, never operator input.
        if tok == "{asset}" or tok.startswith("{asset}/"):
            out.append(_asset_token(tok))
            continue
        if tok.startswith("{") and tok.endswith("}") and tok.count("{") == 1:
            inner = tok[1:-1]
            kind, _, name = inner.partition(":")
            if kind == "param":
                p = by_name.get(name)
                if p is None:
                    raise CommandError(f"unknown run-param token {tok}")
                raw = _param_raw(p, params, inst)
                # W7-8: the daemon's RF-log path is checked as its raw template, before any substitution, and
                # only one form passes; there is no default, so an empty value is refused too.
                if getattr(p, "validator", "") == "rflog" and not _RFLOG.fullmatch(str(raw)):
                    raise validators.ValidationError(
                        f"{p.name}: {raw!r} is not {{runtime}}/logs/r<1-99>/rf-daemon.log")
                # A param default may reference operator identity / paths (e.g. chat
                # `call` defaults to "{callsign}"). Resolve those controller-derived
                # templates BEFORE validating the value.
                # No hidden placeholder: an EMPTY operator callsign substitutes as "" —
                # identity enforcement refuses the start long before this renders, and a
                # param whose validator requires a value fails typed here, never as a
                # silently transmitted N0CALL.
                raw = (inst.subst(raw).replace("{callsign}", op.callsign or "")
                          .replace("{runtime}", runtime).replace("{source}", source)
                          .replace("{band}", band or ""))
                val = validators.validate_param(p, raw)
                out.extend(emit_param(p, val))
                continue
            if kind == "daemon":
                out.append(_daemon_value(tok, name, daemon))
                continue
            if kind == "operator" and name == "callsign":
                # Requires a genuinely configured operator identity — starts that need it
                # are refused by identity enforcement first, so an empty value here is a
                # typed configuration error, never a placeholder on the air.
                out.append(validators.callsign(op.callsign, field="callsign",
                                               allow_empty=False))
                continue
            if inner == "band":
                if band:
                    out.append(band)
                continue
            # {runtime}/{source} alone as a whole token -> the path
            out.append(_paths_subst(tok, runtime, source, band, inst))
            continue
        # A literal token may embed only controller paths, never a user param.
        out.append(_paths_subst(tok, runtime, source, band, inst))
    if not out:
        raise CommandError("empty argv")
    return out


def instance_value(template: str, comp, params, runtime: str, source: str, band: str = "", *,
                   inst: Instance = TEMPLATE) -> str:
    """The value of a process spec's `instance_arg` for one instance: `{param:NAME}` is the
    param's validated VALUE (without the option `expand_argv` emits beside it), anything else
    takes the controller paths, as a literal argv token does."""
    if template.startswith("{param:") and template.endswith("}"):
        name = template[len("{param:"):-1]
        p = {x.name: x for x in comp.run_params}.get(name)
        if p is None:
            raise CommandError(f"unknown run-param token {template}")
        raw = _param_raw(p, params, inst).replace("{runtime}", runtime)
        return str(validators.validate_param(p, raw.replace("{source}", source)))
    return _paths_subst(template, runtime, source, band, inst)


def build_env(env_items, runtime: str, source: str, band: str = "", *, inst: Instance = TEMPLATE) -> dict:
    """Build an environment dict from typed items. A value of `@file:PATH` reads
    that file's first line (used for the MeshCom HMAC password) — no `$(cat)`.

    FAIL-CLOSED: a missing/unreadable/empty `@file:` secret raises CommandError
    (which blocks the launch/build) — it never silently becomes an empty string. A
    symlink, a non-regular file, more than 64 KiB or non-UTF-8 text is unreadable
    (`runtime_fs.read_secret_text`): never followed, read whole, or waited on.
    `@file?:PATH` is the OPTIONAL form: an absent/empty file yields "" (the
    `$(cat … 2>/dev/null)` semantics for optional secrets like the MeshCom
    HMAC); an UNREADABLE present file still fails closed."""
    env: dict[str, str] = {}
    for key, value in (env_items or ()):
        if not _ENV_NAME_RE.fullmatch(key):
            raise CommandError(f"invalid environment variable name: {key!r}")
        v = str(value)
        if v.startswith("@file?:"):
            path = _paths_subst(v[len("@file?:"):], runtime, source, band, inst)
            try:
                lines = runtime_fs.read_secret_text(path).splitlines()
                env[key] = lines[0].strip() if lines else ""
            except FileNotFoundError:
                env[key] = ""                    # optional secret: absent -> disabled
            except (OSError, ValueError) as exc:     # ValueError: not UTF-8 text
                raise CommandError(
                    f"optional secret file for {key} is unreadable: {exc}") from exc
            continue
        if v.startswith("@file:"):
            path = _paths_subst(v[len("@file:"):], runtime, source, band, inst)
            try:
                first = runtime_fs.read_secret_text(path).splitlines()
            except (OSError, ValueError) as exc:     # ValueError: not UTF-8 text
                raise CommandError(f"secret file for {key} is missing/unreadable: {exc}") from exc
            line = first[0].strip() if first else ""
            if not line:
                raise CommandError(f"secret file for {key} is empty: {path}")
            env[key] = line
        elif v.startswith("@env:"):                 # inherit a host env var (NAME[=DEFAULT])
            spec = v[len("@env:"):]
            name, sep, default = spec.partition("=")
            if not _ENV_NAME_RE.fullmatch(name):
                raise CommandError(f"invalid @env name in {v!r}")
            got = os.environ.get(name)
            env[key] = got if got is not None else (default if sep else "")
        else:
            env[key] = _paths_subst(v, runtime, source, band, inst)
    return env


def normalize_pre_steps(steps, runtime: str, source: str, band: str = "", *,
                        inst: Instance = TEMPLATE) -> list:
    """Resolve typed pre-steps into execution-ready tuples (paths substituted) — the ONE
    form consumed by the shared safe engine (`wrapper_runtime.apply_steps`). This is used
    both for an in-process controller start and for serializing a generated wrapper, so a
    wrapper and a normal start run byte-identical steps. Raises CommandError on a bad spec."""
    out = []
    for s in (steps or ()):
        k = s.get("kind")
        try:
            if k == "mkdir":
                out.append(("mkdir", _paths_subst(s["path"], runtime, source, band, inst),
                            str(s.get("mode", ""))))
            elif k == "chmod":
                out.append(("chmod", _paths_subst(s["path"], runtime, source, band, inst),
                            str(s["mode"])))
            elif k == "symlink":
                out.append(("symlink", _paths_subst(s["src"], runtime, source, band, inst),
                            _paths_subst(s["dst"], runtime, source, band, inst)))
            else:
                raise CommandError(f"unknown pre-step kind: {k!r}")
        except KeyError as exc:
            raise CommandError(f"pre-step {k} missing field {exc}") from exc
    return out


def run_pre_steps(steps, runtime: str, source: str, band: str = "", *, inst: Instance = TEMPLATE) -> None:
    """Execute typed controller-owned pre-steps through the SAME execution-time-safe
    engine the generated wrappers use (`wrapper_runtime.apply_steps`) — never a shell.
    Raises CommandError on failure (which blocks the launch)."""
    from . import wrapper_runtime
    from .paths import PathContainmentError, Paths
    try:
        tuples = normalize_pre_steps(steps, runtime, source, band, inst=inst)
        wrapper_runtime.apply_steps(Paths(runtime_root=Path(runtime)), tuples)
    except (OSError, ValueError, PathContainmentError) as exc:
        raise CommandError(f"pre-step failed: {exc}") from exc


_ASSET_SEG = re.compile(r"[A-Za-z0-9_.-]+")


def _asset_token(tok: str) -> str:
    """Resolve `{asset}/<rel>` to a packaged-data path (same read-only package data the
    config bases use, located via importlib.resources — never a repo-relative guess).

    Build helpers that cannot live in an UPSTREAM checkout ship with lhpc instead; this is
    the only way a step can reference them. Read-only by construction: package data is never
    a write destination, and the relative path is validated segment-by-segment so it can
    never traverse out of `lhpc/data/`."""
    rel = tok[len("{asset}"):].lstrip("/")
    parts = [p for p in rel.split("/") if p]
    if not parts or not all(_ASSET_SEG.fullmatch(p) and p not in ("..", ".") for p in parts):
        raise CommandError(f"unsafe packaged-asset path: {tok!r}")
    from .assets import asset_path
    p = asset_path("/".join(parts))
    # A file (script, patch, base) or a directory (a pip-installable package
    # shipped as package data, e.g. meshcore_host) — both are read-only inputs.
    if not (p.is_file() or p.is_dir()):
        raise CommandError(f"packaged asset not found: {tok!r}")
    return str(p)


def build_step_argv(step: dict, runner, runtime: str, source: str) -> list[str]:
    """Resolve a build/test step's argv (literals, a `{pkgconfig:NAME}` token expanded by
    invoking pkg-config with shell=False — never a backtick subshell — and `{asset}/...`
    for a helper shipped as lhpc package data)."""
    out: list[str] = []
    for tok in step.get("argv", []):
        if tok == "{asset}" or tok.startswith("{asset}/"):
            out.append(_asset_token(tok))
        elif tok.startswith("{pkgconfig:") and tok.endswith("}"):
            pkg = tok[len("{pkgconfig:"):-1]
            if not pkg or not _PKG_RE.fullmatch(pkg):
                raise CommandError(f"invalid pkg-config package name {pkg!r}")
            r = runner.run(["pkg-config", "--cflags", "--libs", pkg], 15.0, cwd=source)
            # FAIL-CLOSED: never build with compiler flags silently omitted.
            if r.returncode != 0:
                err = (r.stderr or "").strip()[:200]
                raise CommandError(f"pkg-config failed for {pkg!r}: {err or 'nonzero exit'}")
            out.extend((r.stdout or "").split())
        else:
            out.append(_paths_subst(tok, runtime, source, ""))
    if not out:
        raise CommandError("empty build/test argv")
    return out


def display_command(comp, op, runtime: str, source: str, band: str = "",
                    params: dict | None = None, *, inst: Instance = TEMPLATE, daemon: dict | None = None) -> str:
    """Human-readable, shell-quoted rendering of the structured run command — for
    manual wrappers and the dashboard ONLY. Never executed. `params` are the saved
    values a start would use (None = manifest defaults); one a start would refuse
    renders no command."""
    try:
        argv = expand_argv(comp.run_argv, comp, params, op, runtime, source, band, inst=inst, daemon=daemon)
    except (CommandError, validators.ValidationError):
        return ""
    return " ".join(shlex.quote(a) for a in argv)


# Steps a detached post-start launcher understands (all shell-free).
def _post_repeat(v) -> int:
    """A tcp_send `repeat`: a GENUINE integer >= 1. Rejects booleans and non-integral floats such
    as 1.5 (fail-closed); an all-digit string is accepted."""
    if isinstance(v, bool):
        raise CommandError(f"tcp_send: repeat must be an integer, not a boolean ({v!r})")
    if isinstance(v, int):
        n = v
    elif isinstance(v, str) and re.fullmatch(r"\+?[0-9]+", v.strip()):
        n = int(v)
    else:
        raise CommandError(f"tcp_send: repeat must be an integer >= 1 (got {v!r})")
    if n < 1:
        raise CommandError(f"tcp_send: repeat must be >= 1 (got {n})")
    return n


def _post_interval(v) -> float:
    """A tcp_send `interval`: a finite, non-negative number. Rejects booleans."""
    if isinstance(v, bool):
        raise CommandError(f"tcp_send: interval must be a number, not a boolean ({v!r})")
    if isinstance(v, (int, float)):
        f = float(v)
    elif isinstance(v, str):
        try:
            f = float(v)
        except ValueError:
            raise CommandError(f"tcp_send: interval must be a number (got {v!r})") from None
    else:
        raise CommandError(f"tcp_send: interval must be a number (got {v!r})")
    if not (math.isfinite(f) and f >= 0):
        raise CommandError(f"tcp_send: interval must be finite and >= 0 (got {v!r})")
    return f


def _post_schedule(v) -> list:
    """A tcp_send `schedule`: a non-empty list of [count, interval] tiers expressing a stepped
    retry cadence (e.g. [[8, 8], [6, 15], [22, 30]] = 8 attempts 8 s apart, then 6 at 15 s, then
    22 at a 30 s cap). Count follows the `repeat` rules, interval the `interval` rules —
    fail-closed on anything else."""
    if not isinstance(v, (list, tuple)) or not v:
        raise CommandError(
            f"tcp_send: schedule must be a non-empty list of [count, interval] pairs (got {v!r})")
    tiers = []
    for pair in v:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            raise CommandError(
                f"tcp_send: each schedule entry must be a [count, interval] pair (got {pair!r})")
        tiers.append((_post_repeat(pair[0]), _post_interval(pair[1])))
    return tiers


def _post_label(v) -> str:
    """A tcp_send `label`: the short human name used in status outcome lines."""
    if not isinstance(v, str) or not v.strip():
        raise CommandError(f"tcp_send: label must be a non-empty string (got {v!r})")
    return v.strip()


def _expand_gps_tokens(tokens, gps: dict | None):
    """Replace controller-owned GPS tokens in a post-step argv template.

    These come from the ONE resolved GPS plan, never from a run param — a stack must not be
    able to choose its own position source. `{gps_fixed_args}` expands to SEVERAL tokens (or
    none), which is why this runs before `expand_argv` rather than being a string replace.
    """
    g = gps or {}
    out = []
    for tok in tokens:
        if tok == "{gps_mode}":
            out.append(str(g.get("gps_mode", "NOT_PRESENT")))
        elif tok == "{gps_fixed_args}":
            out.extend(str(a) for a in g.get("gps_fixed_args", ()))
        elif tok == "{gps_args}":
            out.extend(str(a) for a in g.get("gps_args", ()))
        else:
            out.append(tok)
    return out


def _gps_token_value(spec: str, gps: dict | None) -> str:
    """Resolve a `skip_if_empty` reference to the text used for the empty test."""
    g = gps or {}
    if spec == "{gps_fixed_args}":
        return " ".join(str(a) for a in g.get("gps_fixed_args", ()))
    if spec == "{gps_mode}":
        return str(g.get("gps_mode", ""))
    return spec


def render_post_launcher(steps, comp, params, op, runtime: str, source: str,
                         band: str = "", binding: dict | None = None, gated: bool = False,
                         result_path: str = "", meta: dict | None = None,
                         gps: dict | None = None, require_all: bool = False,
                         inst: Instance = TEMPLATE, daemon: dict | None = None) -> str:
    """Serialize typed post-start steps into a self-contained Python launcher that runs them
    detached with no shell: delay / exec(argv) / tcp_wait / tcp_send. `binding` (main pid + start
    time + session/group) ties the runner to one exact main launch — it re-checks that main before
    every side-effectful step and stops if it ceased/was replaced. `gated=True` (DETACHED optional
    runners) makes it block on an arm byte from stdin before ANY step — the controller arms it only
    after its ownership record is durable; the synchronous REQUIRED path leaves it False. `daemon` holds the values
    the instance applies to its daemon ({"power": POWER}) for a tcp_send line's `{daemon:power}`."""
    if binding is not None:
        lid = binding.get("main_launch_id") if isinstance(binding, dict) else None
        ints_ok = isinstance(binding, dict) and all(
            not isinstance(binding.get(k), bool) and isinstance(binding.get(k), int)
            and binding.get(k) > 0
            for k in ("main_pid", "main_starttime", "main_pgid", "main_sid"))
        if not (isinstance(lid, str) and lid and ints_ok):
            raise CommandError("post-start binding must carry a non-empty main_launch_id and "
                               "POSITIVE integer main pid/starttime/pgid/sid")
    resolved = []
    for step in (steps or ()):
        # Declarative placeholder guard (no shell): skip this step entirely when the named param
        # resolves to a skip value — e.g. MeshCom sends NO `--setcall` for an empty callsign.
        # The raw resolved value (before validation) is compared, so an empty value that a
        # validator would reject still cleanly skips rather than failing the render.
        guard = step.get("skip_if_param")
        if guard is not None:
            gp = {p.name: p for p in comp.run_params}.get(guard)
            if gp is None:
                raise CommandError(f"post-step skip_if_param references unknown run param {guard!r}")
            # An ABSENT key defaults to [] (never skips); a SUPPLIED value must be a list/tuple of
            # strings only — a falsey non-list (None/False/0/""/{}) is rejected just as strictly as
            # [True]/[1], never silently coerced to [].
            if "skip_values" in step:
                sv = step["skip_values"]
                if not isinstance(sv, (list, tuple)) or not all(isinstance(v, str) for v in sv):
                    raise CommandError("post-step skip_values must be a list/tuple of strings only")
            else:
                sv = []
            graw = str((params or {}).get(guard, gp.default))
            graw = graw.replace("{callsign}", op.callsign or "").strip()
            if graw in [str(v) for v in sv]:
                # skipping is right for an OPTIONAL step, but a REQUIRED one that
                # silently vanishes makes the launcher exit 0 and the run report "required
                # post-start completed" without ever sending it — a false guarantee. Identity
                # enforcement already refuses an empty/placeholder callsign before launch, so
                # this is unreachable in a normal start; if it is ever reached, fail loudly
                # rather than either lie or push the placeholder at the node.
                if step.get("required"):
                    raise CommandError(
                        f"required post-step {step.get('label') or step.get('kind')!r} would be "
                        f"skipped: {guard!r} is {graw!r} — set a real value first")
                continue
        kind = step.get("kind")
        if kind == "delay":
            resolved.append({"kind": "delay", "seconds": float(step.get("seconds", 0))})
        elif kind == "exec":
            # A step whose only reason to exist is a GPS value that resolved to nothing is
            # SKIPPED, not run with an empty argument — `meshtastic --host X` with no action
            # would succeed while doing nothing, which is exactly the false success the
            # required-both-ways contract is meant to rule out.
            if "skip_if_empty" in step and not _gps_token_value(step["skip_if_empty"], gps).strip():
                continue
            argv = expand_argv(_expand_gps_tokens(step["argv"], gps),
                               comp, params, op, runtime, source, band, inst=inst)
            exe = shutil.which(argv[0]) or argv[0]
            for cand in step.get("paths", []):
                c = _paths_subst(cand, runtime, source, band, inst)
                if Path(c).exists():
                    exe = c
                    break
            # `require_all` (the explicit reconvergence path) treats EVERY step as gating, so an
            # otherwise-optional step — the node-identity `--set-owner` — must also succeed for the
            # run to pass. Ordinary start/poststart leave it False, so optional stays non-gating there.
            optional = (bool(step.get("optional")) and not step.get("required")) and not require_all
            # The status label defaults to the ORIGINAL argv[0]'s basename, never the resolved
            # path — an operator reads "region"/"meshtastic", not a managed venv location.
            resolved.append({"kind": "exec", "argv": [exe, *argv[1:]],
                             "optional": optional,
                             "label": (_post_label(step["label"]) if step.get("label")
                                       else os.path.basename(argv[0]) or "exec")})
        elif kind in ("tcp_wait", "tcp_send"):
            host = step.get("host", "127.0.0.1")
            try:                                      # no name lookup: nothing outside a wait's deadline; an int
                ipaddress.ip_address(host if isinstance(host, str) else "")   # passes ip_address, breaks the connect
            except ValueError:
                raise CommandError(f"{kind}: host must be an IP address, not {host!r}") from None
            d = {"kind": kind, "host": host,
                 "port": int(inst.subst(str(step["port"]))),
                 "optional": (bool(step.get("optional")) and not step.get("required"))
                             and not require_all}
            if kind == "tcp_wait":
                d["timeout"] = float(step.get("timeout", 60))
                if step.get("label"):
                    d["label"] = _post_label(step["label"])
            else:
                d["data"] = _post_data(step.get("data", ""), comp, params, op, runtime, source, band, inst, daemon)
                # A slow guest (e.g. QEMU firmware) may open its console port long before it is
                # ready to process a command. `repeat`/`interval` re-send the line until it lands
                # (idempotent settings like --setcall); default = send once. `schedule` expresses a
                # STEPPED cadence instead (tight early, backed-off cap later) for guests whose boot
                # time spans seconds-to-minutes; it is mutually exclusive with repeat/interval —
                # two sources of truth for the same window is exactly the malformed-metadata class
                # this render rejects. Malformed retry metadata is a typed render failure —
                # fail-closed, never a silent clamp. The per-attempt sleep list is precomputed here
                # so the runner has ONE sleep code path for both forms.
                if "schedule" in step:
                    if "repeat" in step or "interval" in step:
                        raise CommandError(
                            "tcp_send: schedule is mutually exclusive with repeat/interval")
                    per = [iv for cnt, iv in _post_schedule(step["schedule"])
                           for _ in range(cnt)]
                    d["repeat"] = len(per)
                    d["intervals"] = per[:-1]
                    d["window_s"] = sum(per)            # the schedule's END: the last slot plus its own interval
                else:
                    d["repeat"] = _post_repeat(step.get("repeat", 1))
                    d["interval"] = _post_interval(step.get("interval", 0))
                    d["intervals"] = [d["interval"]] * (d["repeat"] - 1)
                    d["window_s"] = d["interval"] * d["repeat"]
                if step.get("label") is not None:
                    d["label"] = _post_label(step["label"])
                if step.get("on_exhausted") == "warn":     # a console that never answers warns, never fails
                    d["on_exhausted"] = "warn"
                # ACKNOWLEDGEMENT-AWARE sending (17 blind --setcall
                # connects starved the MeshCom node's heap and killed its web UI):
                #  * stop_on: read the reply after each send; a match STOPS the repeats
                #    (one acknowledged send instead of the full blind window);
                #  * probe/probe_stop_on: query first and SKIP every send when the
                #    device already has the desired state (idempotent across restarts —
                #    NVS-persisted settings never get re-pushed).
                #  * probe_value/probe_expect: the VALUE form — a regex with one group captures
                #    the device's current value; send only when a COMPLETE value is reported and
                #    differs. A reply without it (empty, cut, other format) proves nothing: no send.
                for fld in ("stop_on", "probe", "probe_stop_on"):
                    if step.get(fld):
                        d[fld] = _post_data(str(step[fld]), comp, params, op, runtime,
                                            source, band, inst, daemon)
                pv, pe = step.get("probe_value"), step.get("probe_expect")
                if (pv is None) != (pe is None) and step.get("probe_line") is None:
                    raise CommandError("tcp_send: probe_value and probe_expect come as a pair")
                if pv is not None:
                    if not step.get("probe"):
                        raise CommandError("tcp_send: probe_value needs a probe to send")
                    if step.get("probe_stop_on"):
                        raise CommandError("tcp_send: probe_stop_on and probe_value/probe_expect "
                                           "are two answers to one question — use one")
                    try:
                        rx = re.compile(str(pv))
                    except re.error as exc:
                        raise CommandError(f"tcp_send: probe_value is not a regex: {exc}") from exc
                    if rx.groups != 1:
                        raise CommandError("tcp_send: probe_value needs exactly one capture group")
                    d["probe_value"] = str(pv)          # a pattern: never placeholder-expanded
                    d["probe_expect"] = _post_data(str(pe), comp, params, op, runtime,
                                                   source, band, inst, daemon)
                #  * probe_line/ack_line/refused_line: the LINE form (MeshCom's TX power, G2 B2-B4) — fixed
                #    templates, each matched against WHOLE reply lines only, compiled here into linear patterns
                #    (no manifest regex reaches the runner). The probe's lines that match give the device's
                #    value (the whole reply is read); two different ones prove nothing. A send is confirmed only by
                #    a fresh probe after its ACK line; a refusal line in the reply is named.
                if any(step.get(k) is not None for k in _LINE_KEYS):
                    d.update(_line_form(step, lambda t: _post_data(t, comp, params, op, runtime, source, band, inst,
                                                                   daemon)))
            resolved.append(d)
        elif kind == "log_wait":
            # B2a: wait for a line in a log file (MeshCom: the firmware's own console announcement); the path is
            # opened fresh on every poll, so a guest reboot's new log (a moved symlink) is read from its start.
            from .lifecycle import LOG_WAIT_MAX_S
            path, pattern, timeout = step.get("path"), step.get("pattern"), step.get("timeout", 0)
            if not isinstance(path, str) or not path:
                raise CommandError("log_wait: path must be a non-empty string")
            if not isinstance(pattern, str) or not pattern:
                raise CommandError("log_wait: pattern must be a non-empty string")
            if type(timeout) not in (int, float) or not 0 < timeout <= LOG_WAIT_MAX_S:
                raise CommandError(f"log_wait: timeout must be > 0 and <= {LOG_WAIT_MAX_S:.0f} s")
            clock = step.get("shares_clock")
            if clock is not None and (not isinstance(clock, str) or not clock):
                raise CommandError("log_wait: shares_clock must be a non-empty string")
            full = _paths_subst(path, runtime, source, band, inst)
            roots = tuple(r.rstrip("/") + "/" for r in (runtime, source) if r.rstrip("/"))
            if not full.startswith(roots) or ".." in full.split("/"):
                # LHPC's own files only, under its runtime or source root (both on local block storage: FUSE and
                # network filesystems there are out of scope, docs/deployment.md)
                raise CommandError(f"log_wait: path must lie under the runtime or source root: {path!r}")
            resolved.append({"kind": "log_wait", "path": full,
                             "roots": [os.path.realpath(r) for r in (runtime, source) if r.rstrip("/")],
                             "pattern": pattern, "timeout": float(timeout), "label": _post_label(step.get("label") or "log"),
                             "optional": (bool(step.get("optional")) and not step.get("required")) and not require_all,
                             **({"clock": clock} if clock else {})})
        else:
            raise CommandError(f"unknown post-step kind {kind!r}")
    # DESCRIPTOR-SAFE sidecar location, validated HERE so the standalone runner never has to trust
    # (or re-derive) an absolute path: it receives the runtime ROOT plus the runtime-RELATIVE
    # components and walks them with dir_fd + O_DIRECTORY|O_NOFOLLOW. O_NOFOLLOW on the leaf alone
    # never protected a swapped `state/post` PARENT.
    root_s, rel_parts = "", ()
    if result_path:
        if not runtime:
            raise CommandError("a post-start result path requires the runtime root")
        rel = os.path.relpath(str(result_path), str(runtime))
        parts = tuple(p for p in rel.split(os.sep) if p and p != ".")
        if (not parts or ".." in parts or os.path.isabs(rel)
                or any("/" in p or "\x00" in p for p in parts)):
            raise CommandError(
                f"post-start result path escapes the runtime root: {result_path!r}")
        root_s, rel_parts = str(runtime), parts
    # Collect the exact coordinate values any step will pass, so the launcher can mask them
    # if a child fails and quotes its own arguments back.
    pos_values = []
    for _s in resolved:
        if _s.get("kind") != "exec":
            continue
        _av = _s.get("argv") or []
        for _i, _tok in enumerate(_av):
            if _tok in ("--setlat", "--setlon", "--setalt") and _i + 1 < len(_av):
                pos_values.append(str(_av[_i + 1]))
    # ONE pass over the template: an inserted value (a node name may read "__ROOT__") is never
    # scanned again, so it can never be taken for a later marker.
    fills = {"POS_VALUES": repr(sorted(set(pos_values))), "STEPS": repr(resolved),
             "BINDING": repr(binding), "GATED": repr(bool(gated)),
             "META": repr(dict(meta or {})), "ROOT": repr(root_s),
             "RESULT_REL": repr(rel_parts)}
    return re.sub(r"__(POS_VALUES|STEPS|BINDING|GATED|META|ROOT|RESULT_REL)__",
                  lambda m: fills[m.group(1)], _POST_RUNNER)


# The line form's template slots (G2 B4): bounded atoms only, so a compiled line pattern is linear in the line.
_LINE_SLOTS = {"{value}": "(-?[0-9]{1,3})", "{int}": "-?[0-9]{1,3}", "{float}": "[0-9]{1,4}[.][0-9]{1,6}",
               "{word}": "[A-Za-z]{1,16}"}
_LINE_KEYS = ("probe_line", "ack_line", "refused_line")
# MeshCom's printdeb(n) may put the number on the same line before a printfdeb reply (UART); allowed, never required.
_LINE_ECHO = "(?:-?[0-9]{1,3})?"


def _line_rx(name: str, template, expand) -> str:
    """The anchored pattern of a line-form template: literal text (its `{daemon:…}`/`{param:…}` placeholders
    expanded first) and the slots of _LINE_SLOTS. `probe_line` carries exactly one `{value}`, the others none."""
    if not isinstance(template, str) or not 0 < len(template) <= 120 or "\n" in template or "\r" in template:
        raise CommandError(f"tcp_send: {name} must be one line of 1..120 characters")
    want = 1 if name == "probe_line" else 0
    if template.count("{value}") != want:
        raise CommandError(f"tcp_send: {name} needs {want} {{value}} slot(s)")
    parts = re.split(r"(\{value\}|\{int\}|\{float\}|\{word\})", expand(template))
    body = "".join(_LINE_SLOTS.get(p) or re.escape(p) for p in parts)
    return body if name == "probe_line" else f"{_LINE_ECHO}({body})"     # group 1: the line without the echo


def _line_form(step: dict, expand) -> dict:
    """The rendered line form of a tcp_send step: all three templates, a probe and a probe_expect, and none of the
    regex form's keys (one way to read one reply)."""
    if any(step.get(k) is None for k in _LINE_KEYS) or not step.get("probe") or step.get("probe_expect") is None:
        raise CommandError("tcp_send: the line form needs probe, probe_expect, probe_line, ack_line and refused_line")
    if any(step.get(k) is not None for k in ("probe_value", "probe_stop_on", "stop_on", "refused_on")):
        raise CommandError("tcp_send: the line form takes no probe_value, probe_stop_on, stop_on or refused_on")
    return {"probe": expand(str(step["probe"])), "probe_expect": expand(str(step["probe_expect"])),
            **{k: _line_rx(k, step[k], expand) for k in _LINE_KEYS}}


# The values a run line or a tcp_send line may take from the instance's daemon apply, each with the shape its value
# must have.
_DAEMON_VALUES = {"power": r"-?[0-9]{1,2}"}


def _daemon_value(tok: str, name: str, daemon: dict | None) -> str:
    """`{daemon:<name>}`'s value for this instance, or CommandError: a launch or a line never goes out without it."""
    value = str((daemon or {}).get(name, ""))
    if name not in _DAEMON_VALUES or not re.fullmatch(_DAEMON_VALUES[name], value):
        raise CommandError(f"no {tok} value for this instance (got {value!r})")
    return value


def _post_data(template: str, comp, params, op, runtime, source, band, inst: Instance = TEMPLATE,
               daemon: dict | None = None) -> str:
    """Expand a tcp_send data line: literal text with whole {param:…}/{operator:…}
    placeholders replaced by their single validated value, and `{daemon:power}` by the POWER the instance applies to
    its daemon (MeshCom's `--txpower`). No such value refuses the render: the line is never sent without it."""
    import re
    def repl(m):
        kind, _, name = m.group(0)[1:-1].partition(":")
        if kind == "daemon":
            return _daemon_value(m.group(0), name, daemon)
        return " ".join(expand_argv([m.group(0)], comp, params, op, runtime, source, band, inst=inst))
    return re.sub(r"\{[a-z]+:[a-z_]+\}", repl, template)


_POST_RUNNER = '''\
import os, re as _re, select, socket, stat, sys, time, subprocess
STEPS = __STEPS__
# Exact position values THIS launcher passes to a child, so a failing step's error text
# cannot echo them back into the log. Filled by the renderer; empty when no GPS step runs.
_POS_VALUES = __POS_VALUES__
BINDING = __BINDING__
GATED = __GATED__
META = __META__
ROOT = __ROOT__
RESULT_REL = __RESULT_REL__
RESULTS = []
_CLOCKS = {}                               # shares_clock group -> the monotonic start of its first wait
_MAX_RECORDS = 32
_MAX_DETAIL = 200

def _close_all(fds):
    for fd in reversed(fds):
        try:
            os.close(fd)
        except OSError:
            pass

def _walk_parent():
    # DESCRIPTOR-ANCHORED descent to the sidecar's PARENT under ROOT, mirroring
    # lhpc.core.runtime_fs._walk_parent (this runner is standalone stdlib-only and cannot import
    # lhpc — keep the two in step). The ROOT is the trusted anchor and may LEGITIMATELY be a
    # symlink in the operator's setup, so it is opened WITHOUT O_NOFOLLOW; every component UNDER
    # it is opened O_DIRECTORY|O_NOFOLLOW relative to its parent's fd, so a parent swapped to a
    # symlink or a non-directory between validation and use is refused AT THE SYSCALL. O_NOFOLLOW
    # on the leaf alone never covered that. Returns the fd list (deepest last) or None.
    fds = []
    try:
        fds.append(os.open(ROOT, os.O_RDONLY | os.O_DIRECTORY))
        for comp in RESULT_REL[:-1]:
            fds.append(os.open(comp, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                               dir_fd=fds[-1]))
        return fds
    except OSError:
        _close_all(fds)
        return None

def _flush_results(done=False):
    # Terminal-outcome sidecar for the controller's status view. Best-effort: a write failure
    # must never change the runner's exit semantics, and an unsafe parent or leaf must never
    # cause a write OUTSIDE the runtime root — it fails the sidecar only.
    if not RESULT_REL:
        return
    try:
        import json
        blob = json.dumps({"v": 1, "meta": META, "binding": BINDING,
                           "steps": RESULTS[:_MAX_RECORDS], "done": done}).encode("utf-8")
    except Exception:
        return
    fds = _walk_parent()
    if fds is None:
        return
    pfd, name = fds[-1], RESULT_REL[-1]
    tmp = None
    try:
        try:
            lst = os.stat(name, dir_fd=pfd, follow_symlinks=False)
            if not stat.S_ISREG(lst.st_mode):
                return        # symlink / dir / FIFO / device leaf -> never publish through it
        except FileNotFoundError:
            pass              # first write: no leaf yet
        # UNIQUE temp leaf created RELATIVE to the held parent fd. NOTHING is pre-unlinked: the
        # old code deleted a path it had only predicted. O_EXCL means a collision is retried,
        # never consumed.
        fd = None
        for _ in range(64):
            cand = ".%s.tmp-%d-%s" % (name, os.getpid(), os.urandom(8).hex())
            try:
                fd = os.open(cand, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                             0o600, dir_fd=pfd)
            except FileExistsError:
                continue
            tmp = cand
            break
        if tmp is None:
            return
        with os.fdopen(fd, "wb") as f:
            f.write(blob)
            f.flush()
            os.fchmod(f.fileno(), 0o600)   # mode on the HELD fd (umask-proof, no re-resolve)
            fst = os.fstat(f.fileno())     # what we hold IS a fresh, single-link regular file
            if not stat.S_ISREG(fst.st_mode) or fst.st_nlink != 1:
                raise OSError("unsafe temp leaf")
            os.fsync(f.fileno())           # the rename must publish DURABLE content
        os.rename(tmp, name, src_dir_fd=pfd, dst_dir_fd=pfd)
        tmp = None
        os.fsync(pfd)                      # durable rename (parent dir entry)
    except Exception:
        if tmp is not None:
            try:
                os.unlink(tmp, dir_fd=pfd)
            except OSError:
                pass
    finally:
        _close_all(fds)

def _clean(text):
    # BOUNDED, SANITISED excerpt of a child's stderr. Tracebacks and file lines are dropped
    # whole (they leak the venv layout and, via a repr'd argument, potentially a secret); what
    # remains is collapsed to ONE printable line and hard-capped. The status view NEVER renders
    # this field — the full text goes to the post-start log, which the operator opens on purpose.
    out = []
    for line in (text or "").splitlines():
        s = line.strip()
        if not s or s.startswith("Traceback") or s.startswith("File "):
            continue
        out.append(s)
    joined = " ".join(out[-4:])
    joined = "".join(c for c in joined
                     if 0x20 <= ord(c) < 0x7F and c not in ('"', "'", "`"))
    return joined[:_MAX_DETAIL]

def _scrub(text):
    # POSITION SCRUB. A failing GPS step reports what it was asked to do, so a child's error
    # text can carry the operator's coordinates ("--setlat 51.4779"), a raw NMEA sentence, or
    # gpsd JSON. This log is written to disk and read by the console, so the child's output is
    # masked before it is emitted anywhere. Two layers: the exact values THIS launcher passed,
    # and generic position-shaped patterns for anything the child produced on its own.
    if not text:
        return text
    for _v in _POS_VALUES:
        if _v:
            text = text.replace(_v, "<redacted>")
    text = _re.sub(r"\\$G[A-Z]{3,4}[^\\r\\n]*", "<nmea redacted>", text)
    text = _re.sub(r"(?i)\\b(lat|lon|latitude|longitude)\\b(\\s*[:=]\\s*)-?\\d+(\\.\\d+)?",
                   r"\\1\\2<redacted>", text)
    return text

def _record(entry):
    # Flushed on EVERY append, so a failed step can never leave a successful empty sidecar
    # behind when the launcher exits non-zero.
    if len(RESULTS) < _MAX_RECORDS:
        RESULTS.append(entry)
        _flush_results()

def _armed():
    # ARM GATE: the controller writes ONE arm byte on stdin ONLY after this runner's ownership
    # record is durable. Until then the runner performs NO post-step side effect. EOF (the gate
    # closed without arming) or a bounded timeout -> exit having done nothing.
    try:
        r, _w, _x = select.select([0], [], [], 30)
        return bool(r) and os.read(0, 1) == b"1"
    except OSError:
        return False

def _main_ok():
    # BOUND to one exact main launch: before any side-effectful step re-verify that main pid is
    # ALIVE (not zombie/dead) and still has the SAME start time + session/group. A ceased, replaced
    # (pid reused with a new start time), or zombie main -> stop: never touch a restarted main.
    if not BINDING:
        return True
    try:
        with open("/proc/%d/stat" % BINDING["main_pid"], "rb") as f:
            rest = f.read().rsplit(b") ", 1)[1].split()
        state = rest[0].decode("ascii", "replace")
        pgrp, session, starttime = int(rest[2]), int(rest[3]), int(rest[19])
    except (OSError, ValueError, IndexError):
        return False
    if state in ("Z", "X", "x"):          # zombie / dead -> treat as ceased
        return False
    return (starttime == BINDING["main_starttime"] and session == BINDING["main_sid"]
            and pgrp == BINDING["main_pgid"])

def _main_gone_stop(rest):
    # The bound main is gone: no further step runs. The outcome is judged by EVERY step left, not
    # by the one that noticed: each REQUIRED step that never ran is recorded as main-gone and the
    # runner exits 1; only an all-optional remainder stops quietly with 0.
    req = [r for r in rest if r["kind"] != "delay" and not r.get("optional", True)]
    for r in req:
        _lbl = r.get("label") or ("exec" if r["kind"] == "exec" else "%s:%s" % (r["host"], r["port"]))
        entry = {"kind": r["kind"], "label": _lbl, "outcome": "main-gone", "attempts": 0,
                 "elapsed_s": 0.0, "skipped": True}
        if r["kind"] in ("tcp_wait", "tcp_send"):
            entry.update(host=r["host"], port=r["port"])
        _record(entry)
    sys.exit(1 if req else 0)

def _why_stop(end):
    # THE exit test of every wait: the bound main gone, else the step's deadline passed; None = go on.
    if not _main_ok():
        return "main-gone"
    return "timeout" if time.monotonic() >= end else None

_CAP = 16 << 20                            # a log is read from its start up to this; a larger one is said so

def _said(text, t, final):
    # `text` in the answer `t` as a whole token: on each side where it starts or ends in a letter, digit or "-", it
    # must not run on into one ("Call:DL1AB-1" is in neither "OldCall:DL1AB-1" nor "Call:DL1AB-12"). A match at the
    # answer's end counts only for a complete answer (`final`: the peer closed it); before that it waits for more.
    tok = r"[A-Za-z0-9-]"
    head = "(?<!" + tok + ")" if _re.match(tok, text[:1]) else ""
    tail = "" if not _re.match(tok, text[-1:]) else "(?!" + tok + ")" if final else "(?=[^A-Za-z0-9-])"
    return _re.search(head + _re.escape(text) + tail, t) is not None

def _kept(a, b):
    # The same file, unchanged or only grown since `a` (an append keeps the bytes read before it valid).
    return a.st_ino == b.st_ino and (b.st_size > a.st_size or (b.st_size, b.st_mtime_ns) == (a.st_size, a.st_mtime_ns))

def _snapshot(rfd, end):
    # The file's first _CAP bytes, read to that size, as one consistent version: read in full and the file kept
    # (_kept) from before the read to after it, else it is read once more. Returns (bytes, larger than the cap,
    # the fstat before the read); None: no consistent read in two (or a stop).
    for _ in (1, 2):
        a = os.fstat(rfd)
        want, data = min(a.st_size, _CAP), b""
        while len(data) < want:
            if _why_stop(end):
                return None                       # nothing starts after the deadline or main's end
            chunk = os.pread(rfd, want - len(data), len(data))
            if not chunk:
                break                             # shrunk meanwhile: this read is not the whole version
            data += chunk
        if len(data) == want and _kept(a, os.fstat(rfd)):
            return data, a.st_size > _CAP, a
    return None

def _log_scan(s, end, t0, lbl):
    # ONE pass per poll and no state between passes. The path's file is pinned with O_PATH, which opens no device
    # (a FIFO, a tty or a serial port is never opened), must be a regular file under the roots, and is read from
    # its start through the pin as one consistent version (_snapshot); a hit counts only if the path still names
    # that file afterwards and the deadline and the bound main still hold. Both descriptors are closed on every
    # exit, each on its own. Boundary: the files are LHPC's own, under its runtime and source roots on local block
    # storage; FUSE and network filesystems there are out of scope, and so are a rewrite within one mtime tick, an
    # in-place rewrite that also grows the file during or right after the read, and a log truncated and regrown on every pass.
    path, pat = s["path"], s["pattern"].encode()
    tries, seen, nxt, warned, big, closewarn = 0, "", t0 + 30, False, False, False
    while True:
        why = _why_stop(end)
        if why:
            return why, tries, seen, time.monotonic(), big
        tries += 1
        hit = again = False
        pfd = rfd = None
        seen, big = "", False                     # what THIS pass saw: a rotated or absent file keeps no old state
        try:
            pfd = os.open(path, os.O_PATH | os.O_CLOEXEC)
            st = os.fstat(pfd)
            real = os.readlink("/proc/self/fd/%d" % pfd)
            seen = os.path.basename(real)
            outside = not real.startswith(tuple(r.rstrip("/") + "/" for r in s["roots"]))
            if outside or not stat.S_ISREG(st.st_mode):
                if not warned:                    # the pinned file itself, wherever the path's symlinks led
                    sys.stderr.write("log_wait %s: %s %s\\n" % (lbl, path, "is outside the runtime and source roots"
                                                                  if outside else "is not a regular file"))
                    warned = True
            elif not _why_stop(end):              # no reopen once a stop holds
                rfd = os.open("/proc/self/fd/%d" % pfd, os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY | os.O_CLOEXEC)
                got = _snapshot(rfd, end)         # checks the stop before every read, the reopen's time included
                if got is not None:
                    data, big, snap = got
                    if pat in data and not _why_stop(end):   # nothing starts after a stop, this look included
                        cur = os.stat(path)
                        hit = cur.st_dev == st.st_dev and _kept(snap, cur)
                        again = not hit           # another file, or this one rewritten since the read: read again
        except OSError:
            pass                                  # absent (a guest provisioning) or unreadable: not yet
        finally:
            for fd in (rfd, pfd):
                if fd is not None:
                    try:
                        os.close(fd)              # each on its own: an error closing one never skips the other
                    except OSError as e:          # the descriptor is released anyway; said once per step
                        if not closewarn:
                            sys.stderr.write("log_wait %s: closing %s failed: %s\\n" % (lbl, path, e.strerror))
                            closewarn = True
        if hit:
            now = time.monotonic()
            return _why_stop(end) or "ready", tries, seen, now, big
        if again:
            continue
        if time.monotonic() >= nxt:
            sys.stderr.write("log_wait %s: waiting %d s (%s)\\n" % (lbl, time.monotonic() - t0, seen or "no log yet"))
            nxt += 30
        why = _why_stop(end)
        if why:
            return why, tries, seen, time.monotonic(), big
        time.sleep(max(0.0, min(2.0, end - time.monotonic())))   # the deadline may pass since the check

if GATED and not _armed():
    sys.exit(0)                            # detached runner never armed -> no side effects at all

for _si, s in enumerate(STEPS):
    k = s["kind"]
    try:
        if k == "delay":
            time.sleep(s["seconds"])
        elif k == "exec":
            t0 = time.monotonic()
            if not _main_ok():
                _record({"kind": "exec", "label": s.get("label", "exec"), "outcome": "main-gone",
                         "rc": None, "attempts": 0, "elapsed_s": 0.0})
                if not s.get("optional", True):
                    sys.exit(1)         # a required step that never ran is not a success
                _main_gone_stop(STEPS[_si + 1:])   # no further side effects; a required rest fails
            rc, err, cut = None, "", None    # cut: (outcome, detail) of an exec that timed out or could not start
            try:
                # stdout stays DEVNULL (the volume source); ONLY stderr is captured, re-emitted
                # verbatim to OUR stderr (the post-start log keeps full fidelity) and stored as a
                # sanitised, bounded excerpt that the status view never renders.
                cp = subprocess.run(s["argv"], shell=False, timeout=120,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                rc = cp.returncode
                err = _scrub((cp.stderr or b"").decode("utf-8", "replace"))
                if err:
                    sys.stderr.write(err if err.endswith("\\n") else err + "\\n")
            except subprocess.TimeoutExpired:
                cut = ("timeout", "")
            except OSError as e:        # ENOENT: the binary is not there at all
                cut = ("failed", _clean(str(e)))
            if not _main_ok():          # every outcome of an exec that ran up to 120 s counts only for a main still running
                _record({"kind": "exec", "label": s.get("label", "exec"), "outcome": "main-gone", "rc": rc,
                         "attempts": 1, "elapsed_s": round(time.monotonic() - t0, 1)})
                if not s.get("optional", True):
                    sys.exit(1)
                _main_gone_stop(STEPS[_si + 1:])
            if cut:
                _record({"kind": "exec", "label": s.get("label", "exec"), "outcome": cut[0],
                         "rc": None, "attempts": 1, "elapsed_s": round(time.monotonic() - t0, 1), "detail": cut[1]})
                if not s.get("optional", True):
                    sys.exit(1)
                continue
            _record({"kind": "exec", "label": s.get("label", "exec"),
                     "outcome": ("ok" if rc == 0 else "failed"), "rc": rc, "attempts": 1,
                     "elapsed_s": round(time.monotonic() - t0, 1),
                     "detail": ("" if rc == 0 else _clean(err))})
            if rc != 0 and not s.get("optional", True):
                sys.exit(rc)            # a required exec that fails fails the launcher
        elif k == "tcp_wait":
            t0 = time.monotonic()
            _lbl = s.get("label", "%s:%s" % (s["host"], s["port"]))
            if not _main_ok():
                _record({"kind": "tcp_wait", "label": _lbl, "host": s["host"], "port": s["port"],
                         "outcome": "main-gone", "attempts": 0, "elapsed_s": 0.0})
                if not s.get("optional", True):
                    sys.exit(1)
                _main_gone_stop(STEPS[_si + 1:])   # bound main already gone -> do not even wait
            end, tries = t0 + s["timeout"], 0
            while True:                 # the scan's exits: _why_stop before each try, sleep and the commit
                oc = _why_stop(end)
                if oc:
                    break
                rest = end - time.monotonic()
                if rest <= 0:           # an expired budget starts nothing, not even a short connect
                    oc = _why_stop(end) or "timeout"
                    break
                tries += 1
                try:                    # an IP address (the resolver's rule): no name lookup, only the connect
                    socket.create_connection((s["host"], s["port"]), min(2.0, rest)).close()
                    oc = _why_stop(end) or "ready"
                    break
                except OSError:
                    pass
                oc = _why_stop(end)
                if oc:
                    break
                time.sleep(max(0.0, min(2.0, end - time.monotonic())))   # may pass since the check
            _record({"kind": "tcp_wait", "label": _lbl, "host": s["host"], "port": s["port"],
                     "outcome": oc, "attempts": tries, "elapsed_s": round(time.monotonic() - t0, 1)})
            if oc == "main-gone":
                if not s.get("optional", True):
                    sys.exit(1)
                _main_gone_stop(STEPS[_si + 1:])   # main lost mid-wait: no further step runs
            if oc != "ready" and not s.get("optional", True):
                sys.exit(1)             # a required endpoint that never appears fails
        elif k == "log_wait":
            t0 = time.monotonic()
            _lbl = s.get("label", "log")
            if not _main_ok():
                _record({"kind": "log_wait", "label": _lbl, "path": s["path"], "outcome": "main-gone",
                         "attempts": 0, "elapsed_s": 0.0})
                if not s.get("optional", True):
                    sys.exit(1)
                _main_gone_stop(STEPS[_si + 1:])
            # ONE clock per step (a reboot re-reads, never restarts it); a shares_clock group's waits all end by
            # the group's start + their timeout (the stored start is never later than this one's)
            end = (_CLOCKS.setdefault(s["clock"], t0) if s.get("clock") else t0) + s["timeout"]
            oc, tries, seen, now, big = _log_scan(s, end, t0, _lbl)
            _record({"kind": "log_wait", "label": _lbl, "path": s["path"], "outcome": oc, "attempts": tries,
                     "elapsed_s": round(now - t0, 1),
                     **({"detail": "scanned the first %d MiB of a larger log" % (_CAP >> 20)} if big else {})})
            sys.stderr.write("log_wait %s: ready after %d s\\n" % (_lbl, now - t0) if oc == "ready" else
                             "log_wait %s: %s after %d s (log %s%s)\\n" % (_lbl, "not ready" if oc == "timeout" else oc,
                                                                         now - t0, s["path"],
                                                                         "; scanned the first %d MiB of a larger log"
                                                                         % (_CAP >> 20) if big else ""))
            if oc == "main-gone":
                if not s.get("optional", True):
                    sys.exit(1)
                _main_gone_stop(STEPS[_si + 1:])   # main lost mid-wait: no further step runs
            if oc != "ready" and not s.get("optional", True):
                sys.exit(1)                       # a required line that never appears fails the launcher
        elif k == "tcp_send":
            reps = s.get("repeat", 1)
            sent = 0
            t0 = time.monotonic()
            def _done(oc, n, reported=None, refusal=None):
                entry = {"kind": "tcp_send",
                         "label": s.get("label", "%s:%s" % (s["host"], s["port"])),
                         "host": s["host"], "port": s["port"], "outcome": oc,
                         "attempts": n, "elapsed_s": round(time.monotonic() - t0, 1)}
                if reported is not None:     # the value the node last reported (an unconfirmed one keeps it)
                    entry["reported"] = "".join(c for c in reported if c.isprintable())[:32]
                if refusal is not None:      # the device's refusal of the last send (refused_line)
                    entry["refusal"] = "".join(c for c in refusal if c.isprintable())[:64]
                _record(entry)
            def _read(conn, done):
                # ONE answer, read to its end: a slow guest (QEMU on a Zero 2 W) may take many
                # seconds for its first byte and pause between chunks. Up to 30 s for the first
                # byte, then at most 2 s of silence; stop as soon as `done` holds. Returns (the answer,
                # closed): only an answer the peer closed is complete - not one cut by the cap, a timeout or an error.
                buf, closed = b"", False
                end2 = time.monotonic() + 30.0
                while len(buf) < 4096:
                    left = end2 - time.monotonic()
                    if left <= 0:
                        break
                    conn.settimeout(min(left, 2.0) if buf else left)
                    try:
                        chunk = conn.recv(1024)
                    except OSError:              # includes socket.timeout
                        break
                    if not chunk:
                        closed = True
                        break
                    buf += chunk
                    if done(buf.decode("utf-8", "replace")):
                        break
                return buf.decode("utf-8", "replace"), closed
            lined = bool(s.get("probe_line"))
            valued = lined or bool(s.get("probe") and s.get("probe_value"))
            probing = valued or bool(s.get("probe") and s.get("probe_stop_on"))
            skipped = False
            answered = False             # some probe got a reply (value forms only)
            reported = None              # the value the node last reported (value forms only)
            refusal = None               # the last send's reply held a refusal line (line form)
            def _full(t):
                # The reply's COMPLETE lines (a last line still arriving is not one yet), without their CR.
                return [ln.rstrip("\\r") for ln in t.split("\\n")[:-1]]
            def _has(rx, t):
                return any(_re.fullmatch(rx, ln) for ln in _full(t))
            def _values(t):
                # The line form's values: every complete line matching probe_line. Two different ones prove nothing.
                return {m.group(1) for ln in _full(t) if (m := _re.fullmatch(s["probe_line"], ln))}
            def _probe_values():
                with socket.create_connection((s["host"], s["port"]), 2) as pc:
                    pc.sendall(s["probe"].encode())
                    return _read(pc, lambda t: False)[0]    # the WHOLE reply: a second power line is seen
            # The schedule is a CLOCK: attempt k starts no earlier than t0 + sum(ivs[:k]), and no
            # NEW attempt starts after its END, the last slot plus its own interval (checked at each
            # attempt's entry, after the sleep) — a required run sits inside the start's outer timeout,
            # so slow reads or a late sleep must not stretch it. An attempt begun before the end may
            # still send after it, behind a slow probe (2 s + 30 s): the required budget counts one
            # whole attempt (lifecycle.py).
            ivs = s.get("intervals") or [s.get("interval", 0)] * (reps - 1)
            window_end = t0 + s.get("window_s", 0)
            n = 0
            for i in range(reps):
                if i and window_end > t0 and time.monotonic() > window_end:
                    break                # the schedule is over: no NEW attempt
                n = i + 1
                if not _main_ok():
                    sys.stderr.write("tcp_send %s:%s: bound main gone/replaced -> stop (no send)\\n"
                                     % (s["host"], s["port"]))
                    _done("main-gone", i)
                    # exit WITHOUT sending — never hit a restarted main; a required send failed,
                    # and so does an optional one with a required step still to come
                    if not s.get("optional", True):
                        sys.exit(1)
                    _main_gone_stop(STEPS[_si + 1:])
                acked = False
                try:
                    if probing:
                        # READINESS-GATED (18 buffered callsign-push replays
                        # per start): the guest accepts connects long before its console
                        # is alive, and it serves ONE exchange per connection. Probe on
                        # its OWN connection; NO REPLY = still booting -> retry WITHOUT
                        # sending; a matching reply = already set -> ZERO sends, ever.
                        if lined:
                            _hit = lambda t: False                  # the whole reply (G2 B2: every power line)
                        elif valued:
                            _hit = lambda t: _re.search(s["probe_value"], t) is not None
                        else:
                            _hit = lambda t: _said(s["probe_stop_on"], t, False)
                        with socket.create_connection((s["host"], s["port"]), 2) as pc:
                            pc.sendall(s["probe"].encode())
                            r, closed = _read(pc, _hit)
                        if not r.strip():
                            sys.stderr.write("tcp_send %s:%s: console not ready "
                                             "(attempt %d/%d) -> no send\\n"
                                             % (s["host"], s["port"], i + 1, reps))
                            raise OSError("console deaf")
                        if lined:
                            answered = True
                            vals = _values(r)
                            if not vals:
                                sys.stderr.write("tcp_send %s:%s: probe reply incomplete "
                                                 "(attempt %d/%d) -> no send\\n"
                                                 % (s["host"], s["port"], i + 1, reps))
                                raise OSError("probe reply incomplete")
                            reported = vals.pop() if len(vals) == 1 else None
                            if reported is None:
                                sys.stderr.write("tcp_send %s:%s: the probe reply names different values "
                                                 "(attempt %d/%d) -> no proof, send\\n"
                                                 % (s["host"], s["port"], i + 1, reps))
                            elif reported == s["probe_expect"]:
                                sys.stderr.write("tcp_send %s:%s: probe matched -> already "
                                                 "set, skipping\\n" % (s["host"], s["port"]))
                                skipped = True
                                break
                        elif valued:
                            answered = True
                            m = _re.search(s["probe_value"], r)
                            if m is None:
                                sys.stderr.write("tcp_send %s:%s: probe reply incomplete "
                                                 "(attempt %d/%d) -> no send\\n"
                                                 % (s["host"], s["port"], i + 1, reps))
                                raise OSError("probe reply incomplete")
                            reported = m.group(1)
                            if m.group(1) == s["probe_expect"]:
                                sys.stderr.write("tcp_send %s:%s: probe matched -> already "
                                                 "set, skipping\\n" % (s["host"], s["port"]))
                                skipped = True
                                break
                        elif _said(s["probe_stop_on"], r, closed):
                            sys.stderr.write("tcp_send %s:%s: probe matched -> already "
                                             "set, skipping\\n" % (s["host"], s["port"]))
                            skipped = True
                            break
                    if not _main_ok():   # the probe read takes up to 30 s: the main is checked again before the send
                        break
                    with socket.create_connection((s["host"], s["port"]), 2) as c:
                        c.sendall(s["data"].encode())
                        if lined:
                            ans, _ = _read(c, lambda t: False)   # the whole reply: a refusal after an ACK is seen
                            # the LAST firmware refusal of the step: a later silent attempt never erases it (G2 N1)
                            refusal = next((m.group(1) for ln in _full(ans)
                                            if (m := _re.fullmatch(s["refused_line"], ln))), refusal)
                            acked = _has(s["ack_line"], ans)     # only starts the confirming probe below
                        elif s.get("stop_on"):
                            acked = _said(s["stop_on"], *_read(c, lambda t: _said(s["stop_on"], t, False)))
                    sent += 1                # one complete connect + sendall succeeded
                    if acked and lined:
                        # An ACK line only says the console printed one: the set holds when a FRESH probe reports
                        # exactly the wanted value (G2 B3). Unconfirmed until then, a failed probe included.
                        acked = False
                        vals = _values(_probe_values())
                        if vals:
                            reported = next(iter(vals)) if len(vals) == 1 else None
                        acked = vals == {s["probe_expect"]}
                        if not acked:
                            sys.stderr.write("tcp_send %s:%s: acknowledged, but the probe does not confirm "
                                             "(attempt %d/%d)\\n" % (s["host"], s["port"], i + 1, reps))
                except OSError as e:
                    sys.stderr.write("tcp_send %s:%s attempt %d/%d failed: %s\\n"
                                     % (s["host"], s["port"], i + 1, reps, e))
                if acked:
                    sys.stderr.write("tcp_send %s:%s: acknowledged on attempt %d\\n"
                                     % (s["host"], s["port"], i + 1))
                    break                # ACK received: no further blind repeats
                if i + 1 < reps:         # a zero-length schedule (plain `repeat`, no interval) has no clock
                    wait = t0 + sum(ivs[:i + 1]) - time.monotonic()
                    if wait > 0:
                        time.sleep(wait)
            if not _main_ok():           # a probe or ack read takes up to 30 s: no result counts for a main gone since
                sys.stderr.write("tcp_send %s:%s: bound main gone/replaced -> stop\\n" % (s["host"], s["port"]))
                _done("main-gone", n)
                if not s.get("optional", True):
                    sys.exit(1)
                _main_gone_stop(STEPS[_si + 1:])
            if skipped:
                _done("probe-matched", n)
                continue                 # desired state already present
            # Truthful: a REQUIRED send fails only if EVERY attempt failed (one success is enough,
            # even if later idempotent repeats fail). An OPTIONAL send never gates the start.
            if acked:
                _done("acked", n)
            elif valued and answered:
                # The node answered but never reported the wanted value (a cut reply, another
                # format, or a send it never took): record it as UNVERIFIED so `lhpc status` says
                # so. Diagnostic only: the step exits 0, as 0.9.2 did for a console that answered
                # (it sent blind and passed as `sent-unacked`); failing the start here would be a
                # changed refusal. A console that never answered still ends `exhausted` below.
                _done("unverified", n, reported, refusal)
                sys.stderr.write("tcp_send %s:%s: value never confirmed in %d attempt(s); the node may use %s%s\\n"
                                 % (s["host"], s["port"], n,
                                    "its own value %r" % reported if reported is not None else "an unknown value",
                                    "; it refused: %r" % refusal if refusal is not None else ""))
            elif sent == 0:
                _done("exhausted", n)
                if not s.get("optional", True):
                    sys.stderr.write("tcp_send %s:%s: all %d attempt(s) failed\\n"
                                     % (s["host"], s["port"], n))
                    if s.get("on_exhausted") != "warn":
                        sys.exit(1)
            else:
                _done("sent-unacked", n)
    except Exception:
        _flush_results()
        if not s.get("optional", True):
            sys.exit(1)
_flush_results(True)
'''


def render_build_launcher(steps: list, runtime: str, source: str,
                          lock_paths: list | tuple = (), index_lock: str = "",
                          result_name: str = "", attempt_id: str = "",
                          op: str = "", target: str = "", stack: str = "",
                          marker_path: str = "", marker_text: str = "",
                          inputs_path: str = "", inputs_text: str = "",
                          step_timeout: float | None = None,
                          shared_lock_paths: list | tuple = (),
                          consumed: list | tuple = (),
                          rev_path: str = "", rev_consumed: list | tuple = (),
                          round_lock_path: str = "") -> str:
    """A self-contained Python launcher that runs build/test steps sequentially with
    NO shell: it resolves `{pkgconfig:NAME}` via pkg-config and runs each argv with
    its env and cwd, streaming output. Returns nonzero on the first failing step.

    Index-to-source handoff (no race): the launcher holds the source-transaction INDEX
    lock (`index_lock`), acquires the `lock_paths` source flock(s) for its WHOLE lifetime,
    and only THEN releases the index lock. While the index lock is held no new journal can
    appear and the source lock is already taken, so a concurrent update/uninstall cannot
    race the running job. `shared_lock_paths` (a build's dependency sources) are held SHARED
    the same way, so a dependency cannot change while it is consumed. `consumed` lists the
    `(id, source dir)` pairs whose revisions the launcher appends to `marker_text`, read once
    it holds every lock (`build_plan.consumed_lines`)."""
    resolved = []
    for step in steps:
        # SECRETS-AT-REST: env is carried UNRESOLVED (the `@file:`/`@env:` tokens, not
        # their values) and resolved on-host at EXEC time inside the launcher runtime —
        # a secret value is NEVER written into the on-disk launcher `.py`. Env NAMES are
        # still validated here so a malformed spec fails at render, and resolution stays
        # fail-closed at exec (same `build_env` rules). Argv `{pkgconfig:}` stays deferred.
        raw_env = [[str(k), str(v)] for k, v in (step.get("env") or {}).items()]
        for k, _v in raw_env:
            if not _ENV_NAME_RE.fullmatch(k):
                raise CommandError(f"invalid environment variable name: {k!r}")
        # `{asset}/...` resolves to a read-only packaged-data path (same as the CLI path's
        # build_step_argv); `{pkgconfig:}` stays deferred to the launcher runtime; everything else is a
        # controller-derived path substitution. Without the {asset} case a build step that link-gates via
        # the shipped helper (meshcom-qemu, meshtastic) would fail the WEB/detached build with an
        # "unresolved placeholder" while the CLI build succeeded.
        def _launcher_tok(t: str) -> str:
            t = str(t)
            if t == "{asset}" or t.startswith("{asset}/"):
                return _asset_token(t)
            if t.startswith("{pkgconfig:"):
                return t
            return _paths_subst(t, runtime, source, "")
        argv = [_launcher_tok(t) for t in step.get("argv", [])]
        entry = {"argv": argv, "env_items": raw_env}
        # Quiet-step preamble: substituted at render time (static controller text, no
        # secrets) and printed by the launcher runtime BEFORE the step's `+ argv` echo.
        if step.get("announce"):
            entry["announce"] = _paths_subst(str(step["announce"]), runtime, source, "")
        resolved.append(entry)
    # Descriptor-safe spec: carry the runtime root + runtime-relative lock NAMES (all locks
    # live under `state/locks/`), NOT trusted absolute paths. The shared runtime rebuilds
    # `Paths(runtime_root)` and opens each via a full parent no-follow walk.
    from pathlib import Path as _P
    spec = {"steps": resolved, "cwd": source, "runtime_root": str(runtime),
            "lock_names": sorted(_P(p).name for p in lock_paths),
            "shared_lock_names": sorted(_P(p).name for p in shared_lock_paths),
            "index_lock_name": (_P(index_lock).name if index_lock else ""),
            # The box-wide lock of a box that runs its console jobs one at a time (build_plan.round_lock):
            # held for the job's whole run, waited for before any other lock. "" = parallel.
            "round_lock_name": (_P(round_lock_path).name if round_lock_path else ""),
            # Web-job attempt identity (all plain identity strings — no secrets) so the child can
            # gate on its job marker and record a terminal green/red result. "" for non-web builds.
            "result_name": result_name, "attempt_id": attempt_id,
            "op": op, "target": target, "stack": stack,
            # Build-completion marker (plain paths/identity text, no secrets): the CLI
            # path writes it via lifecycle.build(); the detached path must do the same,
            # or a web Build succeeds while the component still reads NOT built.
            "marker_path": marker_path, "marker_text": marker_text,
            # Build-input sidecar (declared inputs + consumed-asset digests), written BEFORE
            # the marker — the same contract as lifecycle.build().
            "inputs_path": inputs_path, "inputs_text": inputs_text,
            # The receipt's (id, source dir) pairs: their revisions are read under the locks.
            "consumed": [[str(cid), str(src)] for cid, src in consumed],
            # A binary-capable component's own-revision side file (written before the marker;
            # its revision is read under the locks too).
            "rev_path": rev_path, "rev_consumed": [[str(cid), str(src)] for cid, src in rev_consumed]}
    # Per-step timeout (the component's manifest build/test timeout, as on the CLI path); absent
    # -> the runtime's own default. LHPC_BUILD_STEP_TIMEOUT_S still overrides it at exec time.
    # Carried as a STRING: repr() of a non-finite float (TOML allows inf/nan) is the bare name
    # `inf`/`nan`, a NameError in the launcher before the runtime's float()+isfinite check can
    # fail safe with exit 3.
    if step_timeout is not None:
        spec["step_timeout"] = str(step_timeout)
    return _BUILD_RUNNER.replace("__SPEC__", repr(spec))


# THIN wrapper: the generated launcher embeds an immutable spec literal and delegates ALL
# security-sensitive behavior (locks, journal preflight, timeout, pkg-config, process-tree
# termination, cleanup) to the tested `lhpc.core.build_launcher_runtime` module.
_BUILD_RUNNER = '''\
from lhpc.core import build_launcher_runtime
build_launcher_runtime.run(__SPEC__)
'''
