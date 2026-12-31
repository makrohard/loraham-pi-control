"""Manifest loading.

The manifest is the central, version-controllable description of every stack and
component. The loader parses the schema (per-band daemons, structured process
identity, probeable endpoints, resource compatibility modes, source pins and
runtime dependencies) into the `model` dataclasses.

Configuration layering: see docs/architecture.md, "Manifest and config layers".

Uses the stdlib `tomllib` (Python 3.11+). Read-only: it never writes or fetches.
"""

from __future__ import annotations

import dataclasses
import re
import tomllib
from pathlib import Path

from . import commands, daemon_params, validators
from .assets import asset_path
from .model import (
    BinarySpec,
    Component,
    ComponentKind,
    ControllerSpec,
    EndpointSpec,
    FileConfig,
    FileParam,
    FirewallMeta,
    ProcessSpec,
    Requirement,
    ResourceClaim,
    ResourceKind,
    ResourceMode,
    RunParam,
    SourceSpec,
    Stack,
    SystemdScope,
    UnitRef,
)
from .radio_models import CHIPS


def _state_root(raw: dict) -> str:
    """`state_root`: exactly `state/<name>` (one plain segment) or empty — `clean` removes it."""
    v = str(raw.get("state_root", "") or "")
    if v and not re.fullmatch(r"state/[a-z0-9][a-z0-9._-]*", v):
        raise ManifestError(f"{raw.get('id', '?')}: state_root must be 'state/<name>', got {v!r}")
    return v


