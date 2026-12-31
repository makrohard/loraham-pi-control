"""Core data model shared by every adapter: stacks, components, resource claims, probe targets and observed status."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class ComponentKind(str, Enum):
    """How a component relates to the controller."""

    SERVICE = "service"          # long-running background process (systemd or manual)
    ONESHOT = "oneshot"          # CLI / build step / flash — run on demand, not "up/down"
    LIBRARY = "library"          # build-time dependency, never a running process
    FIRMWARE = "firmware"        # flashed to a device, not executed on the Pi


class RunState(str, Enum):
    """Observed runtime state of a component (read-only assessment)."""

    RUNNING = "running"          # process present and expected endpoints healthy
    DEGRADED = "degraded"        # running but an expected endpoint/readiness is missing
    STOPPED = "stopped"          # not running
    FAILED = "failed"            # systemd reports the unit failed
    UNKNOWN = "unknown"          # probe unavailable / permission denied / timeout
    NOT_APPLICABLE = "not-applicable"   # library/firmware — no continuous run state
    NOT_INSTALLED = "not-installed"     # source/runtime artifact absent


UP_STATES = (RunState.RUNNING, RunState.DEGRADED)   # "is it up": a component that runs, healthy or not


class SourceState(str, Enum):
    """State of a component's local source checkout vs its pinned commit."""

    MATCH = "match"              # present, HEAD == pinned commit, clean
    DIFFERS = "differs"          # present, HEAD != pinned commit
    DIRTY = "dirty"              # present but the worktree has local modifications
    NOT_A_REPO = "not-a-repo"    # path exists but is not a git repo
    MISSING = "missing"          # configured source path does not exist
    NOT_APPLICABLE = "not-applicable"   # component declares no source
    UNKNOWN = "unknown"          # probe failed
    BINARY = "binary"            # provided by a verified prebuilt artifact (binary channel):
                                 # there is no git checkout to compare, and none is expected


class TxState(str, Enum):
    """Whether a component is currently able to transmit (RF)."""

    DISABLED = "disabled"
    ENABLED = "enabled"
    UNKNOWN = "unknown"


class ProfileState(str, Enum):
    """Lifecycle state of a component's source/build/validation."""

    INSTALLED_UNVALIDATED = "installed-unvalidated"
    CANDIDATE_AVAILABLE = "candidate-available"
    LOCALLY_MODIFIED = "locally-modified"
    FAILED_VALIDATION = "failed-validation"
    UNKNOWN = "unknown"


class ResourceKind(str, Enum):
    """Classes of system resources a component may claim."""

    RADIO_BAND = "radio-band"            # loraham.radio.433 / .868
    DAEMON_SOCKET = "daemon-socket"      # loraham.daemon-socket.433 / .868
    DAEMON_PROFILE = "daemon-profile"    # loraham.profile.433 / .868 (TX mode etc.)
    TCP_PORT = "tcp-port"                # tcp.port.<n>
    UNIX_SOCKET = "unix-socket"
    SERIAL = "serial"                    # serial.<device>
    INTERACTIVE_UI = "interactive-ui"    # voice.ui-<rid>: one instance's GTK app or terminal variant
    GPSD = "gpsd"                        # gpsd.local
    SPI_BUS = "spi-bus"                  # /dev/spidev0.0 + <runtime>/state/loraham/spi0.lock
    GPIO = "gpio"                        # /dev/gpiochip0
    # The single Companion client slot a MeshCore node serves at a time: the frame server evicts an existing client
    # when a new one connects, so two clients (webui + the operator's meshcore-cli) fight over it. An EXCLUSIVE claim
    # on the same key makes that an observed conflict when both run.
    COMPANION_CLIENT = "companion-client"


class ResourceMode(str, Enum):
    """Compatibility semantics of a claim — drives conflict interpretation.

    EXCLUSIVE   one active claimant at a time (e.g. a direct SPI client, a TCP port).
    COOPERATIVE members of the same `group` may co-exist (e.g. LoRaHAM daemon 433/868
                instances that serialize SPI internally). They conflict with any
                EXCLUSIVE claim on the same resource.
    PROVIDER    the component *creates* the resource (e.g. the daemon owning a CONF
                socket). Two providers of the same resource conflict.
    CONSUMER    the component *uses* a resource provided by another; never conflicts
                on its own, but records a dependency on a provider.
    REQUIREMENT a band-scoped configuration requirement (e.g. profile.433 = DIRECT)
                the daemon is set to satisfy when the stack starts.
    """

    EXCLUSIVE = "exclusive"
    COOPERATIVE = "cooperative"
    PROVIDER = "provider"
    CONSUMER = "consumer"
    REQUIREMENT = "requirement"


class SystemdScope(str, Enum):
    SYSTEM = "system"
    USER = "user"


