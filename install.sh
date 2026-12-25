#!/usr/bin/env bash
#
# LoRaHAM Pi Control — controller INSTALLER (initial bootstrap only).
#
# Installs a NEW self-hosted LHPC controller deployment so that `lhpc` is usable:
#
#   <target>/                     runtime root (config/ state/ logs/ …)
#   <target>/src/loraham-pi-control   LHPC's own checkout (clone of main)
#   <target>/venv/lhpc                the venv, OUTSIDE the checkout
#
# It ONLY performs a fresh install. It is NOT an updater, repair or stack-installer.
# Update an existing controller with `lhpc self-update`; install/repair the managed web +
# one-click updater units on an existing controller with `lhpc self-update --repair-integration`.
#
# Usage:  ./install.sh [--target <dir>] [--no-service] [--no-path]
#
# Runs as your normal user — no root, no sudo. It refuses unsafe targets, foreign command
# links / systemd units, and any existing checkout, and rolls back on a mid-install failure.

set -euo pipefail
: "${USER:=$(id -un)}"   # $USER can be unset in minimal envs (systemd/su); bind it so set -u never aborts.
umask 077          # everything this script creates is owner-only (0700/0600).

# --------------------------------------------------------------------------- fixed inputs
readonly REPO_URL="https://github.com/makrohard/loraham-pi-control.git"   # canonical, fixed
readonly BRANCH="main"                                                    # supported, fixed

TARGET_DIR="${HOME}/loraham-pi-control"
WITH_SERVICE=1
LINK_PATH=1
SERVICE_UP=0
WEB_ANSWERS=0
BOOT_RESTORE_ENABLE_FAILED=0
HTTPS_UP=0
MANUAL_STEPS=""          # mandatory operator commands, printed as ONE block at the very bottom
ROLLBACK_ARMED=0
TARGET_CHECKED=0         # the root was there, and "Target safety" let in what it holds
DOC_LINKS="docs README.md"   # bootstrap's links into src/, without those that were there before
TARGET_CREATED=0         # this run made the root
CREATED_LINK=""
CREATED_UNITS=""

usage() {
	cat <<'EOF'
LoRaHAM Pi Control — controller installer (INITIAL install only).

Usage:
  ./install.sh [--target <dir>] [--no-service] [--no-path]

  --target <dir>  where to install (default: ~/loraham-pi-control)
  --no-service    do not install/enable the web-console + updater systemd units
  --no-path       do not symlink `lhpc` into ~/.local/bin
  -h, --help      show this help

Installs a fresh self-hosted controller from the canonical repository (branch `main`).
Refuses unsafe targets, foreign integration, and existing checkouts; rolls back on failure.

For an EXISTING controller: update with `lhpc self-update`; (re)install the managed
web console + one-click updater with `lhpc self-update --repair-integration`.
EOF
	exit "${1:-0}"
}

die()  { printf 'ERR  %s\n' "$*" >&2; exit 1; }
note() { printf 'OK   %s\n' "$*"; }
warn() { printf 'WARN %s\n' "$*" >&2; }
step() { printf '\n==> %s\n' "$*"; }
no_symlink() { [ ! -L "$1" ] || die "${2:-$1} is a symlink — refusing (controller paths must not be symlinks)."; }
# The names in folder $1, each with a "/" behind it. It fails when reading stops half-way (a glob just ends there), and
# without the right to look at what is in it (-x): then a link there would not be seen as one.
names_in() { [ -x "$1" ] && find "$1" -mindepth 1 -maxdepth 1 -printf '%f/'; }
# Is this name in state/ a managed stack's app data, or an instance's (r1 to r99)?
app_data() { case " $APP_DATA " in *" state/$1 "*) return 0 ;; esac; case "$1" in r[1-9]|r[1-9][0-9]) return 0 ;; esac; return 1; }

while [ $# -gt 0 ]; do
	case "$1" in
		--target)      TARGET_DIR="${2:?--target needs a directory}"; shift 2 ;;
		--no-service)  WITH_SERVICE=0; shift ;;
		--no-path)     LINK_PATH=0; shift ;;
		-h|--help)     usage 0 ;;
		*)             die "unknown argument: $1 (try --help)" ;;
	esac
done

