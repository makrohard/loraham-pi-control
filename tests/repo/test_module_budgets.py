"""The service family does not grow (tests/README.md, rule 13).

The family is `lhpc/core/services.py` and every `service_*` module it imports relatively
(`service_base.py` and the mixins). Each file has a ceiling for its lines and for its public methods
(functions defined directly in a class body whose name does not start with `_`). This test enforces
the ceilings only. A raise with `# <item id>: <one sentence>` on its line, and an item removing at
least what it adds, are review rules this test does not check; lowering a value is free.

A repository invariant, not behaviour: it reads the production files to measure their size, which
rule 1 otherwise forbids; nothing it asserts is about what the code does.
"""
import ast
import importlib

import pytest

import repo_paths

CORE = repo_paths.REPO / "lhpc" / "core"

# file: (max lines, max public methods) — measured on dev at 0.12.9, raised where a line says why
BUDGETS = {
    "services.py": (2250, 23),  # MT-M2: lowered -27 (the QEMU image check to meshcom_image.py); reti-B5: a joining radio starts no node client; reti-B1: the run order and the snapshot take each instance's backend; co-16: doctor names an AP the firewall drops; split-s6: the import of the new mixin; split-s7: the import of the new mixin; split-s5: the import of the new mixin; chain-A G2 D2: a switch to source refuses an unreadable receipt backup; doctor: +9, its lines become findings (group, severity, fixes); doctor: +13, the next step under four faults; doctor: +4, the console's blocked user bus is said, not a linger fault; split-s9: the import of the new mixin; split-s10: the import of the new mixin; CH-25a: +5, the imports of the new mixins; lab-readers: +5, the read-only paths property the lab, the demo and the adapters read; lab-readers: +9, use_manifest drops what the service read from the old manifest
    "service_base.py": (169, 0),  # failing-disk: +3, the remedy line of a task lock that the disk refuses
    "service_admission.py": (462, 0),  # failing-disk: +5, a task lock that the disk refuses is a refused admission; split-s4: split from services.py; K4b: a stop locks its running instances' bands; K6: lowered
    "service_auto_install.py": (1884, 16),  # T-MT-f2: a binary row builds the sources its install adopted, through ONE build site (run_build) shared with the source row; CH-22a: +7, the auto-install constants move here from services.py
    "service_binary_channel.py": (300, 18),  # trackF-c3: the web client keeps its own selector; U8: lowered (binary_behind out); chain-A G2: one binary readiness rule for start, freshness and install; J1-f16c: one remedy for a missing source part (install_remedy, its lane + the part's build); T-MT-f2: an adopted extra's remedy is its own build (binary_extras.components); JSONCPP +1: the start gate skips a row that does not hold on the component's install source (deps.requirement_source)
    "service_binary_ops.py": (1108, 5),  # tool-step: +3, Ctrl-C ends the step that builds the command-line tool; T-MT-f2: the install wrapper's one call of binary_extras.adopt (house rules excuse only a raised file's growth); trackF-c3: the web client follows meshtastic's binary install; chain-A G2: the kept binary by sha, an unstamped receipt dated by its entry, the readiness rule, kept checkouts named
    "service_boot_restore.py": (674, 2),  # co-19: a start refused before the claim keeps its reason; K6: lowered (no band-marker source); K8f S4-4a: a radio's daemon item fails by name (G1-K8F-S4-4A B1/B2)
    "service_build.py": (825, 11),  # split-s5: split from service_lifecycle_ops.py; U8: one start readiness (start_readiness for the web gate and the page), paid by binary_behind out of service_binary_channel.py; G2-RELP5b: +1, it reads the run order; T-MT-f2: an extra builds on the binary channel; CH-22a: +4, the HMAC log-base pattern moves here from service_lifecycle_ops.py, its only reader
    "service_daemon.py": (265, 0),  # split-s9: split from service_lifecycle_ops.py
    "service_config_files.py": (442, 1),  # internet-announces: +4, the node's announce limit and its path list before the write; airtime-text: +2, an unusable airtime limit stops the config of a start instead of giving way to the default; CH-25a: split from service_params.py
    "service_daemon_params.py": (559, 13),  # failing-disk: +2, an Apply live whose lock the disk refuses says so; reti-B2b: a joined radio's panel Save reloads its interface; reti-B2: no start SET and no Apply live for a Save-only (Reticulum) panel; split-s2: split from service_params.py and service_lifecycle_ops.py; co-17: the per-band PA over-current limit (ocp_for_band, set_ocp); RADIO-POWER: Apply live leaves an at-start POWER (kiss) to the next start; RADIO-POWER fold: the daemon's Apply names a running at-start client (kiss)
    "service_deps.py": (146, 6),  # CH-25a: split from service_params.py
    "service_firewall.py": (1696, 22),  # unreadable-config: +6, the boot gate asks for verified rules while the settings do not read; web-auto-apply: +6, the boot gate says whether the console opens again by itself; A21: one gate decision on the applied firewall (the snapshot evidence reader), pre-opened page rows; U3: no page pre-opened while a stack file does not read; firewall: +23 and three public names, both gates and the save ask the helper first (firewall_auto.py), switched off in the status and the gate decision; firewall texts: +6, the status tells an incomplete operation from setup required, the view gives the advice's command
    "service_gps.py": (1056, 15),  # gps-stop-names: +2, a refused source change maps each component in the way to its stack; split-s3: split from service_params.py and services.py; Q10 +4: the one auto-start tick reader (a saved tick, else the default); split-s8: +157, the GPS feed gates moved in from service_lifecycle_ops.py
    "service_hmac.py": (1021, 17),  # failing-disk: +2, Recover says that the disk refuses its lock; K7: the apply restarts every running instance (one shared secret)
    "service_jobs.py": (773, 9),  # split-s6: split from service_lifecycle_ops.py; CH-22a: +8, the log retention and job marker constants move here from services.py
    "service_lifecycle_ops.py": (2378, 21),  # airtime-text: +2, a restart names an unusable airtime limit before its stop; meshcli-repeater: +2, no command is shown for the MeshCore CLI while its node has no Companion port; MT-M2: +3, the start runs inside its first-start step (instances.first_start; a restart takes it at its entry), family net -3 (services.py -27); reti-STOP-OWNER: on the owner's radio its live members are the same node at the one-instance gate; reti-B6: the dashboard signature carries the members; reti-B5: a member's start joins the running node, every owner start reconciles its members; F23: +1, the card's firewall flag (its import line); K8d3: Home's overview per radio and one band pass for its stray cards (G1-K8D3 N2), family net -13; co-17: a stored OCP the band's chip cannot represent blocks that band's start; K4b: lowered (the one-band rule and the band marker out); K6: competitors per radio, launch_band from the launch records; G1-K6C: lowered (a test-only wrapper out, runs_on_band shorter); K7: lowered (the interactive markers' logic to interactive_markers.py); G1-K8A: lowered (the marker comments); U8: lowered (the start readiness in one place); Q11b +3: an optional part's install blocker skips it, the stack starts (_refuse); split-s8: lowered (the GPS feed gates out); split-s9: lowered (the radio daemon of a start out); split-s10: lowered (the dashboard and status views out)
    "service_maintenance.py": (2910, 31),  # dependencies: +8 lines, Install › Dependencies' fold state per section and the not-installed stack names; deps: +1 public, dependency_section (one stack's dependency rows, the overview builds through it); UI-REORG-c13: +4, install_log (the Build logs entries' newest install log); G2-RELP1b: the update and the binary install share the activated-source test; testlab-det-1: S1 keeps curl rc and message; trackF-c3: update routes the web client; K7: the upstream update restarts and the uninstall prep stops every instance; G1-K8A 9: clean keeps deleting a 0.13 band marker; chain-A G2: the update row names why it could not check; JSONCPP +1: the stack's dependency report judges each row on the component's install source
    "service_meshcore.py": (185, 6),  # CH-25a: split from service_params.py
    "service_network.py": (997, 15),  # network-look: -1 public, network_prefer() is out and network_look_now() (its body in ap_fallback.py) takes network_retry_now()'s place; lowered; network-on: +1 public = network_ap_on(), its body in ap_switch.py; wifi-profiles: +2 public = network_autojoin() + network_password(), their bodies in wifi_profiles.py; network-off: +1 public = network_ap_off(), its body in ap_switch.py; web-auto-apply: +1, a finished WLAN join waits while other webserver settings do; w17-NA: +2 public = ap_cidr() + network_set_ap_cidr(), the fixed interface; lines kept by moving _fw_ap_live's body to ap_network.py; firewall: +2, no access point gap while the firewall is off
    "service_overview.py": (433, 8),  # split-s10: split from service_lifecycle_ops.py
    "service_params.py": (1098, 14),  # internet-announces: +2, the rows of the announce limit are derived; git-address-busy: +3, a refused config lock is not told as a malformed file; saved-not-safe: +1, a save that is in place but not safe on disk says so; no-radio: +3, a save that no radio would read is refused; emptied-setting: +3, a save puts the default in the place of an emptied value before its checks and the store; tnc-port: +2, a port taken from another stack shows as that stack's own; reti-B2b: a panel Save's would-be section rendered for its check; reti-B2: a daemon radio's Reticulum values from its panel, the Config page without them; reti-B3b: each interface's RF log directory made first; reti-B5: a member's settings checked before a save commits and reloaded live after it; reti-B3: the node's file renders each member's interface from its own store; reti-B1: the backend's file key, a backend save refused while it runs; K4b: restart markers per instance (a bare id reads its instances'); MeshCore files by instance; K6: stores per radio, live consumers per instance, port_of, derived rows refused; RADIO-POWER: the KISS file's power from the panel (a panel_power row); x86-N5 +8: a device of a stack backend a PC cannot run names the support reason, not the Pi's command (system_deps); JSONCPP +6: system_deps and the install gate take the install source about to be used (source=); CH-25a: lowered (the gates to service_deps.py, the restart markers to service_restart_marker.py, the MeshCore mode to service_meshcore.py, the identity to service_identity.py, the config files to service_config_files.py); train merge: +9, the identity constants stay on the params mixin
    "service_identity.py": (393, 7),  # CH-25a: split from service_params.py
    "service_restart_marker.py": (169, 4),  # CH-25a: split from service_params.py
    "service_rflog.py": (501, 13),  # reti-B3b: the decoder takes the RF log's own radio's interface; split-s1: split from service_lifecycle_ops.py; K6: the stack-wide switch sets every instance; G1-K6C: a partly saved switch names the saved and the failed instances; K7: a stack without a radio refuses the switch, --all skips it (G1-K6C-RE 3); #74: a decoder without its node's key is a note, not a run
    "service_secrets.py": (416, 2),  # A5: the whole-box backup names the file's LHPC and its openHop plugins and stops every stack for a full restore
    "service_selfupdate.py": (2036, 25),  # failing-disk: +5, the update helper answers a refused task admission instead of ending on it, and the unit repair keeps its answer for a lock that the disk refuses; units-start: +35 (two snapshot markers), +2 public, an update from an older release starts the unit repair from nginx's pre-start, asked for by the console's start; update-recover: +16, the recovery holds the task lock from its second read to the removal; time-page: +8, the dependency row of the Time page's polkit rule; A5: gpg is an optional dependency (a backup with a password); PC-INSTALL-K4: dbus-user-session is a required dependency (its probe in deps.py); G2-RELP1a: the stack list runs once the console is started again; SELFUPDATE-REFUSED-RESTART: the running console stopped only right before the first change (stop hook, shared lock retry); SELFUPDATE-ORIGIN: every check and apply answer names where updates come from (hook refusals kept as they are); doctor: +11, one linger command for doctor and the repair; doctor repair: +8, a bus-blocked console is refused before any write; restart console: +11, the update request writer also queues a console restart (Home's button) and a restart never records an update outcome (unreadable request, recovery); +1 public, console_restart_supported
    "service_stop.py": (836, 5),  # MT-M2: +6, restart() takes its start's first-start step before its guards; KILL-HINT: a stop that leaves a process running names the instance's `lhpc kill`; reti-ROW13: the owner's Stop releases the daemon each member's start brought up; DAEMON-STOP-RNS: a daemon stop's plan says what its Reticulum dependents' stops do, a failed one ends the cascade, a daemon restart leaves the node as it is; reti-LEAVE: a member's whole-stack Stop takes only what its start ran, an unverified client stop says it released nothing, an instance releases by its own backend, a radio outside the running node leaves as a member; reti-B6: a member's and the owner's Stop plans name what they disconnect; reti-B5: a member's stop detaches it, the owner's ends the memberships; reti-B1: a stopping client's daemon need by its backend; split-s7: split from service_lifecycle_ops.py; K6: lowered (the band-marker clear out); K7: a released dependency is the stopped instance's own radio's; K8: a named stop never hides an unclaimed process
    "service_system.py": (795, 7),  # time-syncing: +9, chronyd's first minute is told apart, and chrony's kept answer goes with the kernel's sync flag and the chronyd process; time-page: +4 public = clock_view(), the page's data from clock_page.py, and clock_supported(), clock_sync(), clock_use() for its buttons (clock_controls.py); the pill's "manual" state while the sync services are switched off; header-box-name: the page header and the System card read the box name from one method the demo overrides
    "service_webserver.py": (2448, 42),  # failing-disk: +16, a save or a certificate action that a full or read-only disk refuses says so; port-in-use: +23, a deferred Apply refused for its port is not retried; a reset keeps the console's port while another program holds 8443; an Apply or a start refuses a port that another program holds, before anything is promoted, and names a free one; configure-noauth: +11, a configure that opens the console without client certificates needs the strong phrase; web-auto-apply: +7, the console's certificate renewal reloads nginx; +4, the pages come from the settings the caller read; +7, a single save chooses its entry under the config lock, one page list per walk; +8, a loopback-only start leaves the deferred Apply that opens the console again; +22, an Apply reads the settings once and one that nobody clicked runs only on settings an earlier Apply had; +16, a fixed-port stack's page keeps its settings on every radio (the ids they are saved under, and a save leaves one); time-crl: +5, a tried clock set learns whether the CRL check acted, found the CRL current or left it out of date; cert-renew: +5, a renewal compares the serial it was asked about; G2-RELP2a: an unsaved page's panel reads its bulk walk row; K4b: port suggestions radio by radio, a page's mode note per instance; K6: a password per instance; A21: the firewall's page-port read (_page_ports); U3: no port suggested or page saved while a stack file does not read
}


