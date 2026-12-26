"""Managed Firewall — pure model layer.

TWO-HASH TRUTH MODEL. Three states exist and one hash cannot represent them:
the operator's firewall-relevant INTENT (derived from lhpc config, unprivileged), the
root-resolved ACCEPTED MODEL of the `inet lhpc` table (adds the persisted installation
ownership ID and transition-preservation scopes — root side), and
the LIVE table in the kernel. This module owns the UNPRIVILEGED half: the strict, versioned
CANDIDATE the controller renders and the root helper consumes as *data only*. The candidate's
schema, its validator and its canonical `intent_hash` have ONE home, the stdlib-only helper
(firewall_helper.py), imported below. The candidate deliberately CANNOT express nftables
structure — ownership ID, table/chain names, hooks, priorities, policies or rule ordering are
unknown fields to that validator and are injected exclusively by the root-owned helper. A matching `intent_hash`
never proves live rules match; a matching live table never proves it corresponds to the
current saved intent — the receipt carries both hashes so each side checks its own.
"""

from __future__ import annotations

import hashlib
import os
import re

# Live receipt freshness window (seconds, CLOCK_BOOTTIME). ~3 checker periods (60s): a couple
# of missed ticks is tolerated, a stale/absent checker is not (the receipt ages out -> Live ✗).
FRESH_WINDOW_S = 200

# Bounded wait (seconds) the nginx boot gate gives the firewall loader to produce a valid
# current-boot receipt before falling back to a loopback-only listener.
BOOT_GATE_WAIT_S = 20

# ONE home, the packaged helper's (it imports nothing from lhpc; root runs its installed copy): the
# candidate schema + protocol versions, the row caps, the validator and the canonical intent hash the
# console checks a candidate with, the bound of the root-written snapshot the gates read as applied
# evidence (the helper refuses an apply whose snapshot or journal would exceed it, so no valid apply
# hits this reader's bound), and the model hash the controller recomputes over a snapshot before
# trusting it. A controller/helper protocol mismatch is surfaced as "setup/update required" and fails
# closed.
from .firewall_helper import (  # noqa: E402,F401
    ANSWER_END,
    CANDIDATE_SCHEMA,
    MAX_CIDRS,
    MAX_ENDPOINTS,
    MAX_EXTRA_ALLOW,
    MAX_PROXY_INGRESS,
    MAX_SNAPSHOT_BYTES,
    NOT_NOW,
    PROTOCOL_VERSION,
    _is_int,
    _ports,
    canonical_intent,
    intent_hash,
    model_hash,
    record_hash,
    validate_candidate,
)
from .firewall_helper import _overlap as _scopes_overlap  # noqa: E402,F401

# Released helpers whose receipts and snapshots count like those of the helper this LHPC ships (its
# `integration_rev`): the one of LHPC 0.16.12 to 0.16.15. It has no request socket.
COMPATIBLE_HELPER_REVS = ("b6cc40704d2f330870d503a2ad15985ec341edb6bc39b6a6ed103be27a4b4795",)


