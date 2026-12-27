#!/usr/bin/env bash
#
# meshtastic-web-assets.sh <dest_dir> <web_version> <sha256>
#
# Provision the Meshtastic browser UI that LHPC pins: one meshtastic/web release, named by version
# in the manifest together with a sha256, and verified on EVERY install.
#
# The files come from the container that upstream publishes with each release: the sha256 is that of its layer with the
# client, which is also its address in the registry. The release's own `build.tar` lacks files that the client asks for
# (.wasm, .woff2), so messages were lost at a reload. A sha256 that the registry does not know is a `build.tar`'s: a
# version that a user pinned earlier, or one from before upstream's containers.
#
# The web client is LHPC's own pin, independent of the firmware checkout's `bin/web.version`:
# that file is upstream's last-known-good for the ESP32 embedded web server (size-bound, moved by a
# bot, with a history of downgrades) and has stayed at 2.6.7 across the 2.7.x and 2.8.0 firmware
# lines while meshtastic/web kept releasing. The Linux-native meshtasticd serves the client from a
# directory, so LHPC ships the newest release and moves it deliberately (docs/maintenance.md,
# "Moving a pin"), testing the pairing on the reference box.
#
# Offline: set LHPC_MESHTASTIC_WEB_TARBALL to a local copy of either file (the same verification applies).
set -euo pipefail

DEST="${1:?usage: meshtastic-web-assets.sh <dest_dir> <web_version> <sha256>}"
VERSION="${2:?missing <web_version>}"
EXPECTED="${3:?missing <sha256>}"

if ! printf '%s' "$VERSION" | grep -qE '^[0-9]+\.[0-9]+\.[0-9]+$'; then
	echo "ERROR: unexpected web version '$VERSION' (want MAJOR.MINOR.PATCH)" >&2
	exit 2
fi
if ! printf '%s' "$EXPECTED" | grep -qE '^[0-9a-f]{64}$'; then
	echo "ERROR: the web asset pin must be a 64-hex sha256" >&2
	exit 2
fi

WORK="$(mktemp -d "${TMPDIR:-/tmp}/lhpc-mtweb.XXXXXX")"
cleanup() { rm -rf "$WORK"; }
trap cleanup EXIT

TAR="$WORK/web.tar"
if [ -n "${LHPC_MESHTASTIC_WEB_TARBALL:-}" ]; then
	echo "[meshtastic] web client v$VERSION from LHPC_MESHTASTIC_WEB_TARBALL"
	cp -- "$LHPC_MESHTASTIC_WEB_TARBALL" "$TAR"
else
	fetch() {	# <url> [curl option]...: the file; prints the HTTP code
		echo "[meshtastic] fetching web client v$VERSION — $1" >&2
		# A minute without a byte ends a try; the retry starts the next one.
		curl -fsSL --retry 3 --retry-delay 2 --retry-all-errors --connect-timeout 20 --speed-limit 1 --speed-time 60 -w '%{http_code}' -o "$TAR" "$@"
	}
	URL="https://ghcr.io/v2/meshtastic/web/blobs/sha256:${EXPECTED}"
	# The registry wants a token also from a visitor without an account; it takes any. curl sends it to this host only.
	# Any refusal but a 404 ends the script with curl's own line and code: the test lab tells a failed transfer by that line.
	code="$(fetch "$URL" -H "Authorization: Bearer QQ==")" || {
		rc=$?
		[ "$code" = 404 ] || exit "$rc"
		fetch "https://github.com/meshtastic/web/releases/download/v${VERSION}/build.tar" >/dev/null
	}
fi

ACTUAL="$(sha256sum "$TAR" | cut -d' ' -f1)"
if [ "$ACTUAL" != "$EXPECTED" ]; then
	echo "ERROR: web client checksum mismatch for v$VERSION" >&2
	echo "       expected $EXPECTED" >&2
	echo "       actual   $ACTUAL" >&2
	exit 3
fi
echo "[meshtastic] web client v$VERSION sha256 VERIFIED against the manifest pin"

# Unpack. The container's layer has the client in its web server's folder, and there also the release's build.tar with the
# folder that it was packed from. A build.tar holds the client's files gzipped. Built in a temp dir and swapped in, so an
# interrupted run never leaves a half-extracted UI behind a completed build marker.
STAGE="$WORK/web"
mkdir -p "$STAGE"
tar -xf "$TAR" -C "$STAGE"
if [ -d "$STAGE/usr/share/nginx/html" ]; then
	mv "$STAGE/usr/share/nginx/html" "$WORK/client"
	rm -rf "$STAGE" "$WORK/client/output" "$WORK/client/build.tar"
	mv "$WORK/client" "$STAGE"
else
	find "$STAGE" -type f -name '*.gz' -exec gunzip {} +
fi
if [ ! -s "$STAGE/index.html" ]; then
	echo "ERROR: the web client's archive has no start page (index.html)" >&2
	exit 3
fi

mkdir -p "$(dirname "$DEST")"
rm -rf "$DEST.new"
mv "$STAGE" "$DEST.new"
rm -rf "$DEST.old"
[ -e "$DEST" ] && mv "$DEST" "$DEST.old"
mv "$DEST.new" "$DEST"
rm -rf "$DEST.old"

# Provenance next to the assets: which release is installed and the digest that was verified.
cat > "$(dirname "$DEST")/web.provenance" <<PROV
web_version=$VERSION
web_sha256=$ACTUAL
pinned=yes
source=lhpc-manifest
PROV

echo "[meshtastic] web client v$VERSION installed at $DEST"
