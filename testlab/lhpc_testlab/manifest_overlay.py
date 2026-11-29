"""The lab manifest overlay: the REAL packaged manifest with exactly two source stanzas
retargeted at locally-materialized fake repos (the fake `loraham_daemon` and a stub
RadioLib build-dependency), so `lhpc install daemon` runs the PRODUCTION adopt → build →
start path with zero network and a deterministic pin (the link strategy comes from the [install] config, not the manifest — the schema forbids it there). The render is line-based; the
written overlay is tree-identical to the packaged manifest except the declared edits, checked before the write.

Invariant (`check`): the rendered overlay parses, equals the packaged tree with EXACTLY the declared edits (each
landed at the place found by identity; the graywolf sink is the provision argv's last run, so any earlier igate
setter is overridden by it), the meshtastic module param is the sole writer of its (section, key), and no source
value is left as a tree value (no operator igate token as an argv item); anything else aborts the write and removes
the old overlay.
"""
from __future__ import annotations

import copy
import tomllib
from pathlib import Path

from lhpc.core import runtime_fs
from lhpc.core.manifest import _parse_file_config, default_manifest_path

# (source path in the stanza) -> (adopt local_dir the fake repo is materialized under)
RETARGETS = {"src/loraham-daemon": "loraham-daemon-fake",
             "src/RadioLib": "radiolib-fake"}

# Line-level swaps: config bases the lab replaces with a simulated-hardware variant
# (meshtasticd runs upstream's `Module: sim` radio — no SPI, everything else real).
# The sim yaml is staged into the runtime root by reset (the manifest validator only
# accepts {runtime}/... or {asset}/... bases, and {asset} is lhpc/data — not this
# package), so the swap points there.
SIM_YAML_RUNTIME = "{runtime}/state/testlab/meshtasticd-sim.yaml"

# SAFETY: point graywolf's iGate upstream at the lab's local APRS-IS sink at RENDER time. The operator's two tokens
# `{param:igate_server}`/`{param:igate_port}` (they read the OPERATOR's config) are dropped, and the sink's literal
# `--igate-server 127.0.0.1 --igate-port 14580` is the provision argv's LAST run: graywolf-provision.py parses both
# flags as plain argparse store options, where the last occurrence wins, so no earlier token can point graywolf
# elsewhere. That rests on the consumer's two options: an alias, append, nargs, dest or parser change there needs a
# review of this rule (tests/stacks/test_graywolf_provision.py pins the last-wins behaviour). The overlay check
# confirms the edit and that no operator igate token is left as an argv item. graywolf is Go (bypasses the DNS
# interposer). `{param:igate}` (enable/disable) is kept.
GRAYWOLF_SINK_FROM = '"{param:igate}", "{param:igate_server}", "{param:igate_port}",'
GRAYWOLF_SINK_TO = '"{param:igate}",'
# inserted with the source line's indent before the first later line that starts with `]` (the argv's close)
GRAYWOLF_SINK_TAIL = '"--igate-server", "127.0.0.1", "--igate-port", "14580",'

# A radio on backend spi keeps the sim base's `Module: sim`: the module param otherwise writes `RF95` over it, and
# meshtasticd then requests the SPI radio's GPIO lines, which the lab has none of (it aborts at start). Backend daemon
# stays `transparent`: the lab's fake-daemon leg.
MODULE_FROM = 'from_backend = { daemon = "transparent", spi = "RF95" }'
MODULE_TO = 'from_backend = { spi = "sim" }'   # E3 mutant: transparent override dropped
BASE_FROM = 'base = "{asset}/bases/meshtasticd.yaml"'
LINE_SWAPS = {BASE_FROM: f'base = "{SIM_YAML_RUNTIME}"',
              GRAYWOLF_SINK_FROM: GRAYWOLF_SINK_TO, MODULE_FROM: MODULE_TO}