# --------------------------------------------------------------------------- target resolution
# Expand a leading tilde; make absolute WITHOUT creating anything or following symlinks.
if [ "$TARGET_DIR" = "~" ]; then
	TARGET_DIR="$HOME"
elif [ "${TARGET_DIR#\~/}" != "$TARGET_DIR" ]; then
	TARGET_DIR="${HOME}/${TARGET_DIR#\~/}"
fi
case "$TARGET_DIR" in /*) ;; *) TARGET_DIR="${PWD}/${TARGET_DIR}" ;; esac
# collapse a trailing slash (but keep "/")
TARGET_DIR="${TARGET_DIR%/}"; [ -n "$TARGET_DIR" ] || TARGET_DIR="/"
# every lhpc call below works on THIS root (bootstrap, identity, the HTTPS setup), never the default one
export LHPC_RUNTIME_ROOT="$TARGET_DIR"

HOME_ABS="$(cd "$HOME" && pwd -P)"
readonly CHECKOUT="${TARGET_DIR}/src/loraham-pi-control"
readonly VENV="${TARGET_DIR}/venv/lhpc"
# The `lhpc` command printed for the operator to run later in their own shell: it names this root
# unless it is the default one. No quoting needed: "Target safety" below refuses any root outside
# [A-Za-z0-9._/-] before anything is printed.
LHPC="lhpc"; [ "$LINK_PATH" -eq 1 ] || LHPC="${VENV}/bin/lhpc"
[ "$TARGET_DIR" = "${HOME%/}/loraham-pi-control" ] || LHPC="LHPC_RUNTIME_ROOT=${TARGET_DIR} ${LHPC}"
readonly LOCAL_BIN="${HOME}/.local/bin"
readonly LOCAL_BIN_LINK="${LOCAL_BIN}/lhpc"
readonly UNIT_DIR="${HOME}/.config/systemd/user"
readonly WEB_UNIT="${UNIT_DIR}/lhpc-web.service"
readonly HELPER_UNIT="${UNIT_DIR}/lhpc-selfupdate.service"
readonly PATH_UNIT="${UNIT_DIR}/lhpc-selfupdate.path"
readonly NGINX_UNIT="${UNIT_DIR}/lhpc-nginx.service"
readonly RESTART_UNIT="${UNIT_DIR}/lhpc-nginx-restart.service"
readonly RESTART_PATH_UNIT="${UNIT_DIR}/lhpc-nginx-restart.path"
readonly BOOT_RESTORE_UNIT="${UNIT_DIR}/lhpc-boot-restore.service"
readonly UNIT_REPAIR_UNIT="${UNIT_DIR}/lhpc-unit-repair.service"

# --------------------------------------------------------------------------- target safety
step "Target safety"
# 1) representable, not a protected path, no symlinked ancestor (anywhere, not just under $HOME).
case "$TARGET_DIR" in
	*[!A-Za-z0-9._/-]*) die "target path has unsafe characters — use only [A-Za-z0-9._/-]: $TARGET_DIR" ;;
esac
[ "$TARGET_DIR" != "/" ]         || die "refusing to install at /"
[ "$TARGET_DIR" != "$HOME" ]     || die "refusing to install directly at \$HOME"
[ "$TARGET_DIR" != "$HOME_ABS" ] || die "refusing to install directly at \$HOME"
_anc="$TARGET_DIR"
while :; do
	[ ! -L "$_anc" ] || die "path component is a symlink — refusing: $_anc"
	_anc="$(dirname "$_anc")"
	{ [ "$_anc" = "/" ] || [ "$_anc" = "." ]; } && break
done
# 2) freshness: absent, empty, or ONLY what a default uninstall keeps: config/, backups/, .lhpc-root,
#    profiles/, the stacks' app data under state/ (+ the doc links an older uninstall left) — ONE list, byte-identical in uninstall.sh
#    (tests/test_deploy_scripts.py asserts they match).
APP_DATA="state/graywolf state/meshcom state/meshcore state/meshcore-webui state/openhop state/meshtasticd state/reticulum state/nomadnet state/lxmd state/sideband state/meshchat"
if [ -e "$TARGET_DIR" ]; then
	no_symlink "$TARGET_DIR" "runtime root $TARGET_DIR"
	[ -d "$TARGET_DIR" ] || die "$TARGET_DIR exists and is not a directory."
	_names="$(names_in "$TARGET_DIR")" || die "$TARGET_DIR cannot be read — refusing."; _state=0
	while [ -n "$_names" ]; do
		_n="${_names%%/*}"; _names="${_names#*/}"; _e="$TARGET_DIR/$_n"
		case "$_n" in
			config|backups|.lhpc-root|profiles) no_symlink "$_e" ;;
			state) no_symlink "$_e"; _state=1 ;;
			# doc links an older default uninstall left (dangling); bootstrap re-creates them
			docs|README.md)
				[ -L "$_e" ] || die "$TARGET_DIR is not empty and not an uninstall remainder (found $_n) — refusing."
				DOC_LINKS="${DOC_LINKS/"$_n"/}" ;;
			*) die "$TARGET_DIR is not empty and not an uninstall remainder (found $_n) — refusing." ;;
		esac
	done
	if [ "$_state" -eq 1 ]; then              # by the list above: `[ -d ]` also says no when the disk fails to answer
		_names="$(names_in "$TARGET_DIR/state")" || die "$TARGET_DIR/state cannot be read — refusing."
		while [ -n "$_names" ]; do
			_n="${_names%%/*}"; _names="${_names#*/}"
			app_data "$_n" || die "$TARGET_DIR/state/$_n is not a managed stack's app data — refusing (move it aside)."
			no_symlink "$TARGET_DIR/state/$_n"
		done
	fi
	[ ! -e "${TARGET_DIR}/.git" ] || die "$TARGET_DIR is itself a git checkout — move it aside."
	TARGET_CHECKED=1
