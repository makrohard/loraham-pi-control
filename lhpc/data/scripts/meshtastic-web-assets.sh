#!/usr/bin/env bash
#
# meshtastic-web-assets.sh <dest_dir> <web_version> <sha256>
#
# Provision the Meshtastic browser UI that LHPC pins: meshtastic/web at a release (`2.8.3`) or at a commit after it
# (`2.8.3.8-gc78abda7`: the eighth one), named in the manifest together with a sha256, and verified on EVERY install.
# The dot before the 8 makes a commit newer than its release for LHPC; after a dash it would read as older.
#
# A commit's files are LHPC's own package of it (lhpc-binaries, the web client's channel `dev`), found by its sha256.
# A release's come from the container that upstream publishes with it: the sha256 is that of its layer with the
# client, which is also its address in the registry. The release's own `build.tar` lacks files that the client asks for
# (.wasm, .woff2), so messages were lost at a reload. A sha256 that the registry does not know is a `build.tar`'s: a
# version that a user pinned earlier, or one from before upstream's containers.
#
# The web client is LHPC's own pin, independent of the firmware checkout's `bin/web.version`:
# that file is upstream's last-known-good for the ESP32 embedded web server (size-bound, moved by a
# bot, with a history of downgrades) and has stayed at 2.6.7 across the 2.7.x and 2.8.0 firmware
# lines while meshtastic/web kept releasing. The Linux-native meshtasticd serves the client from a
# directory, so LHPC moves its own pin deliberately (docs/maintenance.md, "Moving a pin"), testing the
# pairing on the reference box.
#
# Offline: set LHPC_MESHTASTIC_WEB_TARBALL to a local copy of the pin's file (the same verification applies).
set -euo pipefail

DEST="${1:?usage: meshtastic-web-assets.sh <dest_dir> <web_version> <sha256>}"
VERSION="${2:?missing <web_version>}"
EXPECTED="${3:?missing <sha256>}"
PROV="$(dirname "$DEST")/web.provenance"

# An earlier run was stopped between the two moves below: its old page comes back.
if [ ! -e "$DEST" ] && [ -e "$DEST.old" ]; then mv "$DEST.old" "$DEST"; fi

if ! printf '%s' "$VERSION" | grep -qE '^[0-9]+\.[0-9]+\.[0-9]+(\.[0-9]+-g[0-9a-f]{7,40})?$'; then
	echo "ERROR: unexpected web version '$VERSION' (want MAJOR.MINOR.PATCH, or MAJOR.MINOR.PATCH.COMMITS-gCOMMIT)" >&2
	exit 2
fi
# The client's folder in LHPC's package of a commit, and in the container of a release.
case "$VERSION" in
*-g*) COMMIT=yes CLIENT=build/tools/meshtastic-web/web ;;
*) COMMIT="" CLIENT=usr/share/nginx/html ;;
esac
if [ -n "$COMMIT" ] && ! command -v zstd >/dev/null; then
	echo "ERROR: zstd is not installed, and the web client v$VERSION is packed with it (install it with: sudo apt install -y zstd)" >&2
	exit 4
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
	if [ -z "$COMMIT" ]; then
		URL="https://ghcr.io/v2/meshtastic/web/blobs/sha256:${EXPECTED}"
		# The registry wants a token also from a visitor without an account; it takes any. curl sends it to this host only.
		# Any refusal but a 404 ends the script with curl's own line and code: the test lab tells a failed transfer by that line.
		code="$(fetch "$URL" -H "Authorization: Bearer QQ==")" || {
			rc=$?
			[ "$code" = 404 ] || exit "$rc"
			fetch "https://github.com/meshtastic/web/releases/download/v${VERSION}/build.tar" >/dev/null
		}
	else
		# Upstream has no file of a commit: any refusal ends the script here, with curl's own line and code.
		URL="https://github.com/makrohard/lhpc-binaries/releases/download/binaries/meshtastic-web-${EXPECTED}.tar.zst"
		fetch "$URL" >/dev/null
	fi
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
# folder that it was packed from. A build.tar holds the client's files gzipped. LHPC's package of a commit holds only the
# client, in the folder that it has on the box, and is taken as it is. Built in a temp dir and swapped in, so an
# interrupted run never leaves a half-extracted UI behind a completed build marker.
STAGE="$WORK/web"
mkdir -p "$STAGE"
tar -xf "$TAR" -C "$STAGE"
if [ -d "$STAGE/$CLIENT" ]; then
	mv "$STAGE/$CLIENT" "$WORK/client"
	rm -rf "$STAGE"
	[ -n "$COMMIT" ] || rm -rf "$WORK/client/output" "$WORK/client/build.tar"
	mv "$WORK/client" "$STAGE"
elif [ -n "$COMMIT" ]; then
	echo "ERROR: the archive is not LHPC's package of the web client v$VERSION (no folder $CLIENT)" >&2
	exit 3
else
	find "$STAGE" -type f -name '*.gz' -exec gunzip {} +
fi
if [ ! -s "$STAGE/index.html" ]; then
	echo "ERROR: the web client's archive has no start page (index.html)" >&2
	exit 3
fi

# Provenance next to the assets: which version is installed and the digest that was verified. It and the new page are
# written before the first move: from here on only they need room on the disk.
mkdir -p "$(dirname "$DEST")"
rm -rf "$DEST.new" "$DEST.old"
mv "$STAGE" "$DEST.new"
cat > "$PROV.new" <<PROV
web_version=$VERSION
web_sha256=$ACTUAL
pinned=yes
source=lhpc-manifest
PROV

if [ -e "$DEST" ]; then mv "$DEST" "$DEST.old"; fi
if ! mv "$DEST.new" "$DEST"; then
	if [ -e "$DEST.old" ]; then mv "$DEST.old" "$DEST"; fi
	echo "ERROR: the web client v$VERSION could not be moved to $DEST" >&2
	exit 1
fi
mv "$PROV.new" "$PROV"
rm -rf "$DEST.old"

echo "[meshtastic] web client v$VERSION installed at $DEST" || true