def _secret_files(raw: dict) -> tuple[str, ...]:
    """`secret_files`: bare filenames under config/secrets/ — `clean --purge` removes them."""
    v = raw.get("secret_files", []) or []
    if not isinstance(v, list) or not all(
            isinstance(n, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", n) and n != "secrets.toml"
            for n in v):
        raise ManifestError(f"{raw.get('id', '?')}: secret_files must be bare filenames, got {v!r}")
    return tuple(v)


def _parse_file_config(raw: dict | None) -> FileConfig | None:
    if not raw:
        return None
    params = tuple(
        FileParam(
            name=p["name"], key=p.get("key", p["name"]), section=p.get("section", ""),
            kind=p.get("kind", "str"),
            choices=tuple(str(c) for c in p.get("choices", [])),
            default=_template_value(p.get("default", ""))[0], default_template=_template_value(p.get("default", ""))[1],
            label=p.get("label", ""),
            advanced=p.get("advanced", False), apply_mode=p.get("apply_mode", "restart"),
            min=p.get("min"), max=p.get("max"),
            band_defaults=tuple((str(k), str(v)) for k, v in p.get("band_defaults", {}).items()),
            preset_defaults=tuple((str(k), str(v)) for k, v in p.get("preset_defaults", {}).items()),
            hidden=p.get("hidden", False),
            validator=p.get("validator", ""),
            group=p.get("group", ""),
            omit_if_empty=p.get("omit_if_empty", False),
            secret_ref=str(p.get("secret_ref", "")),
            secret_file=str(p.get("secret_file", "")),
            radio_power=p.get("radio_power", False) is True,
            card_ident=_card_ident(p, "config_file"),
            from_backend=tuple((str(k), str(v)) for k, v in (p.get("from_backend", {}) or {}).items()),
            from_panel=str(p.get("from_panel", "")),
            only_backend=str(p.get("only_backend", "") or ""),
        )
        for p in raw.get("param", [])
    )
    path = raw["path"]
    base = raw.get("base", "")
    # Static containment policy: a generated-config path/base must be a `{runtime}/...`
    # destination OR a RELATIVE path under the managed source — never an arbitrary absolute
    # path, unknown `{placeholder}`, or a `..` traversal. A BASE may additionally be
    # `{asset}/...` (a template shipped as lhpc package data, read-only); a generated
    # DESTINATION may not. Runtime-`Paths` checks happen at write time; this rejects
    # malformed manifest destinations at load.
    for label, value in (("config_file.path", path), ("config_file.base", base)):
        if not value:
            continue
        if value == "{runtime}" or value.startswith("{runtime}/"):
            continue
        if label == "config_file.base" and value.startswith("{asset}/"):
            if ".." in value.split("/"):
                raise ManifestError(f"{label} must not traverse, got {value!r}")
            continue
        if value.startswith(("/", "{")) or ".." in value.split("/"):
            raise ManifestError(
                f"{label} must be '{{runtime}}/...', '{{asset}}/...' (base only) or a relative "
                f"source path, got {value!r}")
    fmt = raw.get("fmt", "keyval")
    if fmt not in _CONFIG_FMTS:
        raise ManifestError(f"config_file.fmt {fmt!r} unknown "
                            f"(allowed: {', '.join(sorted(_CONFIG_FMTS))})")
    mode = raw.get("mode", 0o644)
    if isinstance(mode, str):
        mode = int(mode, 8)
    if mode not in _CONFIG_MODES:
        raise ManifestError(f"config_file.mode {mode:#o} not permitted "
                            f"(allowed: {', '.join(oct(m) for m in sorted(_CONFIG_MODES))})")
    # A secret must never be able to compete with an operator-settable value, and a file
    # carrying one must not be world-readable. Both secret sources share these invariants;
    # they differ only in WHERE the value comes from (operator secrets.toml vs a
    # controller-managed file under config/secrets/).
    for prm in params:
        if prm.radio_power and prm.kind != "int":
            raise ManifestError(f"param {prm.name!r} has radio_power and must be kind int")
        if prm.from_backend and not (prm.hidden and prm.kind == "str"):
            raise ManifestError(f"param {prm.name!r} has from_backend and must be a hidden str")
        if prm.only_backend and prm.from_backend:
            raise ManifestError(f"param {prm.name!r} has both only_backend and from_backend")
        if prm.only_backend and prm.kind == "flag":
            raise ManifestError(f"param {prm.name!r} has only_backend and is a flag (an unchecked flag writes false)")
        if prm.from_panel and (prm.from_panel not in daemon_params.SECTION_KEYS or (prm.hidden and not prm.omit_if_empty)):
            raise ManifestError(f"param {prm.name!r}: from_panel {prm.from_panel!r} must name a panel row of "
                                f"{', '.join(daemon_params.SECTION_KEYS)}; a hidden one must set omit_if_empty")
        if prm.secret_ref and prm.secret_file:
            raise ManifestError(f"param {prm.name!r} declares both secret_ref and secret_file "
                                f"— a secret has exactly one source")
        if prm.secret_ref:
            if prm.secret_ref.count(".") != 1 or not all(prm.secret_ref.split(".")):
                raise ManifestError(f"secret_ref {prm.secret_ref!r} must be '<table>.<key>'")
        elif prm.secret_file:
            # A BARE filename: config/secrets/<name>. Anything path-shaped could escape the
            # managed secrets directory, so it is rejected at LOAD, not at write time.
            if "/" in prm.secret_file or prm.secret_file in (".", "..") \
                    or prm.secret_file.startswith("."):
                raise ManifestError(f"secret_file {prm.secret_file!r} must be a bare filename "
                                    f"under config/secrets/")
        else:
            continue
        which = "secret_ref" if prm.secret_ref else "secret_file"
        if not prm.hidden:
            raise ManifestError(f"param {prm.name!r} has {which} and must be hidden")
        if prm.default or prm.band_defaults:
            raise ManifestError(f"param {prm.name!r} has {which} and must not declare "
                                f"a default or band_defaults — the secret is the only source")
        # OWNER-ONLY, not exactly 0600: a secret-bearing config may also be read-only to its
        # owner (0400), which is how a config LHPC writes but a co-resident client must not
        # is declared. LHPC's own writer is unaffected — `runtime_fs.atomic_write_bytes`
        # renames a fresh temp leaf over the target, and rename needs permission on the
        # DIRECTORY, not the file. What 0400 stops is an in-place `open(path, "wb")`.
        if mode not in _SECRET_CONFIG_MODES:
            raise ManifestError(f"config_file carrying {which} param {prm.name!r} must be "
                                f"owner-only (0600 or 0400), got {mode:#o}")
    path, path_t = _template_value(path)
    return FileConfig(path=path, path_template=path_t, fmt=fmt, mode=mode,
                      base=base, apply_cmd=raw.get("apply_cmd", ""),
                      params=params)

_CONFIG_FMTS = {"keyval", "env", "toml-update", "yaml-update", "ini-update"}
_CONFIG_MODES = {0o644, 0o640, 0o600, 0o400}
# The subset a config carrying a secret may declare: owner-only, nothing group- or
# world-readable. 0400 additionally keeps a co-resident client from rewriting it in place.
_SECRET_CONFIG_MODES = {0o600, 0o400}

_DEFAULT_MANIFEST = asset_path("manifest.example.toml")   # package data (wheel-safe)


def default_manifest_path() -> Path:
    return _DEFAULT_MANIFEST


def load_manifest(path: Path | None = None) -> tuple[Stack, ...]:
    """Load and parse the manifest into Stack/Component objects (read-only). Also VALIDATES
    any present `[controller]` table (strict parser, result discarded) so an invalid
    controller declaration is rejected here — not silently ignored by dashboard, bootstrap,
    auto-install, or normal stack paths. """
    stacks, _controller = _load_stacks_and_controller(path)
    return stacks


def resolve_exec_paths(stacks: tuple[Stack, ...], paths) -> tuple[Stack, ...]:
    """The stacks with every `process.exec_path` resolved for THIS install: `{source}` as the component's source
    directory (as its start renders it), `{controller_python}` as this controller's interpreter."""
    def resolved(comp):
        spec = comp.process
        if spec is None or not spec.exec_path:
            return comp
        src = str(paths.resolve_source(comp.source.path) if comp.source else paths.runtime_root)
        exe = spec.exec_path.replace("{source}", src).replace("{controller_python}", commands._controller_python())
        return dataclasses.replace(comp, process=dataclasses.replace(spec, exec_path=exe))
    return tuple(dataclasses.replace(st, components=tuple(resolved(c) for c in st.components)) for st in stacks)


def _load_stacks_and_controller(path: Path | None):
    """Shared load+parse: stacks + the (validated) controller. `parse_controller` raises
    `ManifestError` on any invalid `[controller]` table (unknown key, nested sub-table,
    fixed-path/branch violation, id collision)."""
    manifest_path = path or _DEFAULT_MANIFEST
    with manifest_path.open("rb") as fh:
        data = tomllib.load(fh)
    stacks = parse_manifest(data)
    known = {s.id for s in stacks} | {c.id for s in stacks for c in s.components}
    return stacks, parse_controller(data, known)


class ManifestError(Exception):
    """A manifest declared an invalid or unsafe lifecycle spec (fail early)."""


# "gps-feed": verified from the feed's own readiness marker (its upstream source),
# never from the endpoint path existing — a PTY exists the instant it is created.
_READINESS = {"process", "endpoint", "daemon-band", "manual", "external-systemd",
              "gps-feed"}
_PRE_KINDS = {"mkdir", "chmod", "symlink"}
_POST_KINDS = {"delay", "exec", "tcp_wait", "tcp_send", "log_wait"}
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# A require's `module` probe is a TOP-LEVEL python module name only. Dotted names are refused on
# purpose: `importlib.util.find_spec("parent.child")` IMPORTS the parent package to locate the child,
# and this probe runs on read-only dependency/status paths that must stay side-effect free.
_MODULE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _require_module(value, cid: str) -> str:
    """Validate a require's optional `module` probe name."""
    s = str(value or "").strip()
    if not s:
        return ""
    if not _MODULE_NAME.fullmatch(s):
        raise ManifestError(
            f"{cid}: require module must be a top-level python module name "
            f"(no dots), got {s!r}")
    return s


REQUIRE_SOURCES = ("pinned", "stable", "dev", "binary")   # the `--source` values a require's `sources` may name (manual needs what
#                                                      pinned needs: `Requirement.holds_on`)


def _require_sources(value, cid: str) -> tuple[str, ...]:
    """Validate a require's optional `sources` list (the install sources it holds on; empty = every source)."""
    vals = tuple(str(v) for v in (value or ()))
    bad = [v for v in vals if v not in REQUIRE_SOURCES]
    if bad:
        raise ManifestError(f"{cid}: require sources must be among {', '.join(REQUIRE_SOURCES)}, got {bad[0]!r}")
    return vals


def _check_token(cid: str, tok: str, names: set) -> None:
    """Validate one argv token's grammar: a whole placeholder must reference a known
    param/operator/controller name; a literal may embed only {runtime}/{source}/{band} and the
    instance tokens ({port:…}, {port_of:…}, {instance_dir}, {instance_index}…), and must contain no other stray braces."""
    instance_free = commands.TEMPLATE.subst(tok)     # the instance tokens resolve; a bad base raises
    if tok.startswith("{") and tok.endswith("}") and tok.count("{") == 1 and instance_free == tok:
        inner = tok[1:-1]
        kind, _, name = inner.partition(":")
        if kind == "param":
            if name not in names:
                raise ManifestError(f"{cid}: unknown parameter placeholder {tok!r}")
        elif kind == "operator":
            if name != "callsign":
                raise ManifestError(f"{cid}: unknown operator placeholder {tok!r}")
        elif kind == "daemon":                       # the instance's daemon apply (the MeshCom bridge's ceiling)
            if name not in commands._DAEMON_VALUES:
                raise ManifestError(f"{cid}: unknown daemon placeholder {tok!r}")
        # `controller_python` is controller-derived like runtime/source: it resolves to THIS
        # controller's interpreter, so lhpc's own internal services (the GPS bridge) never
        # run through whatever python3 happens to be on PATH.
        # `gps_mode` / `gps_fixed_args` are controller-owned post-step values resolved from
        # the ONE global GPS plan (see core/gps.py) — a stack cannot choose its own source.
        elif inner not in ("band", "runtime", "source", "controller_python",
                           "gps_mode", "gps_fixed_args", "gps_args"):
            raise ManifestError(f"{cid}: unknown placeholder {tok!r}")
        return
    # `{asset}/...` — a packaged-data path (build steps and run commands both resolve it via
    # commands._asset_token, which validates each path segment). Allow it in literal tokens.
    # `{rid}` in a literal token is the instance's radio (commands._paths_subst; unresolved without one: refused).
    stripped = (instance_free.replace("{runtime}", "").replace("{source}", "").replace("{band}", "")
                   .replace("{controller_python}", "").replace("{asset}", "").replace("{rid}", ""))
    if "{" in stripped or "}" in stripped:
        raise ManifestError(f"{cid}: malformed command token {tok!r} (stray brace)")


_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}


def _validate_endpoint(cid: str, e) -> None:
    """Validate one endpoint declaration. A `ready=true` endpoint that gates start/stop
    must be LOCAL: a TCP readiness host must be loopback (never an arbitrary remote),
    and a Unix readiness path must be a contained runtime path unless explicitly marked
    `external=true` (external endpoints may be observed but never gate readiness)."""
    if e.kind == "tcp":
        # Use the ONE shared endpoint parser (also used by the runtime readiness probe).
        from .probes.endpoints import parse_endpoint
        try:
            host, _port, _fam = parse_endpoint(e.address)
        except ValueError:
            raise ManifestError(f"{cid}: malformed tcp endpoint address {e.address!r}") from None
        if e.ready and host not in _LOOPBACK_HOSTS:
            raise ManifestError(f"{cid}: a ready=true tcp endpoint must be loopback "
                                f"(got {host!r}) — readiness must not probe a remote host")
    elif e.kind == "unix":
        if not e.address:
            raise ManifestError(f"{cid}: unix endpoint requires an address")
        if e.ready and getattr(e, "external", False):
            raise ManifestError(f"{cid}: an external endpoint cannot be a ready=true "
                                "readiness/cessation gate")
    elif e.kind == "path":
        if not e.address:
            raise ManifestError(f"{cid}: path endpoint requires an address")
    else:
        raise ManifestError(f"{cid}: unknown endpoint kind {e.kind!r}")