def scope_covers(protector: dict, listener: dict) -> bool:
    """Does `protector` cover the ENTIRE `listener` scope? DIRECTIONAL — coverage, not overlap.

    `_scopes_overlap` must never be used for this: it treats ipv4-vs-dual and
    concrete-vs-wildcard as a match, so an IPv4-only rule would "prove" a dual listener safe and
    a rule for one address would "prove" a wildcard listener safe. Both are false negatives for
    reachability, i.e. a green badge on a port that is still reachable.

    Coverage requires: same proto, the listener's port inside the protector's port(s), the
    protector's family to CONTAIN the listener's, and the protector's address to contain the
    listener's (a wildcard protector covers a concrete listener; a concrete protector never covers
    a wildcard one).

    IPv6 wildcard caveat: `tcp_listeners()` reads /proc/net/tcp and /proc/net/tcp6 and tags each
    record ipv4 or ipv6 — never dual. A socket bound `::` with the default bindv6only=0 also
    accepts IPv4 while appearing only as one ipv6 record, so an ipv6 protector would wrongly
    cover it. A wildcard IPv6 listener therefore demands a DUAL protector."""
    if protector.get("proto") != listener.get("proto"):
        return False
    lo, hi = _ports(protector)
    if not (_is_int(listener.get("port")) and lo <= listener["port"] <= hi):
        return False
    pf, lf = protector.get("family"), listener.get("family")
    la = listener.get("addr") or "*"
    if lf == "ipv6" and la == "*":
        # `::` accepts IPv4 too; only dual protection covers both halves.
        if pf != "dual":
            return False
    elif pf != "dual" and pf != lf:
        return False
    # Same normalisation the siblings use (_scopes_overlap / firewall_helper): a missing addr
    # means the wildcard, not "matches nothing".
    pa = protector.get("addr") or "*"
    return pa == "*" or pa == la


def firewall_verified(status) -> bool:
    """True when a firewall status (`firewall_status()`) shows the integration installed, the applied
    intent equal to the saved one and the live ruleset verified. Absent, setup required, no receipt,
    changes pending, live missing, update required and switched off are all False, and so is no status at all."""
    return bool(status and status.get("installed") and status.get("config_ok") and status.get("live_ok")
                and not (status.get("candidate") or {}).get("off"))


# --- root artifact renderers (FW-3) ----------------------------------------------------------
# The controller RENDERS everything root will run — helper source, five systemd units, the
# first-install/apply script and the reset script — and never executes any of it. The helper
# source is the packaged lhpc/core/firewall_helper.py byte-for-byte (its tests run in-repo;
# root runs the installed root-owned copy). Unit constraints: host
# network namespace (NEVER PrivateNetwork/NetworkNamespacePath — nft must see the real
# firewall), CAP_NET_ADMIN-only, RuntimeDirectoryPreserve=yes (a completed oneshot must not
# take the receipt directory with it), loader ordered after nftables.service and before
# network-pre.target, and no foreign unit is ever enabled/modified/owned.

# Advanced relocation knob for sandboxes/simulators: $LHPC_FW_PATH_PREFIX prepends a
# directory to the host-global firewall paths so the REAL freshness/receipt logic runs
# against relocated files. Captured at import. Unset (production, always) leaves every
# value byte-identical to the literals below.
_PFX = os.environ.get("LHPC_FW_PATH_PREFIX", "")

HELPER_DEST = _PFX + "/etc/lhpc/firewall-helper"
CANDIDATE_DEST = _PFX + "/etc/lhpc/firewall.candidate.json"
META_DEST = _PFX + "/etc/lhpc/firewall.meta.json"
SNAPSHOT_DEST = _PFX + "/etc/lhpc/firewall.snapshot.json"
TRANSITION_DEST = _PFX + "/etc/lhpc/firewall.transition.json"
JOURNAL_DEST = _PFX + "/etc/lhpc/firewall.journal.json"
LOCK_DEST = _PFX + "/etc/lhpc/.firewall.lock"
LOADER_UNIT = "lhpc-firewall.service"
CHECKER_UNIT = "lhpc-firewall-check.service"
CHECKER_TIMER = "lhpc-firewall-check.timer"
REQUEST_SOCKET_UNIT = "lhpc-firewall-request.socket"
REQUEST_UNIT = "lhpc-firewall-request@.service"
REQUEST_SOCKET = _PFX + "/run/lhpc-firewall/request.sock"
RECEIPT_PATH = _PFX + "/run/lhpc-firewall/check.json"

_SANDBOX = """\
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
ReadWritePaths=/etc/lhpc /run/lhpc-firewall
CapabilityBoundingSet=CAP_NET_ADMIN
RestrictAddressFamilies=AF_NETLINK AF_UNIX AF_INET AF_INET6
RestrictNamespaces=true
LockPersonality=true
SystemCallArchitectures=native
RuntimeDirectory=lhpc-firewall
RuntimeDirectoryMode=0755
RuntimeDirectoryPreserve=yes
"""