@dataclass(frozen=True)
class ResourceClaim:
    """A claim a component makes on a named resource, with compatibility mode."""

    key: str                     # canonical id, e.g. "loraham.radio.868" / "tcp.port.7000"
    kind: ResourceKind
    mode: ResourceMode = ResourceMode.EXCLUSIVE
    requirement: str = ""        # for REQUIREMENT mode, the required value (e.g. "DIRECT")
    note: str = ""
    # An advisory claim still produces an OBSERVED conflict (Apps-page banner + component card)
    # but does NOT block a start: arbitration is handled at runtime elsewhere (the WebUI yields the
    # node's single Companion slot to a running meshcore-cli via a lock), so admission must not
    # refuse the start. Non-advisory EXCLUSIVE claims (SPI, TCP ports, …) still block.
    advisory: bool = False
    # "" = made on any transport; "spi" | "usb": made only when the radio's transport is that one.
    claims_if: str = ""
    # The manifest's key when it carries instance tokens ({port:…}); `key` is its template value (no radio). "" = none.
    key_template: str = ""
    # "" = made by every backend; else made only when the instance's `backend` param is this value (instances.for_backend)
    backend: str = ""



@dataclass(frozen=True)
class Requirement:
    """A dependency a component needs, with how to install it. Satisfied when the
    command `cmd` is on PATH, or (if `check_file` is set) when that file exists —
    used for -dev library packages that ship a header rather than a command.

    `groups` is a RUN-TIME capability requirement: satisfied only when the current process is a member of
    ALL listed unix groups (e.g. spi/gpio for rootless device access). It is surfaced in the stack's
    system-dependencies view and enforced at START, but is NOT part of the install gate (the binary
    installs fine without the group). `install` then holds the copyable grant command.

    `absent_file` is an INVERSE run-time requirement: satisfied only when that file does NOT exist — used
    to name a conflicting systemd wants-symlink (e.g. an apt-packaged root service that would grab the
    shared radio). Present => unsatisfied => START is blocked, with `install` holding the copyable command
    that clears it (e.g. `sudo systemctl disable --now meshtasticd`). Like `groups`, it is a run-time
    capability: surfaced in the system-dependencies view and enforced at START, never in the install gate.
    """

    cmd: str = ""
    install: str = ""           # e.g. "sudo apt install socat"
    check_file: str = ""        # e.g. "/usr/include/ncurses.h" (a header to test for)
    note: str = ""
    groups: tuple[str, ...] = ()   # required unix-group membership (run-time capability)
    absent_file: str = ""       # a file (e.g. a systemd wants-symlink) that must NOT exist (run-time)
    provisioned: bool = False   # provisioned INTO the runtime root by the build/setup step (a managed
    #                             tool like the in-root qemu / PlatformIO venv): still checked at START,
    #                             but EXCLUDED from the INSTALL gate — it does not exist until `lhpc build`.
    module: str = ""            # an importable TOP-LEVEL python module (e.g. "gi", shipped by
    #                             python3-tk): probed in-process with importlib.util.find_spec, never a
    #                             subprocess — this is evaluated on every dependency/status GET.
    gui: bool = False           # a GUI-ONLY dependency (a GUI application's toolkit, e.g. GTK dev headers
    #                             or Tk). EXCLUDED from the headless-safe default bootstrap and installed
    #                             only by `bootstrap-deps.sh --with-gui`; still probed, still surfaced, but
    #                             WARN-only in the install gate — a headless box is not broken for lacking
    #                             it, it simply cannot run that component.
    gps: bool = False           # needed ONLY when the global position source is a LOCAL gpsd. Same
    #                             soft-dependency shape as `gui` (opt-in `--with-gps`, warn-level), but
    #                             additionally SUPPRESSED ENTIRELY when the configured gpsd is remote or
    #                             the source is off/nmea/fixed — telling an operator whose gpsd runs on
    #                             another box to install a local package would be simply wrong.
    backend: str = ""           # "" = every backend; else only when the instance's `backend` param is this value
    needs_if: str = ""          # with `backend`: needed only for a radio with this transport ("spi" | "usb")
    sources: tuple[str, ...] = ()   # the install sources (pinned | stable | dev | binary) it holds on (manual: as pinned); () = every
    #                             source. A build tool or a -dev probe of a binary-covered component holds on
    #                             the source lanes only: a binary install has no build and checks the artifact's
    #                             own runtime packages for its target.

    def holds_on(self, source: str) -> bool:
        """True when this requirement applies to a component installed from `source` ("" = unknown: it holds)."""
        return not self.sources or not source or ("pinned" if source == "manual" else source) in self.sources


@dataclass(frozen=True)
class UnitRef:
    """A systemd unit a component is supervised by, with its manager scope."""

    name: str
    scope: SystemdScope = SystemdScope.SYSTEM


@dataclass(frozen=True)
class ProcessSpec:
    """Structured process-identity match (never a bare substring match).

    A process matches when its executable basename equals `exec_name`, ALL of
    `all_args` appear among its argv, (if `any_args` is non-empty) at least
    one of `any_args` appears, (if `entry` is set) the interpreter runs that
    program, and (if `exec_path` is set) argv[0] is exactly that path.
    """

    exec_name: str
    all_args: tuple[str, ...] = ()
    any_args: tuple[str, ...] = ()
    # The instance's identity in argv: (option, value-template), resolved per instance and matched
    # as WHOLE tokens only (`probes.process.has_instance_token`); () = none declared.
    instance_arg: tuple[str, ...] = ()
    # The program an interpreter runs, compared WHOLE (`probes.process.matches`): `-m <entry>` as
    # its first two arguments, or a script argument whose basename is <entry>; "" = not checked.
    entry: str = ""
    # This install's own interpreter, where argv[0] is an absolute path: "{source}/…" or "{controller_python}" in the
    # manifest, resolved by `manifest.resolve_exec_paths` when the service loads it, then compared WHOLE to argv[0];
    # "" = not checked. Another venv's interpreter running the same program is not this component.
    exec_path: str = ""