def _validate_component(comp) -> None:
    cid = comp.id
    runnable = bool(comp.run_argv)
    if comp.readiness and comp.readiness not in _READINESS:
        raise ManifestError(f"{cid}: unknown readiness {comp.readiness!r} "
                            f"(allowed: {', '.join(sorted(_READINESS))})")
    if comp.interactive and comp.readiness != "manual":
        raise ManifestError(f"{cid}: interactive component must declare readiness=\"manual\"")
    if comp.units and not comp.run_argv and comp.readiness not in ("", "external-systemd"):
        raise ManifestError(f"{cid}: systemd-only component must use readiness=\"external-systemd\"")
    if runnable and not comp.readiness:
        raise ManifestError(f"{cid}: runnable component must declare a readiness policy")
    if comp.readiness == "endpoint" and not any(e.ready for e in comp.endpoints):
        raise ManifestError(f"{cid}: readiness=\"endpoint\" requires at least one "
                            f"endpoint marked ready = true")
    if not (0.0 <= comp.readiness_timeout <= 600.0):
        raise ManifestError(f"{cid}: readiness_timeout must be between 0 and 600 seconds "
                            f"(got {comp.readiness_timeout})")
    if not (0.0 <= comp.stop_timeout <= 600.0):
        raise ManifestError(f"{cid}: stop_timeout must be between 0 and 600 seconds "
                            f"(got {comp.stop_timeout})")
    if not (0.0 <= comp.stop_group_grace <= 600.0):
        raise ManifestError(f"{cid}: stop_group_grace must be between 0 and 600 seconds "
                            f"(got {comp.stop_group_grace})")
    for e in comp.endpoints:
        _validate_endpoint(cid, e)
    names = {p.name for p in comp.run_params}
    for tok in comp.run_argv:
        _check_token(cid, tok, names)
    for tok in comp.test_argv:
        _check_token(cid, tok, names)
    for step in comp.build_steps:
        for tok in step.get("argv", []):
            tok_str = str(tok)
            if tok_str.startswith("{pkgconfig:") and tok_str.endswith("}"):
                continue            # build-only placeholder (resolved via pkg-config)
            if tok_str == "{asset}" or tok_str.startswith("{asset}/"):
                # Build-only placeholder: a helper SHIPPED as lhpc package data, for steps whose
                # logic cannot live in an upstream checkout. Resolved (and path-validated) by
                # commands._asset_token; read-only by construction.
                continue
            _check_token(cid, tok_str, names)
        # Optional quiet-step preamble written into the step log at step start: a string with
        # only {runtime}/{source} placeholders. Validated EAGERLY (dry-run substitution) so a
        # typo'd placeholder fails at manifest load, not minutes into a build.
        # The producer half of the release lane's build-attribution contract: a step declaring
        # itself `attributable` says a failure there is this component's own build regression
        # (see the comment on the daemon's build step). A non-bool would be truthy and freeze a
        # stack's pins on a typo.
        if "attributable" in step and not isinstance(step["attributable"], bool):
            raise ManifestError(f"{cid}: build-step attributable must be true or false")
        if "announce" in step:
            ann = step["announce"]
            if not isinstance(ann, str) or not ann.strip():
                raise ManifestError(f"{cid}: build-step announce must be a non-empty string")
            try:
                commands._paths_subst(ann, "r", "s", "")
            except commands.CommandError as exc:
                raise ManifestError(f"{cid}: build-step announce: {exc}") from exc
    for step in comp.pre_steps:
        if step.get("kind") not in _PRE_KINDS:
            raise ManifestError(f"{cid}: invalid pre-step kind {step.get('kind')!r}")
    for step in comp.post_steps:
        if step.get("kind") not in _POST_KINDS:
            raise ManifestError(f"{cid}: invalid post-step kind {step.get('kind')!r}")
        if "on_exhausted" in step and (step["kind"] != "tcp_send" or step["on_exhausted"] != "warn"):
            raise ManifestError(f"{cid}: on_exhausted is a tcp_send field, and its one value is \"warn\"")
    for k, _v in comp.run_env:
        if not _ENV_NAME.fullmatch(k):
            raise ManifestError(f"{cid}: invalid environment variable name {k!r}")