fi
# 3) refuse foreign command link / systemd units (never overwrite another deployment's integration).
if [ -e "$LOCAL_BIN_LINK" ] || [ -L "$LOCAL_BIN_LINK" ]; then
	if [ ! -L "$LOCAL_BIN_LINK" ] || [ "$(readlink "$LOCAL_BIN_LINK")" != "${VENV}/bin/lhpc" ]; then
		[ "$LINK_PATH" -eq 0 ] || die "$LOCAL_BIN_LINK already exists and is not this target's link — pass --no-path to keep it, or remove it."
	fi
fi
if [ "$WITH_SERVICE" -eq 1 ] && [ -e "$UNIT_DIR" ]; then
	no_symlink "$UNIT_DIR" "$UNIT_DIR"
	# ALL canonical units — a fresh install never overwrites ANY of them (this loop once
	# omitted the nginx-restart pair; the boot-restore addition closed that hole too).
	for _u in "$WEB_UNIT" "$HELPER_UNIT" "$PATH_UNIT" "$NGINX_UNIT" "$RESTART_UNIT" "$RESTART_PATH_UNIT" "$BOOT_RESTORE_UNIT" "$UNIT_REPAIR_UNIT"; do
		if [ -e "$_u" ] || [ -L "$_u" ]; then
			die "$_u already exists — a fresh install never overwrites systemd units. Remove it, or pass --no-service and later run: ${LHPC} self-update --repair-integration"
		fi
		[ ! -e "${_u}.d" ] || die "$(basename "$_u") has a drop-in dir (${_u}.d) — resolve it first, or pass --no-service."
	done
fi
note "target safe: $TARGET_DIR"

