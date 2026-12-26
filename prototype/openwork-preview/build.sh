#!/bin/sh
set -eu

# Bundle the UI, local Python backend and its built-in portrait rules.

SRC="$(cd "$(dirname "$0")" && pwd)"
OUT="${FA_BUILD_DIR:-$SRC/dist}/Final Agent Preview.app"
ICON="$SRC/../../app/assets/AppIcon.icns"
ENGINE="$SRC/../../backend"   # 后端在仓库内：FA-repo/backend

if [ ! -f "$ICON" ]; then
  echo "App icon not found: $ICON" >&2
  exit 1
fi

rm -rf "$OUT"
mkdir -p "$OUT/Contents/MacOS" "$OUT/Contents/Resources/assets"

cp "$SRC/index.html" "$OUT/Contents/Resources/index.html"
cp "$SRC/Info.plist" "$OUT/Contents/Info.plist"
cp "$SRC/assets/"* "$OUT/Contents/Resources/assets/"
cp "$ICON" "$OUT/Contents/Resources/AppIcon.icns"

# Final Agent's local backend: the existing FA Router + pi executor, bundled
# inside the app so the Preview is the product (no external web page needed).
mkdir -p "$OUT/Contents/Resources/backend"
cp "$ENGINE"/*.py "$ENGINE"/web.sh "$ENGINE"/webapp.html "$OUT/Contents/Resources/backend/"
cp "$SRC/../../LICENSE.upstream" "$OUT/Contents/Resources/backend/"
mkdir -p "$OUT/Contents/Resources/backend/skills/session-manager"
cp "$ENGINE/skills/session-manager/SKILL.md" "$OUT/Contents/Resources/backend/skills/session-manager/"


mkdir -p "$OUT/Contents/Resources/backend/skills/portrait-graph"
cp "$ENGINE/skills/portrait-graph/SKILL.md" "$ENGINE/skills/portrait-graph/CURATOR.md" \
  "$OUT/Contents/Resources/backend/skills/portrait-graph/"
rm -rf "$OUT/Contents/Resources/backend/squilla_local"
cp -R "$ENGINE/squilla_local" "$OUT/Contents/Resources/backend/squilla_local"
find "$OUT/Contents/Resources/backend" -name "__pycache__" -type d -exec rm -rf {} + 2>/dev/null || true
chmod +x "$OUT/Contents/Resources/backend/web.sh"

if [ "${FA_SKIP_BUNDLED_PI:-0}" != 1 ]; then
  /bin/sh "$SRC/bundle-pi.sh" "$OUT/Contents/Resources/runtimes"
fi

/usr/bin/clang -fobjc-arc -framework Cocoa -framework CoreText -framework UniformTypeIdentifiers -framework WebKit -framework Carbon \
  -o "$OUT/Contents/MacOS/FinalAgentPreview" "$SRC/main.m"

/usr/bin/codesign --force --sign - "$OUT" >/dev/null
/usr/bin/codesign --verify --deep --strict "$OUT"

printf 'Built: %s\n' "$OUT"