def _validate_graph(stacks: tuple[Stack, ...]) -> None:
    """Whole-manifest integrity AFTER every stack/component parses: unique stack IDs,
    globally-unique component IDs, each `main` in its OWN stack, every dependency
    resolvable, no self-dependency or cycle (with cycle evidence), and valid declared
    bands. A structurally-broken manifest fails here, never at launch time."""
    from . import known_bands

    seen_stacks: set[str] = set()
    for s in stacks:
        if s.id in seen_stacks:
            raise ManifestError(f"duplicate stack id {s.id!r}")
        seen_stacks.add(s.id)

    comp_of: dict[str, object] = {}
    comp_stack: dict[str, str] = {}
    for s in stacks:
        for c in s.components:
            if c.id in comp_of:
                raise ManifestError(f"duplicate component id {c.id!r} (in stacks "
                                    f"{comp_stack[c.id]!r} and {s.id!r})")
            comp_of[c.id] = c
            comp_stack[c.id] = s.id

    for s in stacks:                                   # card_component names a component of the SAME stack
        own = {c.id for c in s.components}
        for c in s.components:
            for e in c.endpoints:
                if e.card_component and e.card_component not in own:
                    raise ManifestError(f"component {c.id!r} endpoint {e.address!r}: card_component "
                                        f"{e.card_component!r} is not a component of stack {s.id!r}")
    for s in stacks:                                   # main resolves to an OWN component
        if s.main and s.main not in {c.id for c in s.components}:
            raise ManifestError(f"stack {s.id!r} main {s.main!r} is not one of its "
                                f"components {sorted(c.id for c in s.components)}")

    for cid, c in comp_of.items():                     # dependencies resolvable, no self-dep
        _check_backend_keys(cid, c)
        for dep in c.depends_on + tuple(d for _b, deps in c.backend_depends for d in deps):
            if dep == cid:
                raise ManifestError(f"component {cid!r} depends on itself")
            if dep not in comp_of:
                raise ManifestError(f"component {cid!r} depends on unknown component {dep!r}")
        for dep in c.build_requires:                   # build deps: known SOURCE components
            if dep == cid:
                raise ManifestError(f"component {cid!r} build_requires itself")
            if dep not in comp_of:
                raise ManifestError(f"component {cid!r} build_requires unknown "
                                    f"component {dep!r}")
            if comp_of[dep].source is None:
                raise ManifestError(f"component {cid!r} build_requires {dep!r}, which "
                                    "declares no source checkout")

    WHITE, GRAY, BLACK = 0, 1, 2                        # cycle detection with evidence
    color = dict.fromkeys(comp_of, WHITE)

    def _visit(cid: str, path: list[str]) -> None:
        color[cid] = GRAY
        for dep in comp_of[cid].depends_on + tuple(d for _b, deps in comp_of[cid].backend_depends for d in deps):
            if color[dep] == GRAY:                     # dep is on the current stack -> cycle
                i = path.index(dep)
                raise ManifestError("dependency cycle: " + " -> ".join([*path[i:], dep]))
            if color[dep] == WHITE:
                _visit(dep, [*path, dep])
        color[cid] = BLACK

    for cid in comp_of:
        if color[cid] == WHITE:
            _visit(cid, [cid])

    for cid, c in comp_of.items():                     # declared bands are real bands
        for b in ([c.band] if c.band else []) + list(getattr(c, "bands", ()) or ()):
            if b and b not in known_bands.ALL:
                raise ManifestError(f"component {cid!r} declares unknown band {b!r} "
                                    f"(allowed: {', '.join(known_bands.ALL)})")

    # SHARED-SOURCE COHERENCE: every component consuming ONE checkout dir (same source.path)
    # must declare the IDENTICAL source spec — selector resolution, the ownership registry and
    # uninstall refcounting all key on the path, so disagreeing pins/remotes/branches/artifact
    # flags would make "the version of src/X" ambiguous. Fail at load, never at mutation time.
    by_path: dict[str, tuple] = {}
    for cid, c in comp_of.items():
        if not c.source or not c.source.path:
            continue
        ident = (c.source.artifact, c.source.pin_commit, c.source.pin_tag,
                 c.source.branch, c.source.dev_branch, c.source.remote)
        prev = by_path.get(c.source.path)
        if prev is None:
            by_path[c.source.path] = (cid, ident)
        elif prev[1] != ident:
            raise ManifestError(
                f"components {prev[0]!r} and {cid!r} share source path "
                f"{c.source.path!r} but declare different source specs "
                "(pin/tag/branch/dev_branch/remote/artifact must be identical)")

    # PROXY PAGE IDS: one proxied web page per component with a client http/https endpoint; a
    # stack's first page keeps the stack id, further ones are `<stack_id>-<component_id>`
    # (`model.web_pages`). Stack ids and component ids are each unique, but a DERIVED id can still
    # collide with a stack id (stack `foo-bar` — with OR without a web UI — vs stack `foo` +
    # component `bar`), and two ids that FOLD to one nginx identifier (`two-b` vs `two_b`, see
    # `webserver.nginx_token`) would hand one UI the other's access policy at apply time. So the
    # complete derived set is checked once, here — against every stack id and by nginx token —
    # never at proxy time.
    from .model import web_pages
    from .webserver import nginx_token  # imports only pki/config/paths: cycle-free
    seen_pages: dict[str, str] = {s.id: f"stack {s.id!r}" for s in stacks}
    tokens: dict[str, str] = {}
    for s in stacks:
        for page in web_pages(s):
            owner = f"{s.id}/{page.component_id}"
            if not page.primary:                        # a first page IS its stack id
                if page.page_id in seen_pages:
                    raise ManifestError(
                        f"proxy page id {page.page_id!r} is derived for {owner} but already "
                        f"names {seen_pages[page.page_id]} — rename one")
                seen_pages[page.page_id] = owner
            tok = nginx_token(page.page_id)
            if tokens.get(tok, page.page_id) != page.page_id:
                raise ManifestError(
                    f"proxy page ids {tokens[tok]!r} and {page.page_id!r} both fold to the nginx "
                    f"identifier {tok!r} — rename one before both can be proxied")
            tokens[tok] = page.page_id


_BINARY_KEYS = frozenset({"index_url", "covers", "publish_roots", "proof_paths",
                          "clone_required", "probes"})


def _parse_binary(raw, stack_id: str, components: tuple[Component, ...]) -> BinarySpec:
    """STRICT `[stack.binary]` parse. The declaration is a security surface (it decides what
    an artifact may replace and where downloads come from), so every field is allow-listed
    and validated; a covered component must keep a pinned git source (the components-map
    pin comparison dies silently otherwise)."""
    if not isinstance(raw, dict):
        raise ManifestError(f"[{stack_id}.binary] must be a table")
    unknown = set(raw) - _BINARY_KEYS
    if unknown:
        raise ManifestError(f"[{stack_id}.binary]: unknown key(s) {sorted(unknown)}")
    url = raw.get("index_url")
    if not isinstance(url, str) or not url.startswith("https://"):
        raise ManifestError(f"[{stack_id}.binary].index_url must be an https:// URL")

    def _str_tuple(key, required):
        v = raw.get(key, [])
        if not isinstance(v, list) or not all(isinstance(x, str) and x for x in v):
            raise ManifestError(f"[{stack_id}.binary].{key} must be a list of strings")
        if required and not v:
            raise ManifestError(f"[{stack_id}.binary].{key} must be non-empty")
        return tuple(v)

    covers = _str_tuple("covers", required=True)
    roots = _str_tuple("publish_roots", required=True)
    proofs = _str_tuple("proof_paths", required=True)
    clone_req = _str_tuple("clone_required", required=False)
    by_id = {c.id: c for c in components}
    for cid in covers:
        c = by_id.get(cid)
        if c is None:
            raise ManifestError(f"[{stack_id}.binary].covers: unknown component {cid!r}")
        if c.source is None or not c.source.pin_commit:
            raise ManifestError(
                f"[{stack_id}.binary].covers: component {cid!r} has no pinned source (pin_commit needed)")
    for cid in clone_req:
        if cid not in covers:
            raise ManifestError(
                f"[{stack_id}.binary].clone_required: {cid!r} must also be in covers")
    for p in (*roots, *proofs):
        if not validators.safe_rel(p):
            raise ManifestError(f"[{stack_id}.binary]: unsafe path {p!r}")
    for p in proofs:
        if not any(p == r or p.startswith(r + "/") for r in roots):
            raise ManifestError(
                f"[{stack_id}.binary].proof_paths: {p!r} not under any publish root")
    probes_raw = raw.get("probes", [])
    if not isinstance(probes_raw, list):
        raise ManifestError(f"[{stack_id}.binary].probes must be a list of argv lists")
    probes = []
    for pr in probes_raw:
        if (not isinstance(pr, list) or not pr
                or not all(isinstance(x, str) and x for x in pr)):
            raise ManifestError(f"[{stack_id}.binary].probes: invalid argv {pr!r}")
        if not validators.safe_rel(pr[0]):
            raise ManifestError(f"[{stack_id}.binary].probes: unsafe binary path {pr[0]!r}")
        probes.append(tuple(pr))
    return BinarySpec(index_url=url, covers=covers, publish_roots=roots,
                      proof_paths=proofs, clone_required=clone_req,
                      probes=tuple(probes))


_PIN_TOKEN = re.compile(r"\A\{pin:([^{}\s]+)\}\Z")


def _resolve_pin_tokens(data: dict) -> None:
    """Replace `{pin:<source path>}` build-step argv tokens by that source's `pin_commit`.

    A build that fetches a repository by ref (the MeshCom QEMU build's `setup.sh --ref …`)
    must fetch THE PIN, never a literal commit written next to it: a literal stays behind when the pin
    moves, and the published artifact is then labelled with a commit it does not contain. Resolved here, at
    parse time, the step follows the pin wherever the pin goes (the release bot moves pins by
    editing `pin_commit` lines only), and the pin-literal guard in `tests/repo` refuses a
    literal in its place. An unknown path is a manifest error, not a silent literal.

    MUTATES `data` in place (the tokens become the pin) — every caller parses a mapping it just
    loaded; a second parse of the same mapping is a no-op."""
    pins: dict[str, str] = {}
    for st in data.get("stack", []):
        for c in st.get("component", []):
            src = c.get("source") or {}
            if src.get("path") and src.get("pin_commit"):
                pins[str(src["path"])] = str(src["pin_commit"])
    for st in data.get("stack", []):
        for c in st.get("component", []):
            for step in c.get("build_steps", []):
                argv = step.get("argv") if isinstance(step, dict) else None
                if not isinstance(argv, list):
                    continue
                for i, tok in enumerate(argv):
                    m = _PIN_TOKEN.match(str(tok))
                    if m is None:
                        continue
                    pin = pins.get(m.group(1))
                    if not pin:
                        raise ManifestError(
                            f"component {c.get('id', '?')!r} build step references "
                            f"{{pin:{m.group(1)}}} but no component pins a source at "
                            f"{m.group(1)!r}")
                    argv[i] = pin