# --------------------------------------------------------------------------- rollback arming
# On ANY failure after this point we remove what we created: the units, the link and the root, when this run made it.
# In a root that was there only the folders that are the program's go, by the names uninstall.sh removes: config/,
# backups/, profiles/, .lhpc-root and app data stay whatever happens, and the next install and uninstall.sh take them.
rollback() {
	local ec=$?
	trap - EXIT
	# A second signal (a dropped connection sends two, people press Ctrl-C again) must not end it, nor a message to a
	# reader that is gone (`install.sh 2>&1 | tee log`: Ctrl-C ends the tee too).
	trap '' HUP INT TERM PIPE
	set +e    # every step runs, whatever fails before it: a message to a terminal that is gone (SSH dropped) too
	[ "$ROLLBACK_ARMED" -eq 1 ] || exit "$ec"
	warn "install failed (exit $ec) — rolling back what this run created"
	for _u in $CREATED_UNITS; do
		systemctl --user disable --now "${_u##*/}" >/dev/null 2>&1    # what this run started stops, while its unit file is there
		rm -f "$_u"
	done
	[ -z "$CREATED_LINK" ] || rm -f "$CREATED_LINK"
	command -v systemctl >/dev/null 2>&1 && systemctl --user daemon-reload 2>/dev/null || true
	if [ "$TARGET_CREATED" -eq 1 ]; then
		rm -rf -- "${TARGET_DIR:?}"
	elif [ "$TARGET_CHECKED" -eq 1 ]; then
		for sub in src venv logs build bin systemd; do rm -rf -- "${TARGET_DIR:?}/${sub}"; done
		for sub in $DOC_LINKS; do [ ! -L "$TARGET_DIR/$sub" ] || rm -f -- "$TARGET_DIR/$sub"; done
		# "Target safety" let only app data into state/: the rest is what this run made in it (the started console's run/
		# and locks/), which the next install and the uninstall would both refuse.
		for _e in "$TARGET_DIR"/state/* "$TARGET_DIR"/state/.[!.]* "$TARGET_DIR"/state/..?*; do
			[ -e "$_e" ] || [ -L "$_e" ] || continue
			app_data "${_e##*/}" || rm -rf -- "$_e"
		done
	fi
	warn "rollback done: the program's files are removed; in a folder that was there before, settings and app data stay."
	exit "$ec"
}
trap rollback EXIT
ROLLBACK_ARMED=1
if [ "$TARGET_CHECKED" -eq 0 ]; then
	mkdir -p "$(dirname "$TARGET_DIR")"
	mkdir "$TARGET_DIR"          # no -p: it fails where something is after all
	TARGET_CREATED=1
fi

# --------------------------------------------------------------------------- preflight
step "Preflight"
command -v git >/dev/null 2>&1 || die "git is not installed (sudo apt install git)"
PY=""
# CI's "Acquire the deploy tests' wheels" step (.github/workflows/ci.yml) copies this pick: change both together.
for cand in python3.13 python3.12 python3.11 python3; do
	command -v "$cand" >/dev/null 2>&1 && { PY="$cand"; break; }
done
[ -n "$PY" ] || die "python3 not found"
"$PY" -c 'import sys; raise SystemExit(0 if sys.version_info[:2] >= (3, 11) else 1)' \
	|| die "Python 3.11+ is required (found $("$PY" -V 2>&1))"
"$PY" -c 'import venv, ensurepip' >/dev/null 2>&1 \
	|| die "the venv module is missing (sudo apt install python3-venv)"
note "using $("$PY" -V 2>&1); target $TARGET_DIR"

# --------------------------------------------------------------------------- 1. clone (fresh)
step "1/4  Clone LHPC (${BRANCH}) — fresh, non-destructive"
mkdir -p "${TARGET_DIR}/src"
git clone --quiet --branch "$BRANCH" --single-branch "$REPO_URL" "$CHECKOUT"
note "cloned $(git -C "$CHECKOUT" rev-parse --short HEAD) on ${BRANCH}"

# --------------------------------------------------------------------------- 2. venv (outside)
step "2/4  Create the venv (outside the checkout) + install"
mkdir -p "$(dirname "$VENV")"
"$PY" -m venv --system-site-packages "$VENV"
"${VENV}/bin/python" -m pip install --quiet --upgrade pip
# The runtime dependencies and the build backend come from the lock, every file hash-checked (--ignore-installed:
# never an apt copy the system site packages offer at the locked version); LHPC itself
# without deps and without build isolation, so nothing else is fetched.
"${VENV}/bin/python" -m pip install --quiet --require-hashes --no-deps --ignore-installed -r "$CHECKOUT/requirements.txt"
"${VENV}/bin/python" -m pip install --quiet --no-deps --no-build-isolation -e "$CHECKOUT"
# waitress + cryptography are DECLARED dependencies (installed by the editable install above);
# waitress is required for productive serving (no dev-server fallback on the socket path).
"${VENV}/bin/python" -c 'import waitress, cryptography' 2>/dev/null || \
	warn "waitress/cryptography missing — reinstall the venv (both are required dependencies)."
