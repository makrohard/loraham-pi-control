#!/usr/bin/env bash
# LHPC test-lab bake — the ONE-TIME heavy provisioning that the published lab image holds:
# .devcontainer/lab.Dockerfile runs it when .github/workflows/lab-image.yml builds the image,
# so a Codespace starts from the image with every stack built. Runs the shared provisioner end
# to end: setup (editable installs + lab baseline) then populate (install + build every
# stack). meshcom/meshtastic install from our prebuilt binaries (a Codespace is an amd64-trixie
# target). start.sh re-runs the same
# `populate` in the background so a stack that failed here still self-heals on next boot.
# set -e so a SETUP failure fails the bake LOUD (never bake a half-provisioned image
# that then reports success). populate is best-effort: a stack that fails to build here is
# left without the `populated` marker, and start.sh re-runs populate on boot until it heals.
set -euo pipefail
cd "$(dirname "$0")/.."
DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT="$HOME/loraham-pi-control"
bash "$DIR/provision.sh" setup
bash "$DIR/provision.sh" populate || true       # retries within itself; may still fall short
# The image must NOT be baked incomplete: populate writes the `populated` marker only when
# EVERY stack is ready, so its absence means a stack failed to build. Fail loud so the image
# build fails rather than baking an image that boots missing stacks yet reports success. (A cold
# start never runs this script, so this gate is the bake's alone; start.sh self-heals cold.)
if [ ! -e "$ROOT/state/testlab/populated" ]; then
    echo "onCreate: populate did not complete — a stack failed to build. Refusing to bake an incomplete lab image." >&2
    exit 1
fi
echo "onCreate: fully provisioned — every stack installed & built."