def overlay_path(paths) -> Path:
    # The name marks "written by the checked generator" (render -> check -> write): a file of the older, unchecked
    # generator (`manifest.toml`) is never loaded. A change of that trust rule renames the file again.
    return paths.under("state", "testlab", "manifest-checked.toml")


class OverlayCheckFailed(Exception):
    """The rendered overlay failed its check; `.rows` names each miss (reset prints them). No overlay is left."""

    def __init__(self, rows: list[str]):
        super().__init__("; ".join(rows))
        self.rows = rows


def generate(paths, commits: dict[str, str]) -> Path:
    """Render the overlay, check it, then write it. `commits` maps the RETARGETS local_dir -> fake-repo HEAD.
    Any miss (or any exception of the render or the check) removes the old overlay and raises OverlayCheckFailed:
    an overlay on disk has always passed the check."""
    cause = None
    try:
        packaged = default_manifest_path().read_text()
        text = _render(packaged, commits)
        rows = check(packaged, text, commits)
    except Exception as exc:                # the render reads TOML values as text: an escape is a row, never a write
        cause, rows = exc, [f"overlay: render or check failed ({type(exc).__name__}: {exc})"]
    if rows:
        overlay_path(paths).unlink(missing_ok=True)
        raise OverlayCheckFailed(rows) from cause
    runtime_fs.atomic_write(paths, overlay_path(paths), text, 0o600)   # replaces the old overlay atomically
    return overlay_path(paths)


def _render(packaged: str, commits: dict[str, str]) -> str:
    lines = packaged.splitlines(keepends=True)
    out: list[str] = []
    i = 0
    stack_id = ""
    tail = None                             # the graywolf sink line, pending until the argv's closing `]`
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        # Track the current stack (the stack `id` is unindented; component ids are
        # indented) so the daemon-specific edit applies only to it.
        if line.startswith('id = "'):
            stack_id = stripped.split('"')[1]
        # The daemon is ALWAYS the fake (source-only) — drop its binary channel so
        # `lhpc install daemon` never resolves to the real aarch64 Pi binary (which
        # needs SPI). meshcom/meshtastic keep THEIR binary specs (that is the point).
        if stack_id == "daemon" and stripped == "[stack.binary]":
            i += 1
            while i < len(lines):
                s = lines[i].strip()
                if not s or s.startswith("["):
                    break
                i += 1
            continue
        target = src_path = None
        if stripped == "[stack.component.source]":
            # Peek the stanza's `path =` line (comments before it are fine) to decide
            # whether it is a retarget — and REUSE that peeked value; re-reading a
            # hard-coded offset crashed on a leading comment (re-review finding).
            # scan the WHOLE stanza (until a blank line or the next table header) for
            # `path =` — not just a contiguous run, so a reordered key never hides it.
            j = i + 1
            while j < len(lines):
                p = lines[j].strip()
                if not p or p.startswith("["):
                    break
                if p.startswith("path ="):
                    src_path = p.split('"')[1]
                    target = RETARGETS.get(src_path)
                    break
                j += 1
        if target is None:
            if tail is not None and stripped.startswith("]"):
                out.append(tail)
                tail = None
            swapped = LINE_SWAPS.get(stripped)
            if swapped is not None:
                indent = line[:len(line) - len(line.lstrip())]
                out.append(f"{indent}{swapped}\n")
                if stripped == GRAYWOLF_SINK_FROM:
                    tail = f"{indent}{GRAYWOLF_SINK_TAIL}\n"
            else:
                out.append(line)
            i += 1
            continue
        indent = line[:len(line) - len(line.lstrip())]
        out.append(line)
        out.append(f'{indent}path = "{src_path}"\n')
        out.append(f'{indent}pin_commit = "{commits[target]}"\n')
        out.append(f'{indent}pin_tag = "testlab"\n')
        out.append(f'{indent}remote = ""\n')
        out.append(f'{indent}branch = ""\n')
        out.append(f'{indent}local_dir = "{target}"\n')
        # Skip the ORIGINAL stanza body (until a blank line / next table header).
        i += 1
        while i < len(lines):
            s = lines[i].strip()
            if not s or s.startswith("["):
                break
            i += 1
    return "".join(out)