# nginx is a REQUIRED SYSTEM dependency of the production HTTPS/mTLS webserver. LHPC never
# installs system packages itself (see docs/webserver.md, lhpc.core.deps) — detect + instruct
# in operator context. Absence does NOT abort the base install (the loopback console + radio
# stacks run without it); the production webserver is gated on it at `lhpc webserver apply`.
if command -v nginx >/dev/null 2>&1 || [ -x /usr/sbin/nginx ] || [ -x /usr/bin/nginx ]; then
	# nginx is a system daemon in /usr/sbin, which a non-login shell's PATH omits — probe the
	# canonical locations too so `curl … | bash` (or any non-login run) doesn't false-negative.
	HAVE_NGINX=1
else
	HAVE_NGINX=0
	warn "REQUIRED system dependency 'nginx' is not installed — the HTTPS/mTLS webserver stays off until you install it (exact commands repeated at the very end)."
	# Record the mandatory manual steps; they are printed as one block at the bottom so they are
	# the LAST thing on screen, not lost in the middle of the log.
	MANUAL_STEPS="$(printf '%s\n%s' \
		'sudo apt install -y nginx' \
		"${LHPC} webserver init && ${LHPC} webserver start-service   # -> https://127.0.0.1:8443/ (local: no auth)")"
fi
note "venv ready: ${VENV}"

# --------------------------------------------------------------------------- 3. bootstrap root
step "3/4  Bootstrap the runtime root"
"${VENV}/bin/lhpc" bootstrap --yes
# Durable, root-bound deployment marker (owner-only). Repair/uninstall rely on it.
printf '{"schema_version": 1, "root": "%s"}\n' "$TARGET_DIR" > "${TARGET_DIR}/.lhpc-root"
chmod 600 "${TARGET_DIR}/.lhpc-root"

# --------------------------------------------------------------------------- 3b. command link
if [ "$LINK_PATH" -eq 1 ]; then
	mkdir -p "$LOCAL_BIN"
	ln -sfn "${VENV}/bin/lhpc" "$LOCAL_BIN_LINK"
	CREATED_LINK="$LOCAL_BIN_LINK"
	note "symlinked ${LOCAL_BIN_LINK} -> ${VENV}/bin/lhpc"
	case ":${PATH}:" in
		*":${LOCAL_BIN}:"*) : ;;
		*) warn "${LOCAL_BIN} is not on PATH in this shell — open a new login shell, or run: export PATH=\"${LOCAL_BIN}:\$PATH\"" ;;
	esac
fi

# --------------------------------------------------------------------------- 4. verify identity
step "4/4  Verify controller identity"
if ! "${VENV}/bin/python" -I - <<'PYIDENT'
import sys
from lhpc.core.probes import RealSystem
from lhpc.core.services import ControllerService
v = ControllerService(system=RealSystem()).controller_identity_live()
print("     identity: %s — %s" % (v["status"], v["reason"]))
sys.exit(0 if v["status"] == "ok" else 1)
PYIDENT
then
	die "the installed controller did NOT pass identity validation (see the reason above)."
fi
note "controller identity: ok"

