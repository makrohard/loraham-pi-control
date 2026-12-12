#!/usr/bin/env bash
# doc-run.sh <doc.md> <FROM sha> <evidence dir> — runs every ```bash block of an install page, in page order, on a
# fresh guest, as a person at that machine would (docs/install-pc.md "How this page is tested").
#   DOC_RUN_SSH   the guest as an ssh command line, argv[0] = the ssh binary (e.g. "ssh -o BatchMode=yes -i key
#                 -p 2222 lhpc@127.0.0.1")
#   DOC_RUN_SOURCE  development only: a local clone holding FROM, for a FROM not on GitHub yet (the page's raw URL
#                 then reads FROM's tree copied into the guest, and the LHPC mirror is cloned from that clone)
#   DOC_RUN_HOST_ID  test seam: the file this host's machine-id is read from (default /etc/machine-id)
#   DOC_RUN_MANIFEST  test seam: the manifest whose remotes are mirrored (default lhpc/data/manifest.example.toml)
# doc-run.sh --extract-only <doc.md> <FROM sha> <evidence dir> — stage (a) only, no guest.
# Stages, each ending the run on failure before the next: (a) extract + the one stated test deviation, (b) the git
# mirrors fetched on this driver, (c) the guest is not this host, (d) the mirrors staged in the guest, (e) the blocks,
# with the apt packages and the Python wheels fetched before the first block that needs them.
# stdout's FIRST line is the verdict: DOC-RUN-OK, DOC-RUN-FAILED ..., EXTERNAL-UNAVAILABLE what=... (rc 75) or STOP
# (rc 2); only a usage error prints nothing there (the usage on stderr, rc 2). Progress goes to stderr and
# <evidence dir>/progress.log.
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=$(cd "$HERE/../.." && pwd)
RAW=https://raw.githubusercontent.com/makrohard/loraham-pi-control/main/
LHPC_REMOTE=https://github.com/makrohard/loraham-pi-control.git
CLONE_TARGET='~/loraham-pi-control/src/loraham-pi-control'
REBOOT_BOUND=1200
STAGE_T=300                                          # one stage attempt's bound, inside the guest (+10 s grace)