def measure(source: str) -> tuple[int, int]:
    """(lines, public methods) of one module's source."""
    tree = ast.parse(source)
    public = sum(1 for cls in tree.body if isinstance(cls, ast.ClassDef)
                 for node in cls.body
                 if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                 and not node.name.startswith("_"))
    return len(source.splitlines()), public


def family(services_source: str) -> set:
    """`services.py` and every `service_*` module it imports relatively."""
    return {"services.py"} | {f"{node.module}.py" for node in ast.walk(ast.parse(services_source))
                              if isinstance(node, ast.ImportFrom) and node.level == 1
                              and (node.module or "").startswith("service_")}


# A split moves a group of methods to its own mixin: (new module, its class, old module, old class, the
# group's public methods). Each one lives on the new mixin and no longer on the old one.
SPLITS = [
    ("service_rflog", "RflogOpsMixin", "service_lifecycle_ops", "LifecycleOpsMixin", (
        "rflog_clear",
        "rflog_clear_all",
        "rflog_decode",
        "rflog_job",
        "rflog_logging_state",
        "rflog_records",
        "rflog_roll_native_all",
        "rflog_running",
        "rflog_switch",
        "rflog_switcher",
        "rflog_tail",
        "set_rflog",
        "set_rflog_all",
    )),
    ("service_daemon_params", "DaemonParamsMixin", "service_params", "ParamsConfigMixin", (
        "radio_chip_family",
        "clear_daemon_feed",
        "daemon_feed",
        "daemon_set",
        "high_power_state",
        "set_high_power",
    )),
    ("service_daemon_params", "DaemonParamsMixin", "service_lifecycle_ops", "LifecycleOpsMixin", (
        "apply_daemon_params",
        "daemon_params_view",
        "reset_daemon_params",
        "save_daemon_params",
    )),
    ("service_gps", "GpsOpsMixin", "service_params", "ParamsConfigMixin", (
        "gps_consumers_running",
        "gps_liveness_blockers",
        "gps_monitor",
        "gps_nmea",
        "gps_settings",
        "gps_view",
        "legacy_gps_values",
        "set_gps",
    )),
    ("service_gps", "GpsOpsMixin", "services", "ControllerService", (
        "gps_enabled_for",
        "gps_owner_stack",
        "gps_plan",
        "optional_role",
        "refresh_gps_auto",
    )),
    # The admission group has no public method: its private methods are listed.
    ("service_admission", "AdmissionOpsMixin", "services", "ControllerService", (
        "_acquire_key",
        "_admission_guard",
        "_admit",
        "_admit_raw",
        "_admit_release",
        "_held_counts",
        "_keys_guard",
        "_lifecycle_guard",
        "_lifecycle_lock_keys",
        "_operation_bands",
        "_operation_resource_keys",
        "_operation_source_paths",
        "_source_operation_guard",
        "_web_source_precheck",
    )),
    ("service_jobs", "JobsOpsMixin", "service_lifecycle_ops", "LifecycleOpsMixin", (
        "active_jobs",
        "cap_controller_logs",
        "cap_start_logs",
        "log_running",
        "log_tail",
        "logs",
        "prune_logs",
        "spawn_start_job",
        "spawn_web_job",
    )),
    ("service_stop", "StopOpsMixin", "service_lifecycle_ops", "LifecycleOpsMixin", (
        "owner_stop_commands",
        "owner_stops",
        "restart",
        "stop",
        "stop_dependents",
    )),
    ("service_build", "BuildOpsMixin", "service_lifecycle_ops", "LifecycleOpsMixin", (
        "build",
        "build_inputs_path",
        "build_inputs_text",
        "fetched_artifacts_present",
        "install_blocker",
        "is_built",
        "run_params_for",
        "test",
        "unbuilt_build_deps",
        "unbuilt_components",
    )),
    ("service_gps", "GpsOpsMixin", "service_lifecycle_ops", "LifecycleOpsMixin", (
        "_gps_feed_admission",
        "_gps_feed_ready",
        "_gps_marker_is_current",
        "gps_block",
        "gps_feed_state",
    )),
    ("service_daemon", "DaemonOpsMixin", "service_lifecycle_ops", "LifecycleOpsMixin", (
        "_active_bands_of",
        "_band_used_by_others",
        "_daemon_arbitrated_bands",
        "_daemon_claimed_bands",
        "_daemon_failure_reason",
        "_daemon_pids_for_band",
        "_daemon_radio_modes",
        "_direct_radio_owners",
        "_ensure_daemon",
        "_verify_band_up",
    )),
    ("service_overview", "OverviewOpsMixin", "service_lifecycle_ops", "LifecycleOpsMixin", (
        "_band_entries",
        "_client_interfaces",
        "_component_booting",
        "_daemon_installed",
        "_declared_bands",
        "_radio_competitors",
        "daemon_channel",
        "daemon_channel_scan",
        "daemon_socket_line",
        "daemon_view",
        "dash_signature",
        "radio_overview",
        "stack_running",
        "stray_daemons",
    )),
    ("service_deps", "DepsGatesMixin", "service_params", "ParamsConfigMixin", (
        "gui_fallback_active",
        "gui_skipped_stack",
        "gui_unavailable_components",
        "install_dep_gate",
        "missing_system_deps",
        "system_deps",
    )),
    ("service_restart_marker", "RestartMarkerMixin", "service_params", "ParamsConfigMixin", (
        "_restart_marker_target",
        "active_config_consumer",
        "restart_marker_payload",
        "restart_required",
        "restart_required_stacks",
    )),
    ("service_meshcore", "MeshcoreModeMixin", "service_params", "ParamsConfigMixin", (
        "_controller_secret",
        "_meshcore_inst",
        "_meshcore_running_role",
        "meshcore_identity_candidates",
        "meshcore_identity_guard",
        "meshcore_mode",
        "meshcore_mode_display",
        "meshcore_position",
        "meshcore_running_mode",
    )),
    ("service_identity", "IdentityMixin", "service_params", "ParamsConfigMixin", (
        "_IDENTITY_PLACEHOLDERS",
        "_identity_bundle_key",
        "_identity_cmd",
        "_identity_config_hints",
        "_identity_field",
        "_identity_fields",
        "_identity_note",
        "_is_identity_placeholder",
        "_materialize_inherited_identity",
        "effective_identity",
        "enforce_identity",
        "identity_resolution",
        "inheritable_global",
        "operator_callsign_correction",
        "operator_callsign_legacy",
        "set_operator_identity",
    )),
    ("service_config_files", "ConfigFilesMixin", "service_params", "ParamsConfigMixin", (
        "_open_source_parent",
        "_read_contained",
        "_read_source_base",
        "_resolve_config_dest",
        "_write_source_config",
        "write_config_files",
    )),
]