# --------------------------------------------------------------------------- web + updater units
if [ "$WITH_SERVICE" -eq 1 ]; then
	step "Install + enable the managed web console + one-click updater"
	if ! command -v systemctl >/dev/null 2>&1; then
		warn "systemctl not available — skipping the units (start manually with: ${LHPC} web; add one-click later with: ${LHPC} self-update --repair-integration)."
	else
		mkdir -p "$UNIT_DIR"
		# CANONICAL units come from the single renderer (byte-exact with what the integrity
		# proof expects); no heredoc duplication. The web unit blocks the user-systemd bus and
		# Wants= the .path watcher; the helper is sandboxed + declarative (no systemctl).
		# Each unit is recorded BEFORE its redirect creates it, so a render failing part-way rolls
		# back the units already written and the empty file the failing redirect left.
		render_unit() {
			CREATED_UNITS="$CREATED_UNITS $2"
			"${VENV}/bin/python" -m lhpc.core.updater_units render "$1" "$TARGET_DIR" "$CHECKOUT" "$VENV" > "$2"
		}
		render_unit lhpc-web.service           "$WEB_UNIT"
		render_unit lhpc-selfupdate.service    "$HELPER_UNIT"
		render_unit lhpc-selfupdate.path       "$PATH_UNIT"
		render_unit lhpc-nginx.service         "$NGINX_UNIT"
		render_unit lhpc-nginx-restart.service "$RESTART_UNIT"
		render_unit lhpc-nginx-restart.path    "$RESTART_PATH_UNIT"
		render_unit lhpc-boot-restore.service  "$BOOT_RESTORE_UNIT"
		render_unit lhpc-unit-repair.service   "$UNIT_REPAIR_UNIT"
		systemctl --user daemon-reload 2>/dev/null || true
		# Enable the request watchers + the console (the .paths are also pulled up by the web unit's
		# Wants=, but enabling them makes them survive a manual `systemctl stop lhpc-web`).
		systemctl --user enable lhpc-selfupdate.path >/dev/null 2>&1 || true
		systemctl --user enable lhpc-nginx-restart.path >/dev/null 2>&1 || true
		# Boot restore: plain `enable` NEVER starts a unit (only --now would) — it simply arms
		# the next boot. Restoration itself is additionally gated on `[boot] restore` + a
		# canonical, enabled web unit, so enabling here cannot start anything today. A failure
		# here with a working user-systemd session is a REAL incomplete install — restore would
		# silently never run — so it must be unmistakable, never swallowed.
		if ! systemctl --user enable lhpc-boot-restore.service >/dev/null 2>&1; then
			warn "INCOMPLETE: could not enable lhpc-boot-restore.service — stacks will NOT auto-restart after a reboot. Fix with: systemctl --user enable lhpc-boot-restore.service  (or: ${LHPC} self-update --repair-integration)"
			BOOT_RESTORE_ENABLE_FAILED=1
		fi
		# Enable the nginx TLS front-end ONLY when nginx is installed (NOT --now: it starts once
		# LHPC has generated a proxy config via `lhpc webserver init && lhpc webserver start-service`; a
		# ConditionPathExists gates it until then). If nginx is absent the unit file is still
		# written (byte-exact canonical) but not enabled — install nginx then re-run integration.
		if [ "${HAVE_NGINX:-0}" -eq 1 ]; then
			systemctl --user enable lhpc-nginx.service >/dev/null 2>&1 || true
		else
			warn "lhpc-nginx.service written but NOT enabled (nginx missing) — after 'sudo apt install -y nginx' run: systemctl --user enable lhpc-nginx.service"
		fi
		if systemctl --user enable --now lhpc-web.service 2>/dev/null; then
			loginctl enable-linger "$USER" >/dev/null 2>&1 || warn "could not enable lingering — the service may not start before login."
			SERVICE_UP=1
			# The managed web unit serves a Unix socket (no TCP) behind nginx — NOT :8770.
			note "lhpc-web.service enabled (Waitress on a Unix socket, behind nginx); one-click self-update ready."
		else
			warn "could not start the service now (no user systemd session?). Finish after login with: systemctl --user enable lhpc-boot-restore.service && systemctl --user enable --now lhpc-web.service && loginctl enable-linger ${USER}"
		fi
		# HTTPS bring-up: when nginx is present, generate the PKI + proxy config and start the TLS
		# front-end NOW, so the console is reachable at https://127.0.0.1:8443/ (loopback OPEN, no
		# auth; remote requires a client cert) right after install — the default profile. `init`
		# is idempotent (keeps existing PKI); `start-service` validates + promotes the config and
		# starts lhpc-nginx.service. Loopback bind only — nothing is exposed to the network.
		if [ "${HAVE_NGINX:-0}" -eq 1 ]; then
			"${VENV}/bin/lhpc" webserver init >/dev/null 2>&1 || true
			if WS_OUT="$("${VENV}/bin/lhpc" webserver start-service 2>&1)"; then
				HTTPS_UP=1
				note "HTTPS front-end started: https://127.0.0.1:8443/  (local: no auth; remote: client cert required)"
			else
				warn "HTTPS front-end could not start yet: ${WS_OUT##*$'\n'}"
				MANUAL_STEPS="${LHPC} webserver init && ${LHPC} webserver start-service   # -> https://127.0.0.1:8443/ (local: no auth)"
			fi
		fi
	fi
fi

# --------------------------------------------------------------------------- done (disarm rollback)
ROLLBACK_ARMED=0
trap - EXIT