@dataclass(frozen=True)
class FirewallMeta:
    """EXPLICIT firewall semantics of a TCP listener endpoint (Managed Firewall).

    Inference from validator names or default addresses is forbidden by design — a
    listener the firewall should manage DECLARES it. `port_param`/`bind_param`/
    `allow_param` name the component run/file params whose RESOLVED values supply the
    current port, bind address and source allow-list ("" = fixed by the endpoint
    address). `auth` states what protects the port ("none"|"password"|"mtls"|"token") —
    the UI's warnings key off it. `deny=True` marks a default-blocked endpoint
    (meshtasticd 4403/9443): openable ONLY via its own direct-access checkbox, never via
    extra_allow. A TCP listener endpoint WITHOUT firewall metadata is fail-closed:
    no allow is ever derived for it and the console flags it unmapped.
    """

    port_param: str = ""
    bind_param: str = ""
    allow_param: str = ""
    auth: str = "none"
    deny: bool = False


@dataclass(frozen=True)
class EndpointSpec:
    """A local endpoint a component exposes that can be probed read-only."""

    kind: str                    # "tcp" | "unix" | "path"
    address: str                 # "127.0.0.1:7000" | "state/loraham/loraconf-{rid}.sock"
    role: str = "listener"       # "listener" (tcp) | "provider"/"data" (unix)
    readiness: str = "none"      # "none" | "daemon-status" (bounded GET STATUS probe)
    ready: bool = False          # participates in start readiness + stop endpoint-cessation
    external: bool = False       # an external endpoint (observe-only; never a ready gate)
    description: str = ""
    # A user-facing interface a client connects to (KISS TCP, a web UI, a serial
    # PTY) — shown on the dashboard. False for internal transport (daemon sockets).
    client: bool = False
    scheme: str = ""             # "http"|"kiss"|"tcp"|"serial"… (http renders a link)
    # Managed-Firewall semantics; None on non-firewall-relevant endpoints (unix, external).
    firewall: FirewallMeta | None = None
    # Request paths the web proxy must REFUSE (rendered as spelling-tolerant `location ~` regex blocks -> 404, see webserver.deny_location_regex), for a
    # proxied web UI whose backend exposes operations LHPC owns (e.g. a MeshCore GUI's
    # factory-reset / radio / GPS mutations). Server-side enforcement at LHPC's perimeter, not
    # JS: the backend is loopback-only, so the proxy is the reachable path. Empty = deny nothing.
    proxy_deny_paths: tuple = ()
    # How a denied path answers: False = 404 (the route is simply absent); True = HTTP 200 with the
    # backend's own error shape and LHPC's notice, for a dashboard that logs the operator out on a
    # 403 and shows `error` texts (openHop's: docs/openhop-on-lhpc.md).
    proxy_deny_notice: bool = False
    # The web UI keeps its data in a database of the browser, which a browser gives only to a page that is closed off from
    # other sites' pages (`crossOriginIsolated`): the proxy sends the two headers that ask for it.
    proxy_isolated: bool = False
    # The web UI is one page (`/index.html`) that writes its own addresses, such as /nodes, and its server knows only
    # files: the proxy asks for the start page in their place, or a reload would answer 404.
    proxy_start_page: bool = False
    # The web UI's server refuses a page whose address (`Host`, `Origin`) is not one of its own: the proxy tells it which
    # requests come from the page it serves (webserver._own_page).
    proxy_own_page: bool = False
    # The manifest's address when it carries instance tokens; `address` is its template value (no radio). "" = none.
    address_template: str = ""
    # A web UI's short name, as its proxy entry names it ("Proxy · Graywolf UI · r1"); "" = none (not a web UI).
    proxy_name: str = ""
    # The component of the SAME stack whose Home card row shows this client interface instead of the endpoint's own
    # row (meshtasticd's web GUI on the "Meshtastic web client" row); "" = its own row.
    card_component: str = ""


