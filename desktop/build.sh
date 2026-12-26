#!/bin/bash
# Build "Earning Graph.app" and its DMG into dist/.
#   desktop/build.sh
# Optional: APP_VERSION=1.2.0, SIGN_IDENTITY="Developer ID Application: ..."
set -euo pipefail
cd "$(dirname "$0")/.."

export APP_VERSION="${APP_VERSION:-1.0.0}"
VENV=build/desktop-venv
APP="dist/Earning Graph.app"
DMG="dist/Earning-Graph-$APP_VERSION-$(uname -m).dmg"

# The app reads its own files on every page load, so replacing them while it
# runs crashes it.
if pgrep -qf "$PWD/$APP/Contents/MacOS/"; then
  echo "Quit Earning Graph first: it is running from $PWD/dist." >&2
  exit 1
fi

[ -d "$VENV" ] || python3.12 -m venv "$VENV"
if ! cmp -s desktop/requirements.txt "$VENV/installed.txt"; then
  "$VENV/bin/pip" install -q --disable-pip-version-check -r desktop/requirements.txt
  cp desktop/requirements.txt "$VENV/installed.txt"
fi

# Icon in every size macOS asks for
ICONSET=build/icon.iconset
rm -rf "$ICONSET" && mkdir -p "$ICONSET"
"$VENV/bin/python" desktop/make_icon.py build/icon.png
for s in 16 32 128 256 512; do
  sips -z $s $s build/icon.png --out "$ICONSET/icon_${s}x${s}.png" >/dev/null
  sips -z $((s * 2)) $((s * 2)) build/icon.png --out "$ICONSET/icon_${s}x${s}@2x.png" >/dev/null
done
iconutil -c icns "$ICONSET" -o build/icon.icns

# PyInstaller's Django hook imports the settings, so give it harmless ones.
BUILD_HOME=$(mktemp -d)
STAGE=$(mktemp -d)
trap 'rm -rf "$BUILD_HOME" "$STAGE"' EXIT
export PYTHONPATH="$PWD" EARNING_GRAPH_HOME="$BUILD_HOME" DJANGO_SETTINGS_MODULE=desktop.settings \
  SECRET_KEY=build DEBUG=False ALLOWED_HOSTS=127.0.0.1 DATABASE_URL=sqlite://:memory: \
  DJANGO_ADMINS= GOOGLE_ANALYTICS_ID= UPWORK_PUBLIC_KEY= UPWORK_SECRET_KEY= UPWORK_CALLBACK_URL=
"$VENV/bin/pyinstaller" --noconfirm --log-level WARN \
  --distpath dist --workpath build/pyinstaller desktop/EarningGraph.spec
rm -rf "dist/Earning Graph"

# PyInstaller only warns when signing fails, which can happen once in a while
# with a real certificate (it signs some 100 files and asks Apple for the time).
for _ in 1 2; do
  codesign --verify --deep --strict "$APP" 2>/dev/null && break
  [ -n "${SIGN_IDENTITY:-}" ] || break
  echo "Signing again" >&2
  codesign -s "$SIGN_IDENTITY" --force --timestamp --options=runtime --deep "$APP" || true
done
codesign --verify --deep --strict "$APP"
"$APP/Contents/MacOS/Earning Graph" --smoke-test

ditto "$APP" "$STAGE/Earning Graph.app"
ln -s /Applications "$STAGE/Applications"
rm -f "$DMG"
hdiutil create -quiet -volname "Earning Graph" -srcfolder "$STAGE" -format UDZO "$DMG"
echo "Built $DMG ($(du -h "$DMG" | cut -f1))"