# A started unit is only a launched process: ask the console itself, for about a minute. The install is
# complete here: an interruption during the wait leaves it as it is.
if [ "$SERVICE_UP" -eq 1 ]; then
	end=$((SECONDS + 60))
	while [ "$SECONDS" -lt "$end" ]; do
		if curl -s -o /dev/null --max-time 2 --unix-socket "${TARGET_DIR}/state/run/lhpc-web.sock" http://localhost/healthz; then
			WEB_ANSWERS=1
			break
		fi
		! systemctl --user is-failed --quiet lhpc-web.service || break      # systemd gave up on it
		sleep 1
	done
	[ "$WEB_ANSWERS" -eq 1 ] || warn "the web console did not start — see the end of this output."
fi

cat <<EOF

Install complete — self-hosted controller at ${TARGET_DIR}

  CLI : $([ "$LINK_PATH" -eq 1 ] && echo "${LOCAL_BIN_LINK} (open a new shell if not yet on PATH)" || echo "${VENV}/bin/lhpc")

Next:
  ${LHPC} status              # controller row reads: identity ok
  ${LHPC} install daemon --yes && ${LHPC} build daemon
  ${LHPC} self-update         # (or one-click Update in the web console)
EOF

if [ "$SERVICE_UP" -eq 1 ] && [ "$WEB_ANSWERS" -eq 0 ]; then
	cat <<EOF

────────────────────────────────────────────────────────────────────────
The web console did NOT start.

  If system packages were installed just now, restart this machine once.
  The console then starts by itself. If it still does not start, run:
    systemctl --user status lhpc-web
    tail ${TARGET_DIR}/logs/lhpc-web.log
────────────────────────────────────────────────────────────────────────
EOF
elif [ "$HTTPS_UP" -eq 1 ] && [ "$WEB_ANSWERS" -eq 1 ]; then
	cat <<EOF

────────────────────────────────────────────────────────────────────────
The HTTPS console is RUNNING:   https://127.0.0.1:8443/
  Local access is OPEN (no client certificate); remote access requires a
  client cert and is OFF until you explicitly expose it. Your browser will
  warn about the self-signed CA on first visit — that is expected.

  Update the controller      : click "Update now" in the console (one-click), or
                               run \`${LHPC} self-update --apply\`
  Stop / start / status      : systemctl --user stop|start|status lhpc-nginx lhpc-web
  Live logs                  : journalctl --user -u lhpc-web -f
  Do NOT auto-start on boot  : systemctl --user disable lhpc-nginx lhpc-web
────────────────────────────────────────────────────────────────────────
EOF
elif [ "$SERVICE_UP" -eq 1 ]; then
	cat <<EOF

────────────────────────────────────────────────────────────────────────
The managed web service is running (behind nginx, on a Unix socket).
The HTTPS front-end at https://127.0.0.1:8443/ is not up yet — see the
commands below to finish it.

  Quick local console (no nginx): ${LHPC} web   (loopback http://127.0.0.1:8770/, non-productive)
  Live logs                     : journalctl --user -u lhpc-web -f
────────────────────────────────────────────────────────────────────────
EOF
else
	cat <<EOF

────────────────────────────────────────────────────────────────────────
The web console is NOT running (no service enabled).

  Start it manually (foreground; Ctrl-C to stop):  ${LHPC} web
  It serves:                                        http://127.0.0.1:8770/   (loopback only)

To run it as an auto-starting service WITH one-click self-update, run:
  ${LHPC} self-update --repair-integration
────────────────────────────────────────────────────────────────────────
EOF
fi

if [ "${BOOT_RESTORE_ENABLE_FAILED}" -eq 1 ]; then
	cat <<EOF

────────────────────────────────────────────────────────────────────────
INCOMPLETE INSTALL: boot auto-restore is NOT armed.
Stacks will NOT restart automatically after a reboot until you run:

  systemctl --user enable lhpc-boot-restore.service

(or repair everything in one step:  ${LHPC} self-update --repair-integration)
────────────────────────────────────────────────────────────────────────
EOF
fi

# Mandatory operator commands — ALWAYS the very last thing printed, so nothing manual is missed.
if [ -n "$MANUAL_STEPS" ]; then
	printf '\n'
	printf '========================================================================\n'
	printf 'TO FINISH SETUP — run these commands, in order:\n\n'
	printf '%s\n' "$MANUAL_STEPS" | while IFS= read -r _cmd; do printf '  %s\n' "$_cmd"; done
	printf '========================================================================\n'
fi
