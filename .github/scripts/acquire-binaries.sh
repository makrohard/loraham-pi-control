#!/usr/bin/env bash
# Fill the binary mirror of a testlab job: every candidate entry of $BIN_STACKS for the image's target (the runner's
# machine and the image's Debian release), through the API asset URL with the job's token (`gh release download`; the
# browser download URLs answered 504 on 2026-11-08). The lanes read it through LHPC_BINARY_MIRROR and never fetch live;
# the product fails closed on a file it lacks. $WAITING_RUNS (may be empty): the build-binary runs whose builds are not
# public yet and are to be tested. Writes BIN_TARGET and BIN_MIRROR to $GITHUB_ENV. Runs from the checkout's root.
set -euo pipefail
. .github/scripts/retry.sh
WAITING_RUNS="${WAITING_RUNS:-}"
case "$WAITING_RUNS" in
  *[!0-9\ ]*) echo "::error::STOP: waiting takes build-binary run ids separated by blanks"; exit 1 ;;
esac
# Outside the checkout: the lane copies /repo, and 178 MiB more there could fill the disk first.
# The Debian release of the image is the one its base image names (FROM ...-<codename>): no container.
codename=$(sed -n 's/^FROM [^ ]*-\([a-z]*\)$/\1/p' .devcontainer/Dockerfile)
[ -n "$codename" ] || { echo "::error::STOP: .devcontainer/Dockerfile's FROM names no Debian release"; exit 1; }
case "$(uname -m)" in
  aarch64) arch=aarch64 ;;
  x86_64) arch=amd64 ;;
  *) echo "::error::STOP: no lhpc-binaries target for machine $(uname -m)"; exit 1 ;;
esac
target="$arch-$codename"
mirror="$RUNNER_TEMP/binmirror"
echo "BIN_TARGET=$target" >> "$GITHUB_ENV"
echo "BIN_MIRROR=$mirror" >> "$GITHUB_ENV"
mkdir -p "$mirror"
backoff gh release download binaries -R makrohard/lhpc-binaries -p index-v3.json -D "$mirror" --clobber
# A waiting build is in the release, but its entry only in waiting-<run id>.json: it becomes this mirror's newest. One
# that went public since (a job run again) has no file any more and is in the index already. The later run goes last,
# in front of the others: of two builds of a stack, lhpc-binaries' publish-waiting makes that one the newest too.
# shellcheck disable=SC2086   # one word per run
for run in $(printf '%s\n' $WAITING_RUNS | sort -n); do
  backoff gh release view binaries -R makrohard/lhpc-binaries --json assets --jq '.assets[].name' > "$RUNNER_TEMP/assets.txt"
  if grep -qx "waiting-$run.json" "$RUNNER_TEMP/assets.txt"; then
    backoff gh release download binaries -R makrohard/lhpc-binaries -p "waiting-$run.json" -D "$RUNNER_TEMP" --clobber
    python3 .github/scripts/mirror-binaries.py add "$mirror/index-v3.json" "$run" "$RUNNER_TEMP/waiting-$run.json"
  elif ! python3 .github/scripts/mirror-binaries.py public "$mirror/index-v3.json" "$run"; then
    echo "::error::STOP: build-binary run $run has neither a waiting file nor a public entry"; exit 1
  fi
done
# shellcheck disable=SC2086   # one word per stack
python3 .github/scripts/mirror-binaries.py list "$mirror/index-v3.json" "$target" $BIN_STACKS \
  > "$RUNNER_TEMP/binmirror.txt"
while read -r rel f; do   # a package is in the release its url names, the index and the waiting files in `binaries`
  backoff gh release download "$rel" -R makrohard/lhpc-binaries -p "$f" -D "$mirror" --clobber
done < "$RUNNER_TEMP/binmirror.txt"