def helper_source() -> str:
    """The exact bytes to install as /etc/lhpc/firewall-helper (root:root 0755)."""
    from pathlib import Path
    return (Path(__file__).parent / "firewall_helper.py").read_text()


def integration_rev() -> str:
    """Full SHA-256 of the packaged helper source — the EXPECTED installed-helper revision. The
    installed helper stamps its OWN source hash into every receipt/snapshot; Live is green only for
    this one and the released ones `rev_ok` names, so any other helper left by an lhpc update reads
    'setup/update required' until re-applied. TRAILING newlines are stripped before hashing: the
    apply-script heredoc that installs the helper appends a newline, so the on-disk file differs
    from `helper_source()` by one trailing byte — normalising makes the two sides match while still
    detecting any semantic change to the helper."""
    return hashlib.sha256(helper_source().rstrip("\n").encode("utf-8")).hexdigest()


def rev_ok(rev) -> bool:
    """A receipt or snapshot of the helper this LHPC ships, or of a released one that counts like it."""
    return rev == integration_rev() or rev in COMPATIBLE_HELPER_REVS


def render_loader_unit() -> str:
    return f"""\
# LoRaHAM Pi Control managed-firewall LOADER — root-owned lhpc artifact (generated).
# Runs AFTER a foreign nftables.service (its `flush ruleset`, if any, finishes first —
# ordering only: lhpc never enables, modifies or takes ownership of that unit) and BEFORE
# network-pre.target, systemd's intended firewall barrier. The lingering user manager is
# NOT ordered against this — the controller's listener gate covers that case (the verified
# invariant is "no lhpc-managed non-loopback listener before a valid current-boot receipt").
[Unit]
Description=LoRaHAM Pi Control firewall loader (lhpc-owned table only)
DefaultDependencies=no
After=local-fs.target nftables.service
Wants=network-pre.target
Before=network-pre.target shutdown.target
Conflicts=shutdown.target
RequiresMountsFor=/etc/lhpc

[Service]
Type=oneshot
ExecStart={HELPER_DEST} load
# HOST network namespace is MANDATORY: nft must program the Pi's real firewall. Never add
# PrivateNetwork= or NetworkNamespacePath= here.
{_SANDBOX}
[Install]
WantedBy=multi-user.target
"""


def render_checker_unit() -> str:
    return f"""\
# LoRaHAM Pi Control managed-firewall CHECKER — root-owned lhpc artifact (generated).
# Verifies the LIVE inet lhpc table against the accepted snapshot (normalized semantic
# comparison) and writes the receipt to /run/lhpc-firewall/check.json. It NEVER re-applies
# rules on drift — it reports; reapplication stays an explicit operator sudo action.
# RuntimeDirectoryPreserve keeps the receipt directory across completed oneshot runs; only
# reboot clears it, which is exactly the freshness lifetime the receipt claims.
[Unit]
Description=LoRaHAM Pi Control firewall live check
After=local-fs.target

[Service]
Type=oneshot
ExecStart={HELPER_DEST} check
# HOST network namespace is MANDATORY (see loader unit).
{_SANDBOX}"""


def render_checker_timer() -> str:
    return f"""\
# LoRaHAM Pi Control managed-firewall check TIMER — root-owned lhpc artifact (generated).
[Unit]
Description=Periodic LoRaHAM Pi Control firewall live check

[Timer]
OnBootSec=60
OnUnitActiveSec=60
AccuracySec=15
Unit={CHECKER_UNIT}

[Install]
WantedBy=timers.target
"""


