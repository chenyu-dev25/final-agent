#!/bin/sh
# Build-time only. No download or installation on the user's machine.
set -eu
version=1.7.0
case "$(uname -m)" in
  arm64) arch=arm64; sha=ff95a9ae160a55bb0417b35031a86c3fa52b39216999fba540b53568f2efc6eb ;;
  x86_64) arch=x64; sha=427d03ed20d14ddeddbe610f56cc7a493f5880f5800e0ecae174284a0a9c4691 ;;
  *) echo 'Unsupported Pi architecture' >&2; exit 1 ;;
esac
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
archive="${FA_PI_ARCHIVE:-$tmp/pi.tar.gz}"
if [ -z "${FA_PI_ARCHIVE:-}" ]; then
  curl --proto '=https' --proto-redir '=https' --fail --location --retry 2 \
    "https://github.com/earendil-works/pi/releases/download/v$version/pi-darwin-$arch.tar.gz" -o "$archive"
fi
if [ "$(shasum -a 256 "$archive" | cut -d ' ' -f 1)" != "$sha" ]; then
  echo 'Pi archive checksum mismatch' >&2; exit 1
fi
tar -xzf "$archive" -C "$tmp"
cp "$(dirname "$0")/licenses/Pi-LICENSE" "$tmp/pi/LICENSE"
for binary in "$tmp"/pi/native/darwin/prebuilds/*/*.node "$tmp/pi/pi"; do
  /usr/bin/codesign --force --sign - "$binary"
done
mkdir -p "$1"
cp -R "$tmp/pi" "$1/"