# ---- the check: the rendered tree vs the packaged tree with exactly the declared edits ---------------------------
# The tree values are derived from the LINE_SWAPS strings (one table): a `key = value` line -> its value; the graywolf
# line is a run of argv items.
def _value(line: str):
    return next(iter(tomllib.loads(line).values()))


def _argv_run(line: str) -> list:
    return tomllib.loads(f"x = [{line}]")["x"]


_GW_FROM, _GW_TO, _GW_TAIL = (_argv_run(x) for x in (GRAYWOLF_SINK_FROM, GRAYWOLF_SINK_TO, GRAYWOLF_SINK_TAIL))
_BASE_FROM, _BASE_TO = _value(BASE_FROM), _value(LINE_SWAPS[BASE_FROM])
_MODULE_FROM, _MODULE_TO = _value(MODULE_FROM), _value(MODULE_TO)
# values that must be nowhere in the overlay: the hardware sources and the operator's igate tokens
_SOURCE_VALUES = [_BASE_FROM, _MODULE_FROM, *(v for v in _GW_FROM if v not in _GW_TO)]


class _Miss(Exception):
    """An edit's place is not found by identity (0 or >= 2 matches)."""


def _one(items, key: str, value, where: str) -> dict:
    hits = [x for x in items if isinstance(x, dict) and x.get(key) == value]
    if len(hits) != 1:                      # never the first of several
        raise _Miss(f"{where} {key}={value!r}: {len(hits)} matches")
    return hits[0]


def _component(tree, stack_id: str, component_id: str) -> dict:
    return _one(_one(tree["stack"], "id", stack_id, "stack")["component"], "id", component_id, "component")


def _drop_daemon_binary(tree, commits):
    stack = _one(tree["stack"], "id", "daemon", "stack")
    if "binary" not in stack:
        raise _Miss("not in the packaged stack")
    del stack["binary"]


def _retarget(path: str, target: str):
    def edit(tree, commits):
        hits = [c for s in tree["stack"] for c in s.get("component", []) if c.get("source", {}).get("path") == path]
        if len(hits) != 1:
            raise _Miss(f"component source path={path!r}: {len(hits)} matches")
        hits[0]["source"] = {"path": path, "pin_commit": commits[target], "pin_tag": "testlab", "remote": "",
                             "branch": "", "local_dir": target}
    return edit


def _graywolf_sink(tree, commits):
    steps = _component(tree, "graywolf", "graywolf")["post_steps"]
    argv = _one(steps, "label", "provision", "post_step")["argv"]
    n = len(_GW_FROM)
    at = [i for i in range(len(argv)) if argv[i:i + n] == _GW_FROM]
    if len(at) != 1:
        return False
    argv[at[0]:at[0] + n] = _GW_TO
    argv += _GW_TAIL                        # the sink is the argv's last run (argparse: the last occurrence wins)
    return True


def _meshtastic_base(tree, commits):
    config = _component(tree, "meshtastic", "meshtastic")["config_file"]
    if config["base"] != _BASE_FROM:
        return False
    config["base"] = _BASE_TO
    return True


def _meshtastic_module(tree, commits):
    config = _component(tree, "meshtastic", "meshtastic")["config_file"]
    param = _one(config["param"], "name", "module", "param")
    # the product writes a file param by its (section, key), the last writer winning. The check's conservative
    # rule: any other writer of the module param's (section, key), set, omit or only_backend, aborts (one rule, no
    # reasoning by order or kind); keyed by the product's own parser (key defaults to name, section to "").
    parsed = _parse_file_config(config).params
    mod = next(p for p in parsed if p.name == "module")
    writers = [p.name for p in parsed if (p.section, p.key) == (mod.section, mod.key)]
    if len(writers) != 1:
        raise _Miss(f"{len(writers)} writers of ({mod.section}, {mod.key}) ({', '.join(writers)})")
    if param["from_backend"] != _MODULE_FROM:
        return False
    param["from_backend"] = _MODULE_TO
    return True