def render_request_socket(uid: int) -> str:
    return f"""\
# LoRaHAM Pi Control managed-firewall REQUEST socket — root-owned lhpc artifact (generated).
# LHPC sends its saved rules here as data; each request runs the installed helper once. No process
# runs between requests. Only the user it was installed for, and root, may connect.
[Unit]
Description=LoRaHAM Pi Control firewall requests

[Socket]
ListenStream={REQUEST_SOCKET}
SocketUser={uid}
SocketMode=0600
Accept=yes
MaxConnections=4
RemoveOnStop=yes

[Install]
WantedBy=sockets.target
"""


def render_request_unit(uid: int) -> str:
    return f"""\
# LoRaHAM Pi Control managed-firewall REQUEST handler — root-owned lhpc artifact (generated).
[Unit]
Description=LoRaHAM Pi Control firewall apply on request
CollectMode=inactive-or-failed

[Service]
Type=oneshot
ExecStart={HELPER_DEST} request {uid}
TimeoutStartSec=120
SuccessExitStatus=66 75
StandardInput=socket
StandardOutput=socket
StandardError=journal
# HOST network namespace is MANDATORY (see loader unit).
{_SANDBOX}"""


def _sh_heredoc(name: str, content: str) -> str:
    """Quoted-delimiter heredoc — content is written verbatim, nothing expands."""
    return f"cat > \"$TMP\" <<'LHPC_EOF_{name}'\n{content}\nLHPC_EOF_{name}\n"


def render_apply_script(candidate_json: str, uid: int | None = None) -> str:
    """The ONE operator command (`sudo bash .../firewall-apply.sh`). Idempotent: installs or
    refreshes the root-owned helper + units (mktemp+mv, symlink-refusing), enables loader and
    timer on FIRST install, copies the candidate to a root-owned path, then delegates the
    entire firewall mutation to the INSTALLED helper (a mutable checkout script is never the
    thing executing nft — plan 6c). Runs an immediate check at the end."""
    uid = os.getuid() if uid is None else uid            # who may ask: the user this script is rendered by
    units = ((LOADER_UNIT, render_loader_unit()), (CHECKER_UNIT, render_checker_unit()),
             (CHECKER_TIMER, render_checker_timer()),
             (REQUEST_SOCKET_UNIT, render_request_socket(uid)), (REQUEST_UNIT, render_request_unit(uid)))
    lines = [
        "#!/usr/bin/env bash",
        "# lhpc managed-firewall APPLY (generated — regenerate via the console or",
        "# `lhpc firewall --script`). Installs/refreshes ROOT-OWNED lhpc artifacts and applies",
        "# the current candidate through the installed helper. It never edits, overwrites,",
        "# renames or deletes any pre-existing firewall configuration of yours.",
        "set -euo pipefail",
        "umask 022    # LHPC, not root, reads what this run and the helper make: not the caller's umask",
        'if [ "$(id -u)" -ne 0 ]; then echo "run with sudo" >&2; exit 10; fi',
        'command -v nft >/dev/null || { echo "nftables is not installed (sudo apt install -y nftables)" >&2; exit 11; }',
        "install -d -m 0755 /etc/lhpc    # also opens a folder that an earlier run made under a strict umask",
        "install_file() {  # $1 dest  $2 mode   (content on stdin via $TMP)",
        '\tif [ -e "$1" ] && [ ! -f "$1" ]; then echo "refusing: $1 is not a regular file" >&2; exit 12; fi',
        '\tchmod "$2" "$TMP"; mv -f "$TMP" "$1"',
        "}",
    ]
    # TRANSACTIONAL ORDER: install the helper + candidate, then VALIDATE-AND-APPLY through the
    # helper FIRST (set -e aborts here on any failure). Only after a proven-good apply do we
    # install and enable the boot units — so a refused/invalid apply never leaves enabled units
    # pointing at a missing/bad snapshot.
    body = ['TMP="$(mktemp /etc/lhpc/.helper.XXXXXX)"',
            _sh_heredoc("HELPER", helper_source()),
            f'install_file {HELPER_DEST} 0755',
            'TMP="$(mktemp /etc/lhpc/.cand.XXXXXX)"',
            _sh_heredoc("CANDIDATE", candidate_json),
            f"install_file {CANDIDATE_DEST} 0644",
            f"{HELPER_DEST} apply {CANDIDATE_DEST}"]     # validates+loads; aborts on failure
    for name, content in units:
        body += [f'TMP="$(mktemp /etc/systemd/system/.{name}.XXXXXX)"',
                 _sh_heredoc(re.sub(r"[.@-]", "_", name), content),
                 f"install_file /etc/systemd/system/{name} 0644"]
    body += [
        "systemctl daemon-reload",
        f"systemctl enable {LOADER_UNIT} {CHECKER_TIMER} {REQUEST_SOCKET_UNIT} >/dev/null",
        f"systemctl start {CHECKER_TIMER}",
        f"systemctl restart {REQUEST_SOCKET_UNIT}",
        f"{HELPER_DEST} check || true",
        'echo "apply finished — the console shows the verified state after the next refresh"',
    ]
    return "\n".join(lines + body) + "\n"


