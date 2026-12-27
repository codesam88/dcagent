#!/usr/bin/env bash
# Build a .deb from a dcagent .pyz release artifact.
#
# Usage: scripts/build-deb.sh <pyz> <deb-arch> <version>
#   <pyz>      path to dist/dcagent-<uname -m>.pyz
#   <deb-arch> Debian architecture (amd64, arm64)
#   <version>  package version without leading "v" (e.g. 0.2.0 or 0.2.0-pre1)
#
# The result is written to dist/dcagent_<version>_<deb-arch>.deb.

set -euo pipefail

usage() {
    echo "usage: $0 <pyz> <deb-arch> <version>" >&2
    exit 2
}

[ $# -eq 3 ] || usage

PYZ=$1
DEB_ARCH=$2
VERSION=$3

# Debian package versions carry a revision (e.g. 0.2.0-1). Pre-release
# suffixes use "~" so they sort before the release (e.g. 0.2.0~pre1-1).
case "$VERSION" in
    *-*)
        DEB_VERSION="${VERSION%%-*}~${VERSION#*-}-1"
        ;;
    *)
        DEB_VERSION="${VERSION}-1"
        ;;
esac

# GitHub release asset names normalize "~" to ".", so use a filename-safe
# version for the .deb filename while keeping the Debian version for control.
DEB_FILE_VERSION="${DEB_VERSION//\~/.}"

SCRIPTDIR=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$SCRIPTDIR/.." && pwd)

[ -f "$PYZ" ] || { echo "error: pyz not found: $PYZ" >&2; exit 1; }
[ -f "$ROOT/debian/control.in" ] || { echo "error: debian/control.in not found" >&2; exit 1; }
[ -f "$ROOT/scripts/dcagent-run-actions" ] || { echo "error: scripts/dcagent-run-actions not found" >&2; exit 1; }

STAGE=$(mktemp -d)
trap 'rm -rf "$STAGE"' EXIT

mkdir -p "$STAGE/DEBIAN" \
    "$STAGE/usr/bin" \
    "$STAGE/usr/lib/systemd/system" \
    "$STAGE/etc/default" \
    "$STAGE/etc/dcagent" \
    "$STAGE/usr/share/dcagent" \
    "$STAGE/usr/share/doc/dcagent" \
    "$STAGE/usr/share/man/man1"

sed -e "s/@VERSION@/$DEB_VERSION/" -e "s/@ARCH@/$DEB_ARCH/" \
    "$ROOT/debian/control.in" > "$STAGE/DEBIAN/control"
cp "$ROOT/debian/conffiles" "$STAGE/DEBIAN/conffiles"
for script in postinst prerm postrm; do
    cp "$ROOT/debian/$script" "$STAGE/DEBIAN/$script"
    chmod 755 "$STAGE/DEBIAN/$script"
done

cp "$PYZ" "$STAGE/usr/bin/dcagent"
chmod 755 "$STAGE/usr/bin/dcagent"
cp "$ROOT/scripts/dcagent-run-actions" "$STAGE/usr/bin/dcagent-run-actions"
chmod 755 "$STAGE/usr/bin/dcagent-run-actions"
cp "$ROOT/examples/systemd/dcagent-send" "$STAGE/usr/bin/dcagent-send"
chmod 755 "$STAGE/usr/bin/dcagent-send"
cp "$ROOT/examples/systemd/dcagent.conf" "$STAGE/etc/dcagent/dcagent.conf"
cp "$ROOT/examples/systemd/dcagent.default" "$STAGE/etc/default/dcagent"
chmod 644 "$STAGE/etc/default/dcagent"
# Default crontab; postinst installs it into the dcagent user's crontab.
cp "$ROOT/examples/systemd/dcagent.crontab" "$STAGE/usr/share/dcagent/dcagent.crontab"
chmod 644 "$STAGE/usr/share/dcagent/dcagent.crontab"

# Example root action scripts (not scheduled by dcagent; the admin wires them
# into a root cron job). Shipped under /usr/share and deployed to
# /etc/dcagent/root-actions by postinst, so they are not package files in /etc.
if [ -d "$ROOT/examples/root-actions" ]; then
    install -d "$STAGE/usr/share/dcagent/root-actions"
    for f in "$ROOT/examples/root-actions"/*; do
        base=$(basename "$f")
        case "$base" in
            *.md) install -m 644 "$f" "$STAGE/usr/share/dcagent/root-actions/$base" ;;
            *)    install -m 755 "$f" "$STAGE/usr/share/dcagent/root-actions/$base" ;;
        esac
    done
fi

# The unit is a template: @BINDIR@ becomes /usr for the package.
sed "s|@BINDIR@|/usr|g" \
    "$ROOT/examples/systemd/dcagent.service.in" > "$STAGE/usr/lib/systemd/system/dcagent.service"

# Optional HTTP bridge.
cp "$ROOT/examples/home-assistant/dcagent-http-bridge.py" "$STAGE/usr/bin/dcagent-http-bridge"
chmod 755 "$STAGE/usr/bin/dcagent-http-bridge"
cp "$ROOT/examples/home-assistant/dcagent-http-bridge.conf" "$STAGE/etc/dcagent/dcagent-http-bridge.conf"
chmod 600 "$STAGE/etc/dcagent/dcagent-http-bridge.conf"
cp "$ROOT/examples/home-assistant/dcagent-http-bridge.service" \
    "$STAGE/usr/lib/systemd/system/dcagent-http-bridge.service"

cp "$ROOT/debian/copyright" "$STAGE/usr/share/doc/dcagent/copyright"
gzip -n -9 -c "$ROOT/debian/changelog" > "$STAGE/usr/share/doc/dcagent/changelog.Debian.gz"
gzip -n -9 -c "$ROOT/CHANGELOG.md" > "$STAGE/usr/share/doc/dcagent/changelog.gz"

# Generate the man page from the CLI parser.
uv run --quiet --with argparse-manpage argparse-manpage \
    --module dcagent.bot --function _build_parser \
    --project-name dcagent --prog dcagent \
    --version "$VERSION" \
    --description "Delta Chat monitoring bot" \
    --author "codesam" --url "https://github.com/codesam88/dcagent" \
    --format pretty --manual-title "User Commands" \
    --include "$ROOT/man/dcagent.1.inc" \
    --output "$STAGE/usr/share/man/man1/dcagent.1"
gzip -n -9 "$STAGE/usr/share/man/man1/dcagent.1"

mkdir -p "$ROOT/dist"
OUT="$ROOT/dist/dcagent_${DEB_FILE_VERSION}_${DEB_ARCH}.deb"
dpkg-deb --build --root-owner-group "$STAGE" "$OUT"
echo "Built $OUT"