# (edit name, its declared place for a "missing" row, the edit on the expected tree)
_EDITS = [("daemon binary", "stack[daemon].binary", _drop_daemon_binary),
          *((f"retarget {target}", f"component source path={path!r}", _retarget(path, target))
            for path, target in RETARGETS.items()),
          ("graywolf sink", "stack[graywolf].component[graywolf].post_steps[provision].argv", _graywolf_sink),
          ("meshtastic base", "stack[meshtastic].component[meshtastic].config_file.base", _meshtastic_base),
          ("meshtastic module", "stack[meshtastic].component[meshtastic].config_file.param[module].from_backend",
           _meshtastic_module)]


def check(packaged_text: str, rendered_text: str, commits: dict[str, str]) -> list[str]:
    """The rows of every miss; empty = the overlay may be written."""
    try:
        packaged = tomllib.loads(packaged_text)
    except tomllib.TOMLDecodeError as exc:
        return [f"packaged manifest: not valid TOML ({exc})"]
    try:
        rendered = tomllib.loads(rendered_text)
    except tomllib.TOMLDecodeError as exc:
        return [f"overlay: not valid TOML ({exc})"]
    expected = copy.deepcopy(packaged)
    rows = []
    for name, place, edit in _EDITS:
        try:
            if edit(expected, commits) is False:
                rows.append(f"{name}: source not as declared")
        except _Miss as miss:
            rows.append(f"{name}: {miss}")
        except (KeyError, IndexError, TypeError):
            rows.append(f"{name}: {place} missing")
    if not rows:
        diffs = list(_diff(expected, rendered, ""))
        rows += [f"differs at {p}" for p in diffs[:5]] + ([f"+{len(diffs) - 5} more"] if len(diffs) > 5 else [])
    rows += [f"source value left at {p}" for p in _source_values(rendered, "")]
    return rows


def _identity(item):
    """A list item's name in a row path: its id, else name, else label (None = not a keyed item)."""
    if isinstance(item, dict):
        for key in ("id", "name", "label"):
            if isinstance(item.get(key), str):
                return item[key]
    return None


def _keyed(items: list) -> dict | None:
    """The items by identity when every item has a unique one, else None (the list is compared whole)."""
    ids = [_identity(x) for x in items]
    return dict(zip(ids, items, strict=True)) if items and None not in ids and len(set(ids)) == len(ids) else None


def _diff(expected, actual, path: str):
    """The paths where the trees differ: dicts by key, keyed lists by identity (and their order), others whole."""
    if type(expected) is not type(actual):
        yield path or "<root>"
    elif isinstance(expected, dict):
        for key in sorted(set(expected) | set(actual)):
            at = f"{path}.{key}" if path else key
            if key not in expected or key not in actual:
                yield at
            else:
                yield from _diff(expected[key], actual[key], at)
    elif isinstance(expected, list) and (ke := _keyed(expected)) is not None and (ka := _keyed(actual)) is not None:
        if [k for k in ke if k in ka] != [k for k in ka if k in ke]:
            yield f"{path} (order)"         # TOML arrays are ordered (post_steps order is execution order)
        for key in [*ke, *(k for k in ka if k not in ke)]:
            if key not in ke or key not in ka:
                yield f"{path}[{key}]"
            else:
                yield from _diff(ke[key], ka[key], f"{path}[{key}]")
    elif expected != actual:
        yield path


def _source_values(node, path: str):
    """The paths of every value equal to a source value, anywhere in the tree."""
    if any(node == v for v in _SOURCE_VALUES):
        yield path
    if isinstance(node, dict):
        for key, value in node.items():
            yield from _source_values(value, f"{path}.{key}" if path else key)
    elif isinstance(node, list):
        for i, value in enumerate(node):
            yield from _source_values(value, f"{path}[{_identity(value) or i}]")