def render_cleanup_script() -> str:
    """Transition cleanup: re-applies the accepted settings WITHOUT transition preservation,
    producing the final model and clearing the transition record. The helper takes them from its
    snapshot; a helper of an older release reads the file named here."""
    return "\n".join([
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        'if [ "$(id -u)" -ne 0 ]; then echo "run with sudo" >&2; exit 10; fi',
        f"{HELPER_DEST} apply {CANDIDATE_DEST} --cleanup",
        f"{HELPER_DEST} check || true",
    ]) + "\n"


def render_reset_script() -> str:
    """Exact undo: the helper removes the OWNED table + lhpc data (ownership-proven), then
    this script disables and removes only lhpc's own units and artifacts. Foreign files,
    tables, units and enabled-states are untouched — by construction nothing here names
    anything that is not lhpc's.

    Fail-closed on an untrusted helper: ownership + nftables verification lives ONLY in the
    trusted root helper — never duplicated in Bash. If the installed helper is missing, a
    symlink/non-regular file, not root-owned, or not executable, the reset REFUSES and tells the
    operator to regenerate/reinstall the current helper (run the apply script) and then reset —
    so a live owned table is removed by the proven code path, never stranded. The `/etc/lhpc`
    directory is emptied of KNOWN lhpc files only, then removed WITH rmdir (any unexpected
    foreign file left there is preserved, not blindly recursively deleted)."""
    # Every file lhpc itself writes under /etc/lhpc — nothing else lives here by design.
    lhpc_files = [HELPER_DEST, CANDIDATE_DEST, META_DEST, SNAPSHOT_DEST,
                  TRANSITION_DEST, JOURNAL_DEST, LOCK_DEST]
    units = [REQUEST_SOCKET_UNIT, CHECKER_TIMER, CHECKER_UNIT, LOADER_UNIT]
    lines = [
        "#!/usr/bin/env bash",
        "# lhpc managed-firewall RESET (generated). Removes ONLY lhpc-owned artifacts.",
        "set -euo pipefail",
        'if [ "$(id -u)" -ne 0 ]; then echo "run with sudo" >&2; exit 10; fi',
        # The trusted helper MUST be present as a regular, root-owned, executable file — it is the
        # only code that proves table ownership and removes it. Anything else -> REFUSE (never
        # duplicate ownership/nft logic in Bash, never delete state we cannot prove is ours).
        f'if [ -f {HELPER_DEST} ] && [ ! -L {HELPER_DEST} ] && [ -O {HELPER_DEST} ] '
        f'&& [ -x {HELPER_DEST} ]; then',
        # No automatic request may come in between: the socket goes first.
        f'\tif [ -e "/etc/systemd/system/{REQUEST_SOCKET_UNIT}" ]; then systemctl disable --now {REQUEST_SOCKET_UNIT}; fi',
        f'\t{HELPER_DEST} reset',
        'else',
        '\techo "refusing: the trusted firewall-helper is missing or untrusted —" >&2',
        '\techo "reinstall the current helper: run lhpc firewall --script and, only if it succeeds, firewall-apply.sh; then run this reset" >&2',
        '\texit 13',
        'fi',
        # Disable+remove ONLY units whose files exist; a genuine disable failure is surfaced
        # (set -e), while an absent unit is simply skipped (never a spurious failure).
        f'for u in {" ".join(units)}; do',
        '\tif [ -e "/etc/systemd/system/$u" ]; then',
        '\t\tsystemctl disable --now "$u"',
        '\t\trm -f "/etc/systemd/system/$u"',
        '\tfi',
        'done',
        f'rm -f "/etc/systemd/system/{REQUEST_UNIT}"',       # a template: nothing to disable
        "systemctl daemon-reload",
        # Remove KNOWN lhpc files, then rmdir the dir — rmdir removes it ONLY if empty, so any
        # unexpected foreign file left under /etc/lhpc is preserved rather than blindly nuked.
        f'rm -f {" ".join(lhpc_files)}',
        'rmdir /etc/lhpc 2>/dev/null || true',
        "rm -rf /run/lhpc-firewall",
        'echo "lhpc firewall integration removed — your own firewall configuration is exactly as before"',
    ]
    return "\n".join(lines) + "\n"


