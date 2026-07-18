#!/bin/bash
# Build DarkMail.app and package as DMG
# Run this on the Mac mini (or target architecture machine)

set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

echo "=== Building DarkMail ==="
echo ""

# Pre-flight: the bundle ships config.default.json (clean, no accounts).
# The personal dev config.json must NOT be shipped.
if [ ! -f "$SCRIPT_DIR/config.default.json" ]; then
    echo "ERROR: config.default.json missing — refusing to build (would leak personal config)."
    exit 1
fi

# 1. Install build dependencies
echo "[1/5] Installing build tools..."
pip3 install pyinstaller --break-system-packages 2>/dev/null \
    || pip3 install pyinstaller

# 2. Install app dependencies
echo "[2/5] Installing app dependencies..."
pip3 install -r requirements.txt --break-system-packages 2>/dev/null \
    || pip3 install -r requirements.txt

# 3. Build the app
echo "[3/5] Building DarkMail.app..."
python3 -m PyInstaller darkmail.spec --clean --noconfirm

echo ""
echo "Build complete! DarkMail.app is at: dist/DarkMail.app"
echo ""

# Scrub pip metadata that embeds absolute build paths (leaks local username).
# RECORD/direct_url.json are only used by pip for uninstall — safe to remove.
find dist/DarkMail.app -path "*.dist-info/*" \( -name RECORD -o -name direct_url.json \) -delete 2>/dev/null || true

# Guard: no personal data may ship in the bundle
if grep -RIl "drkmattr\|markusp\." dist/DarkMail.app 2>/dev/null | grep -q .; then
    echo "ERROR: personal data found inside dist/DarkMail.app — aborting release build:"
    grep -RIl "drkmattr\|markusp\." dist/DarkMail.app 2>/dev/null
    exit 1
fi
echo "Privacy check passed (no personal data in bundle)."
echo ""

# 4. Ad-hoc code sign (prevents Gatekeeper "damaged" error)
echo "[4/5] Code signing DarkMail.app..."
# Clean resource forks first (fixes 'detritus not allowed' error)
xattr -rc dist/DarkMail.app
find dist/DarkMail.app -name '._*' -delete
find dist/DarkMail.app -name '.DS_Store' -delete
# Now sign
codesign --force --deep --sign - dist/DarkMail.app 2>&1 || true
echo "Signed (ad-hoc). Verifying..."
codesign --verify --verbose dist/DarkMail.app && echo "Signature valid." || echo "WARNING: Signature verification failed."
echo ""

# 5. Create DMG
echo "[5/5] Creating DMG installer..."

# Read version from VERSION file
VERSION=$(cat "$SCRIPT_DIR/VERSION" 2>/dev/null || echo "1.0.0")

DMG_DIR="$SCRIPT_DIR/dmg-staging"
DMG_OUT="$SCRIPT_DIR/dist/DarkMail-$VERSION.dmg"

rm -rf "$DMG_DIR"
mkdir -p "$DMG_DIR"

# Copy app to staging
cp -R dist/DarkMail.app "$DMG_DIR/"

# Create Applications symlink for drag-install
ln -s /Applications "$DMG_DIR/Applications"

# Create README
VERSION=$(cat "$SCRIPT_DIR/VERSION" 2>/dev/null || echo "1.0.0")
cat > "$DMG_DIR/README.txt" << EOF
DarkMail — Email for humans and their bots

Version: $VERSION

Drag DarkMail.app to Applications.

FIRST LAUNCH (important): this build is not notarized by Apple, so
double-clicking may show "DarkMail can't be opened". Instead:
  Right-click (or Control-click) DarkMail.app -> Open -> Open.
You only need to do this once.

The setup wizard will guide you through connecting your email.
It runs at http://localhost:8025 in your browser.

Your data stays local. No cloud. No third parties.
You own the entire stack.

https://markusclaw.github.io/markus-site
EOF

# Create DMG
if command -v create-dmg &> /dev/null; then
    create-dmg \
        --volname "DarkMail" \
        --window-size 600 400 \
        --icon-size 100 \
        --icon "DarkMail.app" 150 200 \
        --icon "Applications" 450 200 \
        --hide-extension "DarkMail.app" \
        "$DMG_OUT" "$DMG_DIR"
else
    # Fallback: basic DMG
    hdiutil create -volname "DarkMail" \
        -srcfolder "$DMG_DIR" \
        -ov -format UDZO \
        "$DMG_OUT"
fi

rm -rf "$DMG_DIR"

# Stable-named copy so the website can link to a permanent URL:
# https://github.com/markusclaw/darkmail/releases/latest/download/DarkMail.dmg
cp "$DMG_OUT" "$SCRIPT_DIR/dist/DarkMail.dmg"

echo ""
echo "=== Done! ==="
echo "Version: $VERSION"
echo "DMG: $DMG_OUT"
echo ""
echo "To upload to GitHub Releases:"
echo "  gh release create v$VERSION $DMG_OUT dist/DarkMail.dmg --repo markusclaw/darkmail --title 'DarkMail $VERSION' --notes 'Native macOS email client for AI agents. Ad-hoc signed.'"
