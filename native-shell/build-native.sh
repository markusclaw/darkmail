#!/bin/bash
# Build the native DarkMail shell (.app) that hosts the existing Python UI.
# Requires: Xcode or Command Line Tools with `swiftc`, and python3 with the
# DarkMail deps installed (same as the pywebview build).
set -e

HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"      # markus-mail
APP="$HERE/build/DarkMail.app"
VERSION="$(cat "$ROOT/VERSION" 2>/dev/null || echo 0.0.0)"

echo "=== DarkMail native shell build (v$VERSION) ==="

command -v swiftc >/dev/null || {
  echo "ERROR: swiftc not found. Install Xcode (or run: xcode-select --install)."
  exit 1
}

# 1. Compile the Swift shell
echo "[1/5] Compiling Swift shell..."
mkdir -p "$HERE/build"
swiftc "$HERE/DarkMailShell.swift" -o "$HERE/build/DarkMail" \
    -framework Cocoa -framework WebKit -O

# 2. Assemble the .app bundle
echo "[2/5] Assembling app bundle..."
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources/server"
cp "$HERE/build/DarkMail" "$APP/Contents/MacOS/DarkMail"

# icon
[ -f "$ROOT/assets/darkmail.icns" ] && cp "$ROOT/assets/darkmail.icns" "$APP/Contents/Resources/darkmail.icns"

cat > "$APP/Contents/Info.plist" << PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key><string>DarkMail</string>
  <key>CFBundleDisplayName</key><string>DarkMail</string>
  <key>CFBundleIdentifier</key><string>com.darkmatter.darkmail</string>
  <key>CFBundleExecutable</key><string>DarkMail</string>
  <key>CFBundleIconFile</key><string>darkmail.icns</string>
  <key>CFBundleShortVersionString</key><string>$VERSION</string>
  <key>CFBundleVersion</key><string>$VERSION</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>LSMinimumSystemVersion</key><string>11.0</string>
  <key>NSHighResolutionCapable</key><true/>
  <key>NSAppTransportSecurity</key><dict><key>NSAllowsLocalNetworking</key><true/></dict>
</dict>
</plist>
PLIST

# 3. Copy the Python server payload into Resources/server
echo "[3/5] Bundling Python server payload..."
SRV="$APP/Contents/Resources/server"
cp "$HERE/server_main.py" "$SRV/"
for f in app.py database.py fetcher.py triager.py sender.py mailops.py \
         notifications.py launcher.py requirements.txt VERSION config.default.json; do
  [ -f "$ROOT/$f" ] && cp "$ROOT/$f" "$SRV/"
done
cp -R "$ROOT/static" "$SRV/static"
cp -R "$ROOT/templates" "$SRV/templates"

# 4. Ad-hoc sign (dev). Public distribution needs Developer ID + notarization.
echo "[4/5] Ad-hoc signing..."
xattr -rc "$APP" 2>/dev/null || true
find "$APP" -name '._*' -delete 2>/dev/null || true
codesign --force --deep --sign - "$APP" 2>/dev/null || echo "  (codesign warning ignored for dev)"

# 5. Package a DMG with a stable name so the website's
#    releases/latest/download/DarkMail.dmg link always resolves.
echo "[5/5] Packaging DMG..."
DMG_STAGING="$HERE/build/dmg-staging"
DMG_VERSIONED="$HERE/build/DarkMail-$VERSION.dmg"
DMG_STABLE="$HERE/build/DarkMail.dmg"
rm -rf "$DMG_STAGING" "$DMG_VERSIONED" "$DMG_STABLE"
mkdir -p "$DMG_STAGING"
cp -R "$APP" "$DMG_STAGING/"
ln -s /Applications "$DMG_STAGING/Applications"
hdiutil create -volname "DarkMail" -srcfolder "$DMG_STAGING" -ov -format UDZO "$DMG_VERSIONED" >/dev/null
cp "$DMG_VERSIONED" "$DMG_STABLE"
rm -rf "$DMG_STAGING"
echo "  DMG: $DMG_VERSIONED"
echo "  DMG: $DMG_STABLE (stable name for the website link)"

echo ""
echo "=== Done ==="
echo "App: $APP"
echo "Run: open \"$APP\"   (uses system python3 + your installed deps)"
echo ""
echo "Note: this PoC uses your machine's python3. The web UI + IMAP + triage"
echo "all run exactly as in the pywebview build; only the window is native."