# How a stack reaches its radio: through the LoRaHAM daemon (any radio), or by driving it itself over SPI (an SPI radio
# only: instances.radio_refusal).
RADIO_ACCESS = ("daemon", "spi")


def parse_manifest(data: dict) -> tuple[Stack, ...]:
    """Parse an already-loaded TOML mapping (kept separate for testing). Validates
    each component's structured lifecycle spec AND the whole dependency graph — an
    invalid manifest fails here rather than launching a misconfigured process."""
    stacks: list[Stack] = []
    _resolve_pin_tokens(data)
    for stack_raw in data.get("stack", []):
        components = tuple(
            _parse_component(c) for c in stack_raw.get("component", [])
        )
        for comp in components:
            _validate_component(comp)
        lic = stack_raw.get("license", "")                         # the card's licence mark
        if lic not in ("", "ham", "free"):
            raise ManifestError(f"[{stack_raw.get('id', '?')}]: license must be \"ham\" or \"free\", got {lic!r}")
        access = stack_raw.get("radio_access", "daemon")
        if access not in RADIO_ACCESS:
            raise ManifestError(f"[{stack_raw.get('id', '?')}]: radio_access must be one of {RADIO_ACCESS}, got {access!r}")
        binary = None
        if "binary" in stack_raw:
            binary = _parse_binary(stack_raw["binary"], stack_raw["id"], components)
        stacks.append(
            Stack(
                id=stack_raw["id"],
                name=stack_raw.get("name", stack_raw["id"]),
                summary=stack_raw.get("summary", ""),
                components=components,
                main=stack_raw.get("main", ""),
                binary=binary,
                radio_access=access,
                license=lic,
                lane_note=str(stack_raw.get("lane_note", "") or ""),
            )
        )
    result = tuple(stacks)
    _validate_graph(result)
    return result


# ---- controller identity (LHPC's OWN checkout; a dedicated non-stack entity) --------------

CONTROLLER_KEYS = frozenset({"id", "display_name", "source_path", "branch", "remote"})
CONTROLLER_SOURCE_PATH = "src/loraham-pi-control"
CONTROLLER_BRANCH = "main"


def parse_controller(data: dict, known_ids: set[str] | None = None) -> ControllerSpec | None:
    """Parse the SINGLE top-level `[controller]` table into a `ControllerSpec`, or None if
    absent. STRICT: an EXACT allow-list (any unknown key OR nested sub-table -> typed
    error), a FIXED `source_path`/`branch`, and no id collision with any stack/component.
    This is a dedicated identity — it is NEVER fed through stack/source machinery."""
    raw = data.get("controller")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ManifestError("[controller] must be a single table")
    # An `[[controller]]` array-of-tables decodes as a list; a nested `[controller.x]`
    # decodes as a dict value under a key not in the allow-list -> both rejected below.
    unknown = set(raw) - CONTROLLER_KEYS
    if unknown:
        raise ManifestError(
            f"[controller]: unknown key(s) {sorted(unknown)} — allowed only "
            f"{sorted(CONTROLLER_KEYS)}")
    for key in CONTROLLER_KEYS:
        val = raw.get(key)
        if not isinstance(val, str) or not val.strip():
            raise ManifestError(f"[controller].{key} must be a non-empty string")
    if raw["source_path"] != CONTROLLER_SOURCE_PATH:
        raise ManifestError(
            f'[controller].source_path must be exactly "{CONTROLLER_SOURCE_PATH}"')
    if raw["branch"] != CONTROLLER_BRANCH:
        raise ManifestError(f'[controller].branch must be exactly "{CONTROLLER_BRANCH}"')
    if known_ids and raw["id"] in known_ids:
        raise ManifestError(
            f"[controller].id {raw['id']!r} collides with a stack/component id")
    return ControllerSpec(id=raw["id"], display_name=raw["display_name"],
                          source_path=raw["source_path"], branch=raw["branch"],
                          remote=raw["remote"])


def load_controller(path: Path | None = None) -> ControllerSpec | None:
    """Load the manifest and return its `ControllerSpec` (or None). Validates the id does
    not collide with any stack/component id. Controller state travels ONLY through this separate accessor."""
    _stacks, controller = _load_stacks_and_controller(path)
    return controller


_SHELL_OPS = ("&&", "||", "|", ";", "$(", "`", ">", "<", "${", "&")
_SHELL_WORDS = {"cd", "env", "export", "exec", "sleep", "mkdir", "chmod", "ln", "rm", "set"}


def _is_simple(cmd: str) -> bool:
    """True if a manifest command is a plain `prog arg arg` line with no shell
    syntax — safe to tokenize on whitespace into a structured argv at parse time.
    Shell control WORDS (cd/env/…) are matched as whole tokens, not substrings, so
    `meshtasticd` (which contains 'cd') is not misclassified."""
    if not cmd or any(op in cmd for op in _SHELL_OPS):
        return False
    return not any(t in _SHELL_WORDS for t in cmd.split())


def _tok(t: str) -> str:
    """Map a `{name}` placeholder to its structured token form."""
    if (t.startswith("{") and t.endswith("}") and t.count("{") == 1 and "/" not in t
            and commands.TEMPLATE.subst(t) == t):           # an instance token ({port:…}) stays as written
        name = t[1:-1]
        if name == "callsign":
            return "{operator:" + name + "}"
        if name in ("runtime", "source", "band") or name.startswith("daemon:"):
            return t
        return "{param:" + name + "}"
    return t


def _derive_structured(raw: dict) -> None:
    """Fill the structured run/build/test fields from the `run`/`build`/`test` shorthand — the
    authoring form for a plain `prog arg arg` command. Shell syntax has no shorthand and no
    shell fallback: it is written as explicit run_argv/build_steps/test_argv, and a shorthand
    that needs a shell is refused at parse time."""
    for key, field in (("run", "run_argv"), ("build", "build_steps"), ("test", "test_argv")):
        cmd = raw.get(key, "")
        if not cmd or raw.get(field):
            continue
        if not _is_simple(cmd):
            raise ManifestError(f"component {raw.get('id', '?')!r}: `{key}` shorthand uses shell "
                                f"syntax — write `{field}` explicitly")
        if key == "run":
            raw["run_argv"] = [_tok(t) for t in cmd.split()]
            raw.setdefault("run_cwd", "{source}")
        elif key == "build":
            raw["build_steps"] = [{"argv": cmd.split()}]
        else:
            raw["test_argv"] = cmd.split()


_PATCH_SCRIPT = "/openhop-apply-patch.sh"


def _with_patches(source, build_steps):
    """Record on the SourceSpec the LHPC-shipped patch files a build step applies to the
    checkout (`openhop-apply-patch.sh <source> {asset}/patches/<x>.patch`), so status and the
    update's overwrite gate can tell LHPC's own modifications from an operator's."""
    if source is None:
        return None
    pats = tuple(str(t) for st in build_steps for argv in [st.get("argv", [])]
                 if any(str(a).endswith(_PATCH_SCRIPT) for a in argv)
                 for t in argv if str(t).startswith("{asset}/patches/"))
    return dataclasses.replace(source, patches=pats) if pats else source