@dataclass(frozen=True)
class RunParam:
    """A user-choosable run parameter (e.g. the daemon's --radio / --debug).

    The run command embeds `{name}` placeholders. For kind="enum" the placeholder
    is replaced by the chosen value; for kind="flag" it is replaced by `flag` when
    the value is truthy, otherwise the empty string.
    """

    name: str
    kind: str = "enum"           # "enum" | "flag" | "int" | "str"
    choices: tuple[str, ...] = ()
    # Optional friendly DISPLAY labels for enum choices: ((value, label), …). The value still submits;
    # only the shown text changes (e.g. hw "loraham" -> "LoRaHAM"). Missing entries fall back to the value.
    default: str = ""
    flag: str = ""               # for kind="flag", the text to inject when enabled
    label: str = ""
    min: int | None = None       # for kind="int"
    max: int | None = None
    advanced: bool = False       # hide under "Advanced config" by default
    arg: str = ""                # CLI flag prefix; "-t 433.900" emitted only when set
    # When does a change take effect? "live" (runtime, applied at once / via socket),
    # "restart" (startup option — needs a stack restart), "build" (compile-time —
    # needs a rebuild). Drives the Config-page apply warnings.
    apply_mode: str = "restart"
    band_defaults: tuple = ()    # ((band, value), …) — per-band default overrides
    validator: str = ""          # named validator for kind="str" (callsign/freq/host/port/band/node)
    group: str = ""              # settings sub-section title; params sharing a group render as their
                                 # own titled block (e.g. "Network exposure") in the config panel
    # The manifest's default when it carries instance tokens; `default` is its template value (no radio). "" = none.
    default_template: str = ""
    card_ident: int = 0           # >0 = shown in the Home card's Running on line (order), e.g. a node name or call
    spi_radio_default: str = ""   # a `backend` param: what an UNSAVED instance on an SPI-model radio reads (a choice)
    spi_chips: tuple = ()         # a `backend` param: the radio chips its `spi` drives, on SPI or USB; () = any SPI model


def emit_param(p: RunParam, value) -> list[str]:
    """Render a run parameter into ZERO OR MORE argv TOKENS (never a joined string).

    flag      -> [flag] when truthy, else []  (the option is its own token).
    arg       -> [arg, value] when value is non-empty, else []  (two separate tokens).
    positional-> [value] when non-empty, else []  (exactly one token).

    The value is always its own token, so a user value can never merge with an
    option or alter argv boundaries.
    """
    if p.kind == "flag":
        on = value and str(value) not in ("0", "false", "off", "")
        return [p.flag] if (on and p.flag) else []
    v = str(value)
    if not v.strip():
        return []
    return [p.arg, v] if p.arg else [v]


@dataclass(frozen=True)
class FileParam:
    """A setting written into a component's own config FILE (not a CLI arg).

    `key` is the file key; `section` is the TOML table it lives in ("" = flat /
    key=value file). Same kinds as RunParam.
    """

    name: str
    key: str
    section: str = ""
    kind: str = "str"            # "str" | "int" | "enum" | "flag" | "float"
    choices: tuple[str, ...] = ()
    default: str = ""
    label: str = ""
    advanced: bool = False
    apply_mode: str = "restart"
    min: int | None = None
    max: int | None = None
    band_defaults: tuple = ()    # ((band, value), …) — per-band default overrides
    preset_defaults: tuple = ()  # ((--hw preset, value), …) — the band's board preset wins over band_defaults
    hidden: bool = False         # written to the file but not shown on the Config page
    validator: str = ""          # named validator for kind="str" (callsign/freq/host/port/band/node)
    group: str = ""              # settings sub-section title (see RunParam.group)
    omit_if_empty: bool = False  # OPTIONAL-ABSENT: when unset/blank, OMIT the key from the generated
    #                              file entirely (and remove an active key line inherited from the base)
    #                              — never write an empty value. For pins a board genuinely lacks
    #                              (Uputronics Reset/Busy) a written value assert-aborts meshtasticd.
    secret_ref: str = ""         # "<table>.<key>" in config/secrets.toml. The value is resolved
                                 # ONLY through load_secrets() at write time — never from
                                 # local.toml or merged config — so the two trust layers stay
                                 # separate. Enforced hidden + non-overridable at manifest load.
    secret_file: str = ""        # BARE filename under <runtime>/config/secrets/ holding a
                                 # CONTROLLER-MANAGED secret (vs secret_ref's operator-authored
                                 # secrets.toml). Read at write time only; same invariants as
                                 # secret_ref (hidden, no default, file mode 0600).
    # The manifest's default when it carries instance tokens; `default` is its template value (no radio). "" = none.
    default_template: str = ""
    radio_power: bool = False    # a TX power: its default is at most the instance radio's model default (USB 14, SPI 17)
    card_ident: int = 0          # >0 = shown in the Home card's Running on line (order), e.g. a node name
    from_backend: tuple = ()     # hidden, derived: ((backend, value), …) — the value for the instance's `backend` param
    # A daemon-panel PARAM (FREQ…): on the daemon backend the value is that panel row's (radio_start.
    # panel_section; the stacks in daemon_params.OWN_KEYS store the panel's value under this row); on spi a shown one is
    # the Config page's own, a hidden one is left out.
    from_panel: str = ""
    only_backend: str = ""       # written only on that backend of the instance, else omitted; never on a flag


@dataclass(frozen=True)
class FileConfig:
    """A config file the controller writes for a component from FileParams.

    fmt "keyval"      -> generate a flat `key = value` file from scratch.
    fmt "toml-update" -> read `base` (relative to the source dir), update the
                          declared keys in place (preserving structure), write `path`.
    `path` may contain {runtime}; otherwise it is relative to the source dir.
    """

    path: str
    fmt: str = "keyval"          # "keyval" | "env" | "toml-update" | "yaml-update" | "ini-update"
    mode: int = 0o644            # permissions applied on EVERY atomic replace. A file holding
                                 # a secret_ref value must be 0600.
    base: str = ""               # base file to update ({runtime}/…, {asset}/…, or relative to the source dir — never absolute)
    apply_cmd: str = ""          # copyable command to apply the generated file ({path})
    params: tuple[FileParam, ...] = ()
    # The manifest's path when it carries instance tokens; `path` is its template value (no radio). "" = none.
    path_template: str = ""



