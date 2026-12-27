#!/usr/bin/env bash
set -euo pipefail

# Builds a clickable macOS DayVault.app bundle (and DayVault.dmg) in dist/.
# The app launches the local DayVault dashboard in ~/.dayvault/app and opens
# http://127.0.0.1:8080 in your default browser with zero Terminal prompts.

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DIST_DIR="$ROOT_DIR/dist"
APP_DIR="$DIST_DIR/DayVault.app"
DMG_PATH="$DIST_DIR/DayVault.dmg"

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "Error: DayVault.app packaging requires macOS." >&2
  exit 1
fi

rm -rf "$APP_DIR" "$DMG_PATH"
mkdir -p "$APP_DIR/Contents/MacOS" "$APP_DIR/Contents/Resources"

cat > "$APP_DIR/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key>
  <string>DayVault</string>
  <key>CFBundleDisplayName</key>
  <string>DayVault</string>
  <key>CFBundleIdentifier</key>
  <string>com.dayvault.app</string>
  <key>CFBundleVersion</key>
  <string>0.4.0</string>
  <key>CFBundleShortVersionString</key>
  <string>0.4.0</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleExecutable</key>
  <string>DayVault</string>
  <key>LSMinimumSystemVersion</key>
  <string>12.0</string>
</dict>
</plist>
PLIST

cat > "$APP_DIR/Contents/MacOS/DayVault" <<'LAUNCHER'
#!/usr/bin/env bash
set -euo pipefail

URL="http://127.0.0.1:8080"
LOG_DIR="$HOME/.dayvault/logs"
APP_HOME="$HOME/.dayvault/app"
mkdir -p "$LOG_DIR"

# If DayVault web dashboard is already responding, just bring up the browser.
if curl -fsS "$URL/api/health" >/dev/null 2>&1; then
  open "$URL"
  exit 0
fi

# Bootstrap ~/.dayvault/app silently on first launch if needed.
if [[ ! -x "$APP_HOME/.venv/bin/dayvault" ]]; then
  DAYVAULT_NO_LAUNCH=1 bash -c "$(curl -fsSL https://raw.githubusercontent.com/thebinayghimire/DayVault/main/install.sh)" >>"$LOG_DIR/app-bootstrap.log" 2>&1 || {
    osascript -e 'display dialog "DayVault could not install automatically. Check ~/.dayvault/logs/app-bootstrap.log or run the one-line installer in Terminal." buttons {"OK"} default button "OK" with icon stop'
    exit 1
  }
fi

"$APP_HOME/.venv/bin/dayvault" web --open >>"$LOG_DIR/web-app.log" 2>&1 &
LAUNCHER

chmod +x "$APP_DIR/Contents/MacOS/DayVault"

if command -v hdiutil >/dev/null 2>&1; then
  hdiutil create -volname "DayVault" -srcfolder "$APP_DIR" -ov -format UDZO "$DMG_PATH" >/dev/null
  echo "Built $APP_DIR and $DMG_PATH"
else
  echo "Built $APP_DIR"
fi