# A build input NAME is an identifier and a VALUE is a printable one-line scalar: both end up
# verbatim in the build-input sidecar, which is compared byte-for-byte, so a newline or a stray
# control character there would make a record that can never match what `is_built` recomputes.
_BUILD_INPUT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\Z")
_BUILD_INPUT_VALUE = re.compile(r"[!-~][ -~]*\Z")


def _step_command(step: dict) -> str:
    """The program a build step RUNS: argv[0]'s file name, or the script's when the step is
    launched through `bash <script>` — the only wrapper shape the recipes use. Nothing more
    general: the two consumers below are a pip install and one shipped fetch script."""
    argv = [str(t) for t in step.get("argv", [])]
    if not argv:
        return ""
    if Path(argv[0]).name in ("bash", "sh") and len(argv) > 1:
        return Path(argv[1]).name
    return Path(argv[0]).name


def _parse_build_inputs(raw: dict) -> tuple[tuple[str, str], ...]:
    """`build_inputs = [{ name, value, command, token }]` — the non-source inputs recorded
    in a sidecar beside the built artifact (`service_build.build_inputs_path`). Declaring one
    without a `build_marker` is a manifest error rather than a silent no-op: without a marker
    the sidecar is neither written by a build nor compared by `is_built`.

    `command` names the build step that CONSUMES the value (`"pip"`, `"meshtastic-web-assets.sh"`
    — see `_step_command`), and `token` is the argv token the value fills, with `{value}` where
    the value goes (`"meshtastic=={value}"` for a pip pin, the bare `"{value}"` for a version
    passed as a token of its own). Only `{value}` is substituted, so a token may carry LHPC's
    own `{runtime}`/`{source}` placeholders verbatim.

    The rendered string must be an argv token of the steps running that command, and every other
    token there with the same name part (the text before `{value}`) must equal it; a bare
    `"{value}"` must be exactly one token."""
    items = raw.get("build_inputs", [])
    if not items:
        return ()
    cid = raw.get("id", "?")
    if not raw.get("build_marker"):
        raise ManifestError(f"component {cid!r} declares build_inputs without a build_marker")
    steps = raw.get("build_steps", [])
    out, seen = [], set()
    for entry in items:
        if not isinstance(entry, dict):
            raise ManifestError(f"component {cid!r} build_inputs entry must be a table")
        name, value = str(entry.get("name", "")), str(entry.get("value", ""))
        command, token = str(entry.get("command", "")), str(entry.get("token", ""))
        if not _BUILD_INPUT_NAME.match(name):
            raise ManifestError(f"component {cid!r} build_input name {name!r} is not an identifier")
        if not _BUILD_INPUT_VALUE.match(value):
            raise ManifestError(
                f"component {cid!r} build_input {name!r} value {value!r} must be a printable "
                f"single line")
        if name in seen:
            raise ManifestError(f"component {cid!r} declares build_input {name!r} twice")
        seen.add(name)
        # THE anti-drift rule. A build input mirrors a literal in a build step, and two copies
        # of one version can disagree: the sidecar would then record a value the build never
        # used, and `is_built` would answer about the wrong thing. So the recorded value is
        # bound to the token of the step that actually consumes it — the CONSUMER is selected
        # first, and only then is the token compared.
        #
        # A token match alone does not select the consumer: a decoy elsewhere in the recipe (a
        # `printf` of the same pin, another tool's argument) can carry the same full token, and a
        # bare `"{value}"` matches any unrelated bare version.
        if not command or "{value}" not in token:
            raise ManifestError(
                f"component {cid!r} build_input {name!r} must name the build step that consumes "
                f"it and the argv token it fills, e.g. command = \"pip\", token = "
                f"\"meshtastic=={{value}}\" — got command={command!r}, token={token!r}")
        # A pinned requirement may appear in more than one step running that command (Sideband
        # installs sbapp, then force-reinstalls the same pin): every copy of it there must then
        # carry the recorded value, so no copy can disagree. A bare `"{value}"` has no name to
        # find its copies by, so it stays exactly one token.
        want = token.replace("{value}", value)
        prefix = token.split("{value}")[0]
        tokens = [str(t) for st in steps if _step_command(st) == command for t in st.get("argv", [])]
        n = tokens.count(want)
        copies = {t for t in tokens if prefix and t.startswith(prefix)}
        if n == 0 or (not prefix and n != 1) or copies - {want}:
            raise ManifestError(
                f"component {cid!r} build_input {name!r} = {value!r}: {want!r} must be an argv token of "
                f"a build step running {command!r}, and every {prefix or want!r} token there must be "
                f"it (found {n}; other copies: {sorted(copies - {want})})")
        out.append((name, value))
    return tuple(out)


def _asset_inputs(raw: dict) -> tuple[str, ...]:
    """The packaged assets a component's build steps consume (`{asset}/<rel>` argv tokens), as
    the sorted relative paths — implicit build inputs, see `Component.asset_inputs`. Consuming an
    asset in a build step without a `build_marker` is a manifest error, for the same reason a
    declared `build_input` without one is: without a marker the sidecar is neither written nor
    compared, so a changed asset would not read NOT built."""
    rels = sorted({str(t)[len("{asset}"):].lstrip("/")
                   for st in raw.get("build_steps", []) for t in st.get("argv", [])
                   if str(t).startswith("{asset}/")})
    if rels and not raw.get("build_marker"):
        raise ManifestError(
            f"component {raw.get('id', '?')!r} consumes packaged assets in a build step "
            f"({', '.join(rels)}) without a build_marker: a changed asset would never show as NOT built")
    return tuple(rels)


def _check_backend_keys(cid: str, c: Component) -> None:
    """A `backend` key on a claim, a requirement, `backend_depends`, `backend_marker`, a config param's `from_backend` /
    `only_backend` or the `backend` param's `spi_radio_default` names a value of the component's own `backend` enum
    param (instances.for_backend reads it per instance), its `spi_chips` known radio chips; never on a `gui` / `absent_file` requirement, whose readers
    take the manifest as declared. `backend_marker` comes with a relative `marker_path` and a `marker_note`
    (instances.marker_ok, marker_refusal)."""
    keyed = ({r.backend for r in c.resources if r.backend} | {q.backend for q in c.requires if q.backend}
             | {b for b, _deps in c.backend_depends}
             | {b for p in (c.config_file.params if c.config_file else ()) for b, _v in p.from_backend}
             | {p.only_backend for p in (c.config_file.params if c.config_file else ()) if p.only_backend}
             | {b for b, _needle in c.backend_marker})
    spi_default = {p.name: p.spi_radio_default for p in c.run_params if p.spi_radio_default}
    if any(name != "backend" for name in spi_default):
        raise ManifestError(f"component {cid!r}: spi_radio_default is a key of the `backend` param only")
    for p in c.run_params:
        if p.spi_chips and (p.name != "backend" or p.kind != "enum" or "spi" not in p.choices or set(p.spi_chips) - set(CHIPS)):
            raise ManifestError(f"component {cid!r}: spi_chips is a key of a `backend` enum param with the choice `spi`, "
                                f"each one of {', '.join(CHIPS)}")
    if any(q.needs_if and (q.needs_if not in TRANSPORTS or not q.backend) for q in c.requires):
        raise ManifestError(f"component {cid!r}: needs_if is one of {TRANSPORTS}, on a requirement with a `backend` key")
    if not (bool(c.backend_marker) == bool(c.marker_path) == bool(c.marker_note)):
        raise ManifestError(f"component {cid!r}: backend_marker, marker_path and marker_note come together")
    if c.marker_path and (c.marker_path.startswith(("/", "{")) or ".." in c.marker_path.split("/")):
        raise ManifestError(f"component {cid!r}: marker_path must be runtime-root relative, got {c.marker_path!r}")
    if not keyed and not spi_default:
        return
    prm = next((p for p in c.run_params if p.name == "backend"), None)
    if prm is None or prm.kind != "enum":
        raise ManifestError(f"component {cid!r} keys entries by backend but declares no `backend` enum param")
    keyed |= set(spi_default.values())
    if keyed - set(prm.choices):
        raise ManifestError(f"component {cid!r}: backend {sorted(keyed - set(prm.choices))} is not one of "
                            f"its `backend` choices {list(prm.choices)}")
    if any(q.backend and (q.gui or q.absent_file) for q in c.requires):
        raise ManifestError(f"component {cid!r}: a `gui` or `absent_file` requirement takes no backend key")