@dataclass(frozen=True)
class SourceSpec:
    """A local source checkout the controller tracks against a pinned commit."""

    path: str                    # runtime-root-relative, e.g. "src/loraham-daemon"
    pin_commit: str = ""         # full 40-char commit hash where known
    pin_tag: str = ""            # human tag (NOT used as immutable verification)
    remote: str = ""
    branch: str = ""             # the release line: the pin's ancestry, the stable lane, the history mirror
    dev_branch: str = ""         # the branch the dev selector clones and follows; empty: `branch`
    local_dir: str = ""          # dir name under the adopt search root (defaults to basename(path))
    artifact: bool = False       # single-file/artifact-style source: EVERY selector resolves to
                                 # the same declared artifact (default-branch HEAD); no fake
                                 # pin/branch/tag semantics are invented for it
    patches: tuple[str, ...] = ()  # `{asset}/patches/…` files a build step applies to this checkout
                                   # (derived from the component's build_steps at manifest load):
                                   # a tree whose only modifications are these is NOT dirty

    def __post_init__(self):
        if not self.dev_branch:                       # resolved once: every reader sees the dev lane's branch
            object.__setattr__(self, "dev_branch", self.branch)

    @property
    def adopt_dir(self) -> str:
        return self.local_dir or self.path.rsplit("/", 1)[-1]

    def lane_branch(self, lane: str) -> str:
        """The branch a selector follows: `dev` its dev branch, every other lane the release line."""
        return self.dev_branch if lane == "dev" else self.branch


@dataclass(frozen=True)
class BinarySpec:
    """Optional per-stack prebuilt-binary channel declaration (`[stack.binary]`).

    STACK-level by design: artifacts are per-stack tarballs, and shared-source coherence
    forbids per-SourceSpec divergence. The artifact FILENAME is deliberately absent — the
    content-addressed name comes from the validated index (schema 3), never the manifest."""

    index_url: str                        # trusted index location (manifest-only —
                                          # config can never redirect the download source)
    covers: tuple[str, ...]               # component ids whose source/build the artifact replaces
    publish_roots: tuple[str, ...]        # runtime-root-relative dirs/files the artifact OWNS —
                                          # install may back up/replace ONLY these
    proof_paths: tuple[str, ...]          # artifacts whose existence proves the install
    clone_required: tuple[str, ...] = ()  # covered components that STILL need their pinned clone
                                          # (run scripts live in the repo, e.g. meshcom-qemu)
    probes: tuple[tuple[str, ...], ...] = ()   # post-install exec probes (argv; [0] is a
                                               # runtime-root-relative binary path)