only=0; [ "${1-}" = --extract-only ] && { only=1; shift; }
[ $# -eq 3 ] && [[ $2 =~ ^[0-9a-f]{40}$ ]] || { echo "usage: doc-run.sh [--extract-only] <doc.md> <FROM sha, 40 hex> <evidence dir>" >&2; exit 2; }
DOC=$1 FROM=$2 EV=$3
[ ! -e "$EV/blocks" ] || { echo "STOP: $EV/blocks exists (an evidence dir of an earlier run)"; exit 2; }
mkdir -p "$EV/blocks"
say() { echo "$*" | tee -a "$EV/progress.log" >&2; }
verdict() { echo "$1"; say "$1"; }
fail() { verdict "DOC-RUN-FAILED $1"; exit "${2:-1}"; }

# (a) Extract: every ```bash block (fence lines exactly "```bash" and "```"); other fences are skipped whole.
awk -v d="$EV/blocks" '
  o { if ($0 == "```") o = 0; next }
  f && $0 == "```" { f = 0; close(out); next }
  f { print > out; next }
  $0 == "```bash" { f = 1; n++; out = sprintf("%s/%03d.sh", d, n); printf "" > out; next }
  /^```/ { o = 1 }
  END { if (f || o) exit 3 }' "$DOC" || fail "stage=extract (a fence is not closed)"
mapfile -t BLOCKS < <(find "$EV/blocks" -name '[0-9][0-9][0-9].sh' | sort)
[ "${#BLOCKS[@]}" -gt 0 ] || fail "stage=extract (no bash block)"

# The one stated test deviation (as lane-b's): the raw URL at FROM, and `git reset --hard FROM` after the clone line.
raw_n=$(cat "${BLOCKS[@]}" | grep -oF "$RAW" | wc -l) || true
[ "$raw_n" -ge 1 ] || fail "stage=deviation (no $RAW in the blocks)"
clone_n=$(cat "${BLOCKS[@]}" | grep -c "^git clone $LHPC_REMOTE " || true)
[ "$clone_n" -eq 1 ] || fail "stage=deviation ($clone_n lines 'git clone $LHPC_REMOTE', not one)"
RAW_BLOCKS=()
for b in "${BLOCKS[@]}"; do
  grep -qF "$RAW" "$b" && RAW_BLOCKS+=("$b")
  if grep -q "^git clone $LHPC_REMOTE " "$b"; then
    target=$(grep "^git clone $LHPC_REMOTE " "$b" | awk '{print $4}')
    [ "$target" = "$CLONE_TARGET" ] || fail "stage=deviation (the clone target is '$target', not $CLONE_TARGET)"
    sed -i "\\#^git clone $LHPC_REMOTE #a git -C $CLONE_TARGET reset --hard $FROM" "$b"
  fi
  if [ -n "${DOC_RUN_SOURCE-}" ]; then sed -i "s#${RAW//./\\.}#file://\$HOME/doc-run/src/#g" "$b"
  else sed -i "s#${RAW//./\\.}#${RAW%main/}$FROM/#g" "$b"; fi
done
# The blocks that download packages: apt (an `apt-get` line or one that runs bootstrap-deps.sh) and pip (its hashed
# install line, at most one block).
APT_RE='(^|[[:space:]])(apt-get|bash bootstrap-deps\.sh)([[:space:]]|$)'
PIP_LINE='pip install --require-hashes'
APT_BLOCKS=(); PIP_BLOCKS=()
for b in "${BLOCKS[@]}"; do
  grep -Eq "$APT_RE" "$b" && APT_BLOCKS+=("$b")
  grep -qF "$PIP_LINE" "$b" && PIP_BLOCKS+=("$b")
done
[ "${#PIP_BLOCKS[@]}" -le 1 ] || fail "stage=deviation (${#PIP_BLOCKS[@]} blocks with '$PIP_LINE', not at most one)"
say "extracted ${#BLOCKS[@]} blocks; raw URL x$raw_n -> FROM; reset after the clone line"
[ "$only" = 1 ] && { verdict "DOC-RUN-OK extract-only blocks=${#BLOCKS[@]}"; exit 0; }

WORK=$EV; . "$REPO/.github/lane-b/guest.sh"         # g, wait_reboot, wait_up (guest.sh reads G_SSH at call time)
read -r -a G_SSH <<< "${DOC_RUN_SSH-}"
[ "${#G_SSH[@]}" -gt 0 ] || { verdict "STOP: DOC_RUN_SSH is not set"; exit 2; }   # unset, empty or blank
G_SSH=("${G_SSH[0]}" "${SSH_ALIVE[@]}" "${G_SSH[@]:1}")   # a dead connection ends the call (guest.sh SSH_ALIVE)
. "$REPO/.github/scripts/retry.sh"                   # backoff: the lanes' transfer backoff
MS=$REPO/.github/scripts/mirror-sources.py

# (b) The git sources the page and lhpc clone, fetched here (no guest contact) with the transfer backoff.
# a native Windows python (the WSL2 probe's Git Bash driver) ends its lines CRLF; `read` below would keep the CR
{ echo "$LHPC_REMOTE"; python3 "$MS" list "${DOC_RUN_MANIFEST:-$REPO/lhpc/data/manifest.example.toml}"; } | tr -d '\r' \
  > "$EV/remotes.txt" || fail "stage=mirror-list"
mkdir -p "$EV/mirrors"; NAMES=()
while read -r remote; do
  name=$(python3 "$MS" name "$remote") || fail "stage=mirror-name ($remote)"; NAMES+=("$name")
  src=$remote; [ "$remote" = "$LHPC_REMOTE" ] && [ -n "${DOC_RUN_SOURCE-}" ] && src=$DOC_RUN_SOURCE
  rc=0; backoff sh -c 'rm -rf "$1" && git clone --quiet --mirror "$2" "$1"' _ "$EV/mirrors/$name" "$src" \
    > "$EV/mirror-$name.log" 2>&1 || rc=$?
  # a local FROM may be on no ref of that clone (a detached worktree): fetched by its id onto a branch, the refs a
  # plain `git clone` of the mirror takes
  if [ "$rc" -eq 0 ] && [ "$src" != "$remote" ]; then
    { git -C "$EV/mirrors/$name" fetch --quiet "$src" "$FROM" && git -C "$EV/mirrors/$name" update-ref \
      refs/heads/doc-run-from "$FROM"; } >> "$EV/mirror-$name.log" 2>&1 || rc=$?
  fi
  [ "$rc" -eq 0 ] && continue
  if ext=$(python3 "$HERE/classify.py" "doc-run-mirror-$name" "$EV/mirror-$name.log"); then
    verdict "$ext"; exit 75; fi
  fail "stage=mirror-$name rc=$rc"
done < "$EV/remotes.txt"

# (c) Never this host: the guest's machine-id is read (its first contact) and must be another one.
own=$(cat "${DOC_RUN_HOST_ID:-/etc/machine-id}" 2>/dev/null) || own=
[ -n "$own" ] || { verdict "STOP: cannot read this host's machine-id"; exit 2; }
gid=$(g cat /etc/machine-id) || gid=
[ -n "$gid" ] || { verdict "STOP: cannot read the target's machine-id"; exit 2; }
[ "$gid" != "$own" ] || { verdict "STOP: DOC_RUN_SSH reaches this host"; exit 2; }

# (d) Staging: the mirrors copied in, git pointed at them (the lanes' insteadOf lines), FROM's tree if local.
ghome=$(g 'printf %s "$HOME"') && [ -n "$ghome" ] || fail "stage=staging-home"
for name in "${NAMES[@]}"; do
  rc=0; tar -C "$EV/mirrors" -cf - "$name" | g 'mkdir -p doc-run/mirrors && tar -xf - -C doc-run/mirrors' || rc=$?
  [ "$rc" -eq 0 ] || fail "stage=staging-$name rc=$rc"
done
# Git Bash rewrites a `/...` argument for a native program: the guest path stays as it is ("$ghome" only, not '*':
# the driver paths before it must still be rewritten)
rc=0; MSYS2_ARG_CONV_EXCL="$ghome" python3 "$MS" config "$EV/remotes.txt" "$ghome/doc-run/mirrors" > "$EV/gitconfig" \
  || rc=$?
[ "$rc" -eq 0 ] || fail "stage=staging-config rc=$rc"
rc=0; g 'cat >> .gitconfig' < "$EV/gitconfig" || rc=$?
[ "$rc" -eq 0 ] || fail "stage=staging-gitconfig rc=$rc"
if [ -n "${DOC_RUN_SOURCE-}" ]; then
  rc=0; git -C "$DOC_RUN_SOURCE" archive "$FROM" | g 'mkdir -p doc-run/src && tar -xf - -C doc-run/src' || rc=$?
  [ "$rc" -eq 0 ] || fail "stage=staging-source rc=$rc"
fi

# (e) The blocks: each in a new ssh login, a login shell, from its file, stdin closed; the first red ends the run.
CURLRC='retry = 8\nretry-connrefused\nretry-max-time = 1800\n'
# While a page apt block runs: each apt network wait bounded, no retry (the packages are staged; its update still
# runs). It bounds the single waits, not the block's wall time.
BOUND=/etc/apt/apt.conf.d/99doc-run-bound
BOUND_CONF='Acquire::http::Timeout "30";\nAcquire::https::Timeout "30";\nAcquire::Retries "0";\n'
has() { local x; for x in "${@:2}"; do [ "$x" = "$1" ] && return 0; done; return 1; }
# stage_fetch <apt|pip> <guest command>: one transfer of a stage under the backoff (each attempt bounded by STAGE_T
# inside the guest); when it runs out the run ends: EXTERNAL-UNAVAILABLE on a transfer or a stall, else DOC-RUN-FAILED.
stage_fetch() {
  local rc=0 ext; backoff g "$2" >> "$EV/stage-$1.log" 2>&1 || rc=$?
  [ "$rc" -eq 0 ] && return 0
  if [ "$rc" -eq 124 ] || [ "$rc" -eq 137 ]; then
    verdict "EXTERNAL-UNAVAILABLE what=doc-run-stage-$1"$'\n'"timeout: no end within $STAGE_T s"; exit 75; fi
  if ext=$(python3 "$HERE/classify.py" "doc-run-stage-$1" "$EV/stage-$1.log"); then verdict "$ext"; exit 75; fi
  fail "stage=stage-$1 rc=$rc"
}
stage_apt() {   # the tree's dependency script in the guest; the lists, its set, the set's archives in apt's cache
  local t0 pkgs rc=0; t0=$(date +%s)
  g 'mkdir -p doc-run/stage && cat > doc-run/stage/bootstrap-deps.sh' < "$REPO/bootstrap-deps.sh" \
    || fail "stage=stage-apt (the script was not written)"
  stage_fetch apt "sudo timeout -k 10 $STAGE_T apt-get update -o APT::Update::Error-Mode=any"
  pkgs=$(g 'bash doc-run/stage/bootstrap-deps.sh --dry-run' 2>> "$EV/stage-apt.log" | tee -a "$EV/stage-apt.log" \
         | awk '/^Inst /{print $2}' | tr '\n' ' ') || rc=$?                  # no transfer: a failure is the stage's
  [ "$rc" -eq 0 ] || fail "stage=stage-apt rc=$rc"
  [ -n "$pkgs" ] || fail "stage=stage-apt (the dry-run names no package)"
  stage_fetch apt "sudo timeout -k 10 $STAGE_T apt-get install --download-only -y --no-install-recommends ${pkgs% }"
  say "stage apt rc 0 $(( $(date +%s) - t0 ))s"
}
stage_pip() {   # the tree's lock in the guest; its wheels downloaded by the guest's own Python
  local t0; t0=$(date +%s)
  g 'mkdir -p doc-run/stage && cat > doc-run/stage/requirements.txt' < "$REPO/requirements.txt" \
    || fail "stage=stage-pip (the lock was not written)"
  stage_fetch pip "timeout -k 10 $STAGE_T bash -c 'python3 -m venv doc-run/stage/pip && doc-run/stage/pip/bin/pip \
download --require-hashes --no-deps -r doc-run/stage/requirements.txt -d doc-run/stage/wheels'"
  say "stage pip rc 0 $(( $(date +%s) - t0 ))s"
}
apt_staged=0
for b in "${BLOCKS[@]}"; do
  n=$(basename "$b" .sh); t0=$(date +%s)
  if [ "$(tr -s ' \n' ' ' < "$b" | sed 's/^ //; s/ $//')" = "sudo reboot" ]; then
    b0=$(g cat /proc/sys/kernel/random/boot_id) && [ -n "$b0" ] || fail "block=$n (no boot id before the reboot)"
    g 'sudo systemctl reboot' > "$EV/block-$n.log" 2>&1 || true
    wait_reboot "$REBOOT_BOUND" "$b0" >> "$EV/block-$n.log" 2>&1 || fail "block=$n (no new boot within ${REBOOT_BOUND}s)"
    wait_up "$REBOOT_BOUND" >> "$EV/block-$n.log" 2>&1 || fail "block=$n (not up within ${REBOOT_BOUND}s)"
    say "block $n rc 0 $(( $(date +%s) - t0 ))s (reboot)"; continue
  fi
  apt=0; has "$b" "${APT_BLOCKS[@]}" && apt=1
  if [ "$apt" = 1 ] && [ "$apt_staged" = 0 ]; then stage_apt; apt_staged=1; fi
  run="bash -l -eo pipefail doc-run/$n.sh"
  if has "$b" "${PIP_BLOCKS[@]}"; then
    stage_pip; run="PIP_NO_INDEX=1 PIP_FIND_LINKS=$(printf %q "$ghome/doc-run/stage/wheels") $run"; fi
  g "mkdir -p doc-run && cat > doc-run/$n.sh" < "$b" || fail "block=$n (the block file was not written)"
  fetch=0; has "$b" "${RAW_BLOCKS[@]}" && fetch=1
  if [ "$fetch" = 1 ]; then printf "$CURLRC" | g 'test ! -e .curlrc && cat > .curlrc' || fail "stage=curlrc block=$n"; fi
  if [ "$apt" = 1 ]; then printf "$BOUND_CONF" | g "sudo sh -c 'test ! -e $BOUND && cat > $BOUND.new && mv $BOUND.new $BOUND'" \
    || { [ "$fetch" = 0 ] || g 'rm -f .curlrc'; fail "stage=apt-bound block=$n"; }; fi
  rc=0; g "$run" < /dev/null > "$EV/block-$n.log" 2>&1 || rc=$?
  if [ "$fetch" = 1 ]; then g 'rm -f .curlrc' || fail "stage=curlrc block=$n (not removed)"; fi
  if [ "$apt" = 1 ]; then g "sudo rm -f $BOUND" || fail "stage=apt-bound block=$n (not removed)"; fi
  say "block $n rc $rc $(( $(date +%s) - t0 ))s"
  [ "$rc" -eq 0 ] && continue
  step=$(python3 "$HERE/classify.py" steplog "$EV/block-$n.log") || step=     # no step log: the block's own verdict
  args=("$EV/block-$n.log")
  if [ -n "$step" ] && g "cat $(printf %q "$step")" > "$EV/step-$n.log" 2>/dev/null; then args+=("$EV/step-$n.log"); fi
  if ext=$(python3 "$HERE/classify.py" "doc-run-block-$n" "${args[@]}"); then verdict "$ext"; exit 75; fi
  fail "block=$n rc=$rc" "$rc"
done
verdict "DOC-RUN-OK blocks=${#BLOCKS[@]}"