def _parse_component(raw: dict) -> Component:
    _derive_structured(raw)
    return Component(
        id=raw["id"],
        name=raw.get("name", raw["id"]),
        kind=ComponentKind(raw.get("kind", "service")),
        purpose=raw.get("purpose", ""),
        band=str(raw.get("band", "")),
        tx_capable=raw.get("tx_capable", False),
        resources=tuple(r for r in map(_parse_resource, raw.get("resource", []))
                        if r.claims_if in ("", LOADED_TRANSPORT)),
        units=tuple(_parse_unit(u) for u in raw.get("unit", [])),
        process=_parse_process(raw.get("process")),
        endpoints=tuple(_parse_endpoint(e) for e in raw.get("endpoint", [])),
        depends_on=tuple(raw.get("depends_on", [])),
        backend_depends=tuple((str(b), tuple(str(d) for d in deps))
                              for b, deps in (raw.get("backend_depends", {}) or {}).items()),
        backend_marker=tuple((str(b), str(n)) for b, n in (raw.get("backend_marker", {}) or {}).items()),
        marker_path=str(raw.get("marker_path", "") or ""),
        marker_note=str(raw.get("marker_note", "") or ""),
        build_requires=tuple(raw.get("build_requires", [])),
        venv_packages=_parse_venv_packages(raw.get("venv_packages"), raw.get("id", "?")),
        build_inputs=_parse_build_inputs(raw),
        asset_inputs=_asset_inputs(raw),
        keep_at_pin=bool(raw.get("keep_at_pin", False)),
        source=_with_patches(_parse_source(raw.get("source")), raw.get("build_steps", [])),
        log_paths=tuple(raw.get("log_paths", [])),
        start_order=raw.get("start_order"),
        note=raw.get("note", ""),
        start_note=raw.get("start_note", ""),
        build_root=raw.get("build_root", ""),
        state_root=_state_root(raw),
        secret_files=_secret_files(raw),
        release_repo=raw.get("release_repo", ""),
        ui_user=raw.get("ui_user", ""),
        ui_password_file=_template_value(raw.get("ui_password_file", ""))[0],
        ui_password_file_template=_template_value(raw.get("ui_password_file", ""))[1],
        ui_password_note=str(raw.get("ui_password_note", "") or ""),
        run_argv=tuple(str(t) for t in raw.get("run_argv", [])),
        run_cwd=raw.get("run_cwd", ""),
        run_env=tuple((str(k), str(v)) for k, v in raw.get("run_env", {}).items()),
        pre_steps=tuple(dict(s) for s in raw.get("pre_steps", [])),
        post_steps=tuple(dict(s) for s in raw.get("post_steps", [])),
        build_steps=tuple(dict(s) for s in raw.get("build_steps", [])),
        test_argv=tuple(str(t) for t in raw.get("test_argv", [])),
        test_requires_running=bool(raw.get("test_requires_running", False)),
        readiness=raw.get("readiness", ""),
        readiness_timeout=float(raw.get("readiness_timeout", 0.0) or 0.0),
        stop_timeout=float(raw.get("stop_timeout", 0.0) or 0.0),
        stop_group_grace=float(raw.get("stop_group_grace", 0.0) or 0.0),
        bin=raw.get("bin", ""),
        build_timeout=float(raw.get("build_timeout", 0.0) or 0.0),
        test_timeout=float(raw.get("test_timeout", 0.0) or 0.0),
        build_marker=raw.get("build_marker", ""),
        kernel_cs_since=raw.get("kernel_cs_since", ""),
        requires=tuple(
            Requirement(cmd=r.get("cmd", ""), install=r.get("install", ""),
                        check_file=r.get("check_file", ""), note=r.get("note", ""),
                        groups=tuple(r.get("groups", [])),
                        absent_file=r.get("absent_file", ""),
                        provisioned=bool(r.get("provisioned", False)),
                        module=_require_module(r.get("module", ""), raw.get("id", "?")),
                        gui=bool(r.get("gui", False)),
                        gps=bool(r.get("gps", False)),
                        backend=str(r.get("backend", "") or ""), needs_if=str(r.get("needs_if", "") or ""),
                        sources=_require_sources(r.get("sources", ()), raw.get("id", "?")))
            for r in raw.get("require", [])
        ),
        optional=raw.get("optional", False),
        autostart_default=raw.get("autostart_default", False),
        gui_optional=raw.get("gui_optional", False),
        test_fixture=raw.get("test_fixture", False),
        reads_position=raw.get("reads_position", False),
        run_params=tuple(_parse_param(p, raw.get("id", "?"))
                         for p in raw.get("param", [])),
        requires_daemon_tx=raw.get("requires_daemon_tx", ""),
        interactive=raw.get("interactive", False),
        bands=tuple(str(b) for b in raw.get("bands", [])),
        config_file=_parse_file_config(raw.get("config_file")),
        show_config_link=raw.get("show_config_link"),
        show_log_link=raw.get("show_log_link"),
    )


_PARAM_KEYS = frozenset((
    "name", "kind", "choices", "default", "flag", "label",
    "min", "max", "advanced", "arg", "apply_mode", "band_defaults",
    "validator", "group", "card_ident", "spi_radio_default", "spi_chips",
))


def _parse_param(p: dict, cid: str) -> RunParam:
    # FAIL CLOSED on stray keys: a bare key placed AFTER a [[…param]] table binds to that
    # table in TOML, so a misplaced component scalar (note, test, …) would otherwise be
    # silently swallowed here.
    stray = set(p) - _PARAM_KEYS
    if stray:
        raise ManifestError(
            f"{cid}: param {p.get('name', '?')!r} has unknown key(s) "
            f"{sorted(stray)} — a component-level key placed after a [[…param]] table "
            f"binds to that table; move it above the param tables.")
    default, default_t = _template_value(p.get("default", ""))
    return RunParam(
        name=p["name"], kind=p.get("kind", "enum"),
        choices=tuple(str(c) for c in p.get("choices", [])),
        default=default, default_template=default_t,
        flag=p.get("flag", ""), label=p.get("label", ""),
        min=p.get("min"), max=p.get("max"),
        advanced=p.get("advanced", False),
        arg=p.get("arg", ""), apply_mode=p.get("apply_mode", "restart"),
        band_defaults=tuple((str(k), str(v))
                            for k, v in p.get("band_defaults", {}).items()),
        validator=p.get("validator", ""),
        group=p.get("group", ""),
        card_ident=_card_ident(p, cid),
        spi_radio_default=str(p.get("spi_radio_default", "") or ""),
        spi_chips=tuple(p.get("spi_chips", ())),
    )


def _card_ident(p: dict, cid: str) -> int:
    """A param shown in the Home card's Running on line: a positive int (its order), else absent (0)."""
    v = p.get("card_ident", 0)
    if isinstance(v, bool) or not isinstance(v, int) or v < 0:
        raise ManifestError(f"{cid}: param {p.get('name', '?')!r}: card_ident must be a positive int, got {v!r}")
    return v