@dataclass(frozen=True)
class Component:
    """One software component within a stack."""

    id: str
    name: str
    kind: ComponentKind
    purpose: str = ""
    band: str = ""               # "433" | "868" | "" (band-agnostic); default band
    bands: tuple[str, ...] = ()  # if set, the operator may choose among these bands
    tx_capable: bool = False
    resources: tuple[ResourceClaim, ...] = ()
    units: tuple[UnitRef, ...] = ()
    process: ProcessSpec | None = None
    endpoints: tuple[EndpointSpec, ...] = ()
    depends_on: tuple[str, ...] = ()     # component ids this one needs at runtime
    backend_depends: tuple = ()          # ((backend, (component ids, …)), …): needed only with that `backend` value
    backend_marker: tuple = ()           # ((backend, needle), …): that backend needs `needle` inside `marker_path`
    marker_path: str = ""                # runtime-root-relative file the backend_marker needles are searched in
    marker_note: str = ""                # what a backend whose marker is missing needs (its start refusal line)
    build_requires: tuple[str, ...] = ()  # source component ids whose CHECKOUT this one's
                                          # build consumes (e.g. daemon -> radiolib); enforced
                                          # for update inclusion + uninstall refcounting
    venv_packages: tuple[str, ...] = ()  # Python distributions whose version installed in the
                                         # component's `.venv` `lhpc status --versions` shows
    source: SourceSpec | None = None
    # A runtime-root-relative directory this component's BUILD owns outright, for a component
    # that has no `source` to be cleaned through (a fetched package). `clean` removes it; without
    # it a "Clean all" would leave the artifact behind.
    build_root: str = ""
    # A runtime-root-relative `state/<name>` directory holding this component's own persistent
    # state outside every checkout (MeshCom's node image = the node's settings). Updates and
    # rebuilds never touch it; `clean --purge` removes it.
    state_root: str = ""
    # BARE filenames under config/secrets/ that belong to this component alone (its node
    # identity, a web push key, a password LHPC minted for it). `clean --purge` removes them;
    # update, rebuild and uninstall keep them. Never the operator's config/secrets.toml.
    secret_files: tuple[str, ...] = ()
    # GitHub "owner/repo" whose RELEASES this fetched-package component tracks, for the
    # upstream-version check (and the opt-in upstream install). "" = no upstream check.
    release_repo: str = ""
    # A web UI whose password LHPC does not choose but DOES store (an app that generates its own
    # credential on first start). Declaring the file here lets the console tell the operator how to
    # read it, without LHPC ever putting the secret itself into a page or a log.
    ui_user: str = ""             # the account name to log in with (e.g. "admin")
    # Runtime-root-relative path holding the web-UI password (first line). CONTRACT: the
    # secret may be shown ONLY in the stack page's authenticated Password section, read through
    # the controller's safe reader (containment, no-follow, 0600 posture); it must never reach
    # logs, flashes, task markers, ActionResult text, status output or JSON APIs.
    ui_password_file: str = ""
    ui_password_file_template: str = ""   # with instance tokens; `ui_password_file` is its template value (no radio). "" = none
    ui_password_note: str = ""    # who owns that password and how to change it (shown as-is)
    log_paths: tuple[str, ...] = ()
    start_order: int | None = None
    note: str = ""
    # A short green confirmation shown (then auto-hidden) on the dashboard right after
    # this component is started — e.g. how to connect a just-launched GUI to its node.
    start_note: str = ""
    # --- structured command model (the executed form; the run/build/test shorthand derives into it) ---
    run_argv: tuple[str, ...] = ()        # argv token template (literals + {param:…}/{operator:…})
    run_cwd: str = ""                     # working dir ({runtime}/{source} substituted)
    run_env: tuple[tuple[str, str], ...] = ()   # extra env (value may be @file:/@env:/path)
    pre_steps: tuple[dict, ...] = ()      # typed controller pre-steps (mkdir/chmod/symlink)
    post_steps: tuple[dict, ...] = ()     # typed post-start steps (delay/exec/tcp_wait/tcp_send)
    build_steps: tuple[dict, ...] = ()    # typed build steps ({argv, env, pkgconfig})
    test_argv: tuple[str, ...] = ()       # structured host-test argv (no shell)
    test_requires_running: bool = False   # host test needs the stack already RUNNING (integration
                                          # test, e.g. probing a running QEMU guest); auto-install
                                          # DEFERS it (can't start during a build sweep), `lhpc test`
                                          # runs it. Without this it would fail in auto-install.
    readiness: str = ""                   # process | endpoint | daemon-band | manual | external-systemd | gps-feed
    readiness_timeout: float = 0.0        # seconds to wait for ready=true endpoints at start
                                          # (0 = use the service default); raise it for a
                                          # slow-booting app (e.g. a Python node opening a port)
    stop_timeout: float = 0.0             # seconds the lifecycle waits for PROVEN cessation after
                                          # its SIGTERM (0 = the lifecycle default, 5 s); raise it
                                          # for a process whose own graceful shutdown is longer
                                          # (the MeshCore repeater stops its plugin manager first)
    stop_group_grace: float = 0.0         # seconds the members of its process group may outlive its
                                          # stopped main process before the stop SIGKILLs them (0 = the
                                          # lifecycle default, GROUP_GRACE_S); raise it for a component
                                          # whose children save state after the main process has ended
    bin: str = ""                # built binary path (relative to source) for the 'is built' check
    build_timeout: float = 0.0   # per-component build timeout in seconds (0 = the service default);
                                 # raise it for a slow build on modest hardware (e.g. a venv + pip
                                 # install of many packages on a Pi Zero 2W)
    test_timeout: float = 0.0    # per-component host-test timeout in seconds (0 = the service default)
    kernel_cs_since: str = ""    # an SPI bus user's first commit that supports kernel chip selects;
                                 # with kernel chip selects its installed build must contain it
    build_marker: str = ""       # relative path of a completion marker written ONLY after the LAST
                                 # build step succeeds; when set, `is_built` gates on IT (not `bin`),
                                 # so a build killed mid-way (e.g. a half-populated venv whose
                                 # interpreter already exists) can never read "built"
    # Non-source build inputs (a fetched release version, a pinned pip version), recorded in a sidecar beside the
    # built artifact (service_build.build_inputs_path) as (name, value). `is_built` compares them, so a changed one reads
    # NOT built until the component is rebuilt (or, on the binary channel, its artifact reinstalled). The manifest entry
    # also declares the argv token the value fills; the loader binds the two by exact equality.
    build_inputs: tuple[tuple[str, str], ...] = ()
    # Packaged assets (`{asset}/<rel>` tokens) the build steps consume, derived from the recipe by the loader and
    # recorded in the same sidecar with their content digest: an lhpc update that changes one leaves the built tree
    # stale while the component's source has not moved. A `config_file.base` or a `run` line resolves the asset fresh,
    # so it is not a build input.
    asset_inputs: tuple[str, ...] = ()
    # An update to Known working or Latest stable leaves this source where it is when it is at the lane's version, as on
    # Manual. Only with a `build_marker` inside the source folder: a source that stays keeps its build, one fetched anew has
    # to read "not built".
    keep_at_pin: bool = False
    requires: tuple[Requirement, ...] = ()   # external commands needed to run
    optional: bool = False       # an optional dependency component within a stack
    autostart_default: bool = False   # an optional component's auto-start tick when none is saved (its radio's)
    # Optional ONLY for the GUI-dependency preflights (build refusal, gui_skipped_stack /
    # auto-install verdict): when its GUI toolkit is absent the component is DROPPED instead
    # of refusing the whole stack. Everywhere else it stays a normal component — in
    # particular it is still seeded by a default `stack start` wherever it IS buildable
    # (unlike `optional`, which also removes it from start seeding). Voice's GTK app uses
    # this: a headless/Lite box keeps the stack through the terminal variant, a desktop
    # starts the GUI.
    gui_optional: bool = False
    # A test facility, not an operator choice (the meshcom GPS relay replays a synthetic NMEA file): never offered as an
    # optional start.
    test_fixture: bool = False
    # This component READS a position (device/gpsd/plugin) when GPS is on. Declared where the
    # reading happens, because the `use_gps` param cannot say: reticulum declares `use_gps` on
    # `rns` while `sideband` is the component that reads. The GPS gate, the receiver claim and
    # feed admission all key off this
    reads_position: bool = False
    run_params: tuple[RunParam, ...] = ()    # user-choosable run parameters
    requires_daemon_tx: str = ""             # daemon TX mode this component needs (MANAGED/DIRECT)
    interactive: bool = False    # must be run by the operator in a terminal (e.g. a TUI);
                                 # the controller tracks it but never starts it
    config_file: FileConfig | None = None   # a config FILE the controller writes
    # Dashboard link overrides for the rare component the derived heuristic misjudges
    # (config link = has run_params/config_file; log link = lhpc captures a start log or the
    # component declares log_paths). meshcore-webui has no tunables but shares the stack
    # Settings page, and the operator-run meshcore-cli has no captured log yet still wants the
    # link — both want a link the heuristic withholds. None = use the heuristic.
    show_config_link: bool | None = None
    show_log_link: bool | None = None