# ---- candidate rows per instance ----

def instance_port(port: int, inst) -> int:
    """An instance's port for the base `port`: Instance.port (its saved base, else `port`, + 133 x (n - 1) on rN;
    r1 and the template: no step); refused outside 1024..65535 and above r64."""
    from .commands import TEMPLATE
    return (inst or TEMPLATE).port(port)


def instance_eid(comp_id: str, static_port, inst) -> str:
    """The row id: `<component>-<rid>.tcp-<base>` for an instance, `<component>.tcp-<base>` for the template's."""
    if inst is not None and inst.rid:
        return f"{comp_id}-{inst.rid}.tcp-{static_port}"
    return f"{comp_id}.tcp-{static_port}"


def base_id(eid: str) -> str:
    """The base id of an instance row's id: `<component>-<rid>.tcp-<base>` -> `<component>.tcp-<base>`."""
    # imported here, not at the top: the image's first-boot copy has only this file and the helper
    from . import commands
    return re.sub(rf"-{commands.RID_PATTERN}(\.tcp-\d+)$", r"\1", eid)


def endpoint_rows(stack, bands, resolve, selected, paths=None) -> list:
    """The candidate rows of one endpoint, for each instance of the stack (`commands.stack_instances`).
    `resolve(band, inst)` is the endpoint's scope, asked on the instance's radio's band when the radio list has that
    radio, else on each band. Equal scopes share one row: band-agnostic (band="") when all are equal, else each row
    carries its band. A loopback scope without `deny` gives no row. A tick on the base id selects every instance's
    row."""
    from . import commands, radios
    rows, on = [], {r.id: r.band for r in radios.load(paths).radios} if paths is not None else {}
    for inst in commands.stack_instances(stack, paths):
        per_scope = {}
        for band in ([on[inst.rid]] if commands.own_rid(inst) in on else bands):   # a listed radio: its band
            sc = resolve(band, inst)
            if sc["loopback"] and not sc["deny"]:
                continue
            stup = (sc["proto"], sc["family"], sc["addr"], sc["port"],      # every field a row carries
                    tuple(sorted(sc["allow_cidrs"])), sc["deny"], sc.get("auth", "none"))
            per_scope.setdefault(stup, (band, sc))
        band_agnostic = len(per_scope) <= 1
        for band, sc in per_scope.values():
            key = sc["id"]
            rows.append({"id": key, "proto": sc["proto"], "family": sc["family"],
                         "addr": sc["addr"], "port": sc["port"], "allow_cidrs": sc["allow_cidrs"],
                         "selected": key in selected or base_id(key) in selected,
                         "deny_default": sc["deny"], "auth": sc.get("auth", "none"),
                         "band": "" if band_agnostic else band})
    return rows