# A claim's `claims_if` transports. A "usb" claim is dropped at load (no component makes one); per radio, a
# start drops a claim whose transport is not the radio's (instances.on_radio).
TRANSPORTS = ("spi", "usb")
LOADED_TRANSPORT = "spi"


def _template_value(text: str) -> tuple[str, str]:
    """(the template value, the template or "") of a manifest value that may carry instance tokens: a manifest-level
    reader takes the template value (the bases, no `<rid>/`); an instance renders the template (Instance.subst)."""
    v = commands.TEMPLATE.subst(str(text))
    return v, ("" if v == str(text) else str(text))


def _parse_resource(raw: dict) -> ResourceClaim:
    claims_if = raw.get("claims_if")
    if claims_if is not None and claims_if not in TRANSPORTS:
        raise ManifestError(f"resource {raw.get('key')!r}: claims_if must be one of {TRANSPORTS}, "
                            f"got {claims_if!r}")
    key, key_t = _template_value(raw["key"])
    return ResourceClaim(
        key=key, key_template=key_t,
        kind=ResourceKind(raw["kind"]),
        mode=ResourceMode(raw.get("mode", "exclusive")),
        requirement=raw.get("requirement", ""),
        note=raw.get("note", ""),
        advisory=bool(raw.get("advisory", False)),
        claims_if=claims_if or "",
        backend=str(raw.get("backend", "") or ""),
    )


def _parse_unit(raw: dict) -> UnitRef:
    return UnitRef(name=raw["name"], scope=SystemdScope(raw.get("scope", "system")))


def _parse_process(raw: dict | None) -> ProcessSpec | None:
    if not raw:
        return None
    inst = raw.get("instance_arg", [])
    if inst != [] and not (isinstance(inst, list) and len(inst) == 2      # only [] (or absent) is "none"
                     and all(isinstance(t, str) and t for t in inst)):
        raise ManifestError(f"process.instance_arg must be [<option>, <value>], got {inst!r}")
    entry = raw.get("entry", "")
    if not isinstance(entry, str):
        raise ManifestError(f"process.entry must be a string, got {entry!r}")
    exec_path = raw.get("exec_path", "")
    if exec_path != "" and not (isinstance(exec_path, str)
                                and (exec_path == "{controller_python}" or exec_path.startswith("{source}/"))):
        raise ManifestError(f'process.exec_path must be "{{controller_python}}" or "{{source}}/…", got {exec_path!r}')
    return ProcessSpec(
        exec_name=raw["exec_name"],
        all_args=tuple(raw.get("all_args", [])),
        any_args=tuple(raw.get("any_args", [])),
        instance_arg=tuple(inst),
        entry=entry,
        exec_path=exec_path,
    )


def _parse_endpoint(raw: dict) -> EndpointSpec:
    address, address_t = _template_value(raw["address"])
    return EndpointSpec(
        kind=raw["kind"],
        address=address, address_template=address_t,
        role=raw.get("role", "listener"),
        readiness=raw.get("readiness", "none"),
        ready=raw.get("ready", False),
        external=raw.get("external", False),
        description=raw.get("description", ""),
        client=raw.get("client", False),
        scheme=raw.get("scheme", ""),
        firewall=_parse_firewall_meta(raw.get("firewall")),
        proxy_deny_paths=_parse_proxy_deny_paths(raw.get("proxy_deny_paths")),
        proxy_deny_notice=_proxy_flag(raw, "proxy_deny_notice"),
        proxy_isolated=_proxy_flag(raw, "proxy_isolated"),
        proxy_start_page=_proxy_flag(raw, "proxy_start_page"),
        proxy_own_page=_proxy_flag(raw, "proxy_own_page"),
        proxy_name=str(raw.get("proxy_name", "")),
        card_component=str(raw.get("card_component", "")),
    )


# A conservative safe-path charset so an entry can only ever be a literal nginx
# `location = <path>`: letters, digits and the URL-path punctuation `-._~/`. This rejects
# braces, semicolons, whitespace and control characters that would otherwise be interpolated
# verbatim into the generated nginx directive (manifest-authored input, but the validator's
# stated contract must actually hold).
_DENY_PATH_RE = re.compile(r"\A/[A-Za-z0-9\-._~/]*\Z")


# A Python distribution name (PEP 508): letters and digits, with `.`, `_` or `-` inside.
_DIST_NAME_RE = re.compile(r"\A[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?\Z")


def _parse_venv_packages(raw, cid: str) -> tuple:
    """Distributions whose installed version `lhpc status --versions` reads from the component's
    venv. Checked here, so a bare string (`"rns"`, which would read as r, n, s) or a non-string
    fails at load, not later in `status`."""
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(isinstance(x, str) and _DIST_NAME_RE.match(x) for x in raw):
        raise ManifestError(f"component {cid!r} venv_packages must be a list of Python "
                            f"distribution names, got {raw!r}")
    return tuple(raw)


def _proxy_flag(raw: dict, name: str) -> bool:
    value = raw.get(name, False)
    if not isinstance(value, bool):
        raise ManifestError(f"{name} must be true or false")
    return value


def _parse_proxy_deny_paths(raw) -> tuple:
    """Exact request paths a web-UI proxy must refuse. Each must be an absolute path, rendered as a spelling-tolerant nginx `location ~` block (`webserver.deny_location_regex`, 404) — only `[A-Za-z0-9-._~/]`, leading '/'."""
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
        raise ValueError("proxy_deny_paths must be a list of strings")
    for x in raw:
        if not _DENY_PATH_RE.match(x):
            raise ValueError(
                f"proxy_deny_paths entry is not a safe absolute path "
                f"([A-Za-z0-9-._~/], leading '/'): {x!r}")
    return tuple(raw)


_FIREWALL_KEYS = {"port_param", "bind_param", "allow_param", "auth", "deny"}
_FIREWALL_AUTH = ("none", "password", "mtls", "token")


def _parse_firewall_meta(raw) -> FirewallMeta | None:
    """FAIL-CLOSED firewall metadata: unknown keys are a load error (the stray-key policy —
    a typo must never silently weaken firewall semantics), auth is enumerated, deny is a
    real boolean."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ManifestError("endpoint firewall metadata must be a table")
    unknown = set(raw) - _FIREWALL_KEYS
    if unknown:
        raise ManifestError(f"endpoint firewall metadata: unknown key(s) {sorted(unknown)}")
    auth = raw.get("auth", "none")
    if auth not in _FIREWALL_AUTH:
        raise ManifestError(f"endpoint firewall metadata: auth must be one of {_FIREWALL_AUTH}")
    deny = raw.get("deny", False)
    if not isinstance(deny, bool):
        raise ManifestError("endpoint firewall metadata: deny must be a boolean")
    return FirewallMeta(port_param=str(raw.get("port_param", "")),
                        bind_param=str(raw.get("bind_param", "")),
                        allow_param=str(raw.get("allow_param", "")),
                        auth=auth, deny=deny)


def _parse_source(raw: dict | None) -> SourceSpec | None:
    if not raw:
        return None
    if "strategy" in raw:
        # There is no per-source strategy: every managed source is a clone under the runtime
        # root. Refuse rather than accept a key that would silently mean nothing.
        raise ManifestError("source.strategy is not a manifest field — every managed source is "
                            "a clone under the runtime root; remove it")
    if not isinstance(raw.get("dev_branch", ""), str):
        raise ManifestError("source.dev_branch must be a string (the branch the dev selector follows)")
    return SourceSpec(
        path=raw.get("path", ""),
        pin_commit=raw.get("pin_commit", ""),
        pin_tag=raw.get("pin_tag", ""),
        remote=raw.get("remote", ""),
        branch=raw.get("branch", ""),
        dev_branch=raw.get("dev_branch", ""),
        local_dir=raw.get("local_dir", ""),
        artifact=bool(raw.get("artifact", False)),
    )