@dataclass(frozen=True)
class Stack:
    """A named stack: a main component plus its (ordered, partly optional)
    dependency components."""

    id: str
    name: str
    summary: str = ""
    components: tuple[Component, ...] = ()
    main: str = ""               # id of the primary component (the app itself)
    binary: BinarySpec | None = None   # optional prebuilt-binary channel declaration
    radio_access: str = "daemon"  # "spi": drives its radio itself, starts on SPI radios only; "daemon": any radio
    license: str = ""             # "ham" (amateur licence required) | "free" | "" (no mark: daemon, kiss)
    lane_note: str = ""           # a sentence that ends the legend under the app's lane lists (its page, Install)

    def component(self, component_id: str) -> Component | None:
        for c in self.components:
            if c.id == component_id:
                return c
        return None

    def skippable(self, component_id: str) -> bool:
        """Whether a stack start may skip this component when it may not start (warn, start the rest): it is
        optional and no component of the stack is built from it (a build provider's blocker stays a refusal)."""
        c = self.component(component_id)
        return bool(c and c.optional) and not any(component_id in (x.build_requires or ()) for x in self.components)

    @property
    def main_component(self) -> Component | None:
        return self.component(self.main) if self.main else (
            self.components[-1] if self.components else None)


@dataclass(frozen=True)
class WebPage:
    """ONE proxied web page: a component's client http/https endpoint as the stack web-UI proxy
    sees it. `page_id` keys the operator's `[stackweb]` policy, the nginx block and the panels: the
    stack's FIRST web component keeps the STACK id, any further one is `<stack_id>-<component_id>`. Derived, never
    declared; the complete set is collision-checked once at manifest load (`manifest._validate_graph`)."""

    page_id: str
    stack_id: str
    component_id: str
    name: str                    # the component's display name
    label: str                   # how a list OUTSIDE the stack names the page (see web_pages)
    address: str                 # upstream "127.0.0.1:8788"
    scheme: str                  # upstream "http" | "https"
    deny_paths: tuple = ()
    deny_notice: bool = False
    heading: str = ""            # its menu entry and panel heading: "Proxy · <web UI> · rN"
    start_page: bool = False
    isolated: bool = False
    own_page: bool = False

    @property
    def primary(self) -> bool:
        """The stack's first page of its instance: keyed by the stack id (`<stack>@<rid>`)."""
        return self.page_id.partition("@")[0] == self.stack_id

    @property
    def anchor(self) -> str:
        """The console anchor of this page's Webserver sub-panel."""
        return f"#stack-webserver-{self.page_id}"