@pytest.mark.parametrize("new, new_cls, old, old_cls, names", SPLITS)
def test_a_split_group_lives_on_its_own_mixin(new, new_cls, old, old_cls, names):
    moved = vars(getattr(importlib.import_module(f"lhpc.core.{new}"), new_cls))
    stayed = vars(getattr(importlib.import_module(f"lhpc.core.{old}"), old_cls))
    assert ([n for n in names if n not in moved], [n for n in names if n in stayed]) == ([], [])


def test_the_table_covers_the_whole_family():
    # Every module of the family has a budget, and the table names no other file: a new mixin
    # without an entry fails here, and so does an entry removed while its module stays.
    assert family((CORE / "services.py").read_text()) == set(BUDGETS)


@pytest.mark.parametrize("source, missing, extra", [
    ("from .service_base import X\nfrom .service_new import Y\n", {"service_new.py"}, set()),
    ("from .service_base import X\n", set(), set()),
])
def test_an_unbudgeted_mixin_or_a_removed_entry_breaks_the_equality(source, missing, extra):
    # Negative fixture for the completeness rule (a new invariant: no parent-red exists).
    table = {"services.py", "service_base.py", "service_gone.py"}
    found = family(source)
    assert (found - table, table - found) == (missing, {"service_gone.py"} | extra)


@pytest.mark.parametrize("name", sorted(BUDGETS))
def test_service_family_within_budget(name):
    lines, public = measure((CORE / name).read_text())
    max_lines, max_public = BUDGETS[name]
    assert lines <= max_lines and public <= max_public, (
        f"{name}: {lines} lines / {public} public methods, budget {max_lines} / {max_public}")


def test_measure_counts_lines_and_only_public_methods_of_classes():
    # Negative/positive fixture for the counter itself (a new invariant: no parent-red exists).
    source = ("def top():\n    pass\n"
              "class A:\n    def run(self):\n        pass\n    def _helper(self):\n        pass\n"
              "    async def fetch(self):\n        pass\n")
    assert measure(source) == (9, 2)