def web_pages(stack: Stack, instances=None, paths=None) -> tuple:
    """The stack's proxied web pages — one per component that declares a client http/https
    endpoint (its first such endpoint), for each of the stack's `instances` (commands.Instance;
    None = `commands.stack_instances`, one per radio of the stack). Empty for a stack
    without a web UI.

    ORDER decides which page keeps the stack id: the components in manifest order, except that
    the stack's MAIN component comes LAST. A stack's "web UI" is the dedicated web component it
    ships (meshcore-webui), so putting main last keeps the dedicated web component's page keyed by the stack id even when the main component also exposes a web endpoint.

    `label` is the ONE spelling every stack-external list uses: the stack name for the first
    page, `<stack> · <component>` for any further one (inside the stack's own panel the
    component name alone suffices — `name`). An instance's page is `<page>@<rid>`, its upstream the
    instance's own port, its deny list and deny answer the component's; the template's (no radio) keeps `<page>`."""
    from . import commands
    out: list = []
    ordered = ([c for c in stack.components if c.id != stack.main]
               + [c for c in stack.components if c.id == stack.main])
    for inst in commands.stack_instances(stack, paths) if instances is None else instances:
        slot_k = inst is not None and bool(inst.rid)
        first_of_instance = True
        for comp in ordered:
            for ep in comp.endpoints:
                if getattr(ep, "client", False) and ep.scheme in ("http", "https"):
                    first = first_of_instance
                    first_of_instance = False
                    # A main component usually carries the stack's own name; naming its page after
                    # it would read "MeshCore · MeshCore". Its endpoint description says what the
                    # page IS ("openHop repeater dashboard") — use that when the names coincide.
                    shown = (comp.name if comp.name != stack.name
                             else (getattr(ep, "description", "") or comp.id))
                    page_id = stack.id if first else f"{stack.id}-{comp.id}"
                    label = stack.name if first else f"{stack.name} · {shown}"
                    out.append(WebPage(
                        page_id=f"{page_id}@{inst.rid}" if slot_k else page_id,
                        stack_id=stack.id, component_id=comp.id, name=shown,
                        label=f"{label} @{inst.rid}" if slot_k else label,
                        address=(inst.subst(ep.address_template or ep.address) if slot_k
                                 else ep.address),
                        scheme=ep.scheme,
                        deny_paths=tuple(getattr(ep, "proxy_deny_paths", ()) or ()),
                        deny_notice=bool(getattr(ep, "proxy_deny_notice", False)),
                        start_page=ep.proxy_start_page, isolated=ep.proxy_isolated, own_page=ep.proxy_own_page,
                        # the radio part only where the page is the radio's own (a templated port; a fixed-port
                        # stack's one page serves whichever radio it runs on)
                        heading=f"Proxy · {getattr(ep, 'proxy_name', '') or shown}"
                                + (f" · {inst.rid}" if slot_k and ep.address_template else "")))
                    break
    return tuple(out)


@dataclass(frozen=True)
class ControllerSpec:
    """LHPC's OWN checkout as a dedicated controller identity — NOT a Stack/Component and
    NOT a managed source. It is observable and explicitly self-updatable, but is never
    installed, adopted, built, tested, started, stopped, uninstalled, cleaned, or
    auto-install-processed. Parsed from the single top-level `[controller]` manifest table with an
    EXACT allow-list; `source_path`/`branch` are fixed so the identity proof derives its
    contained path from a validated value, never a divergent literal."""

    id: str
    display_name: str
    source_path: str             # fixed: "src/loraham-pi-control"
    branch: str                  # fixed: "main"
    remote: str


# --------------------------------------------------------------------------
# Observed status (produced by the probe layer, consumed by adapters)
# --------------------------------------------------------------------------


@dataclass
class EndpointObservation:
    """Observed state of one endpoint at probe time."""

    spec: EndpointSpec
    present: bool = False        # tcp: listening; unix: socket exists & is a socket
    detail: str = ""             # human note (e.g. "RADIO=READY TXMODE=DIRECT")


@dataclass
class DependencyObservation:
    component_id: str
    run_state: RunState
    band: str = ""


@dataclass
class ComponentStatus:
    """A read-only status assessment for a single component."""

    component_id: str
    band: str = ""               # ACTUAL runtime band (from the stack's running-band marker) when
    #                              RUNNING/DEGRADED; "" = fall back to the manifest default at render
    #                              time. Dual-radio truth: a kiss-tnc started on 868 must not be
    #                              labelled with its manifest-default 433.
    run_state: RunState = RunState.UNKNOWN
    source_state: SourceState = SourceState.UNKNOWN
    source_version: str = ""     # git describe of the installed source
    source_head: str = ""        # full HEAD commit of the installed source (display: short @…)
    tx_state: TxState = TxState.UNKNOWN
    profile_state: ProfileState = ProfileState.UNKNOWN
    endpoints: list[EndpointObservation] = field(default_factory=list)
    dependencies: list[DependencyObservation] = field(default_factory=list)
    pids: list[int] = field(default_factory=list)
    evidence: dict[str, str] = field(default_factory=dict)


@dataclass
class ResourceConflict:
    """A declared or observed conflict on a resource."""

    resource_key: str
    holders: tuple[str, ...]     # component ids involved
    observed: bool               # True = both components currently running
    message: str = ""
    advisory: bool = False       # a holder's claim is advisory: show it, but do not block a start


def band_default(p, band: str, preset: str = "", power_default: int | None = None) -> str:
    """A run/file param's default on `band`: its radio's preset first (`preset_defaults`: a pin follows the
    board, e.g. Uputronics CE0/CE1; the instance's radio row's model variant), then `band_defaults`, then
    `default`. Only a file param (a pin in an app's config file) has `preset_defaults`; a run param with one
    fails to load. A `radio_power` param's default is at most `power_default` (its radio's model default)."""
    v = dict(getattr(p, "preset_defaults", ())).get(preset) or dict(p.band_defaults).get(band, p.default)
    return str(min(int(v), power_default)) if getattr(p, "radio_power", False) and power_default is not None and v else v
