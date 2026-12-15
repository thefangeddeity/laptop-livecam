#!/bin/bash
# Make ~/Applications/Laptop LiveCam.app -- a Dock-able launcher for this checkout's
# camdash-gui -- and pin it in the Dock. For checkout nodes (ariana, amira),
# where the signed DMG app is not what runs: opening that app from the Dock
# starts the BUNDLE's own supervisor next to the checkout's stack, two
# livecams contending for one camera, and its window shows FEED OFF because
# it is looking at a stack that isn't the live one (amira, 2026-12-15).
#
# The launcher holds no code. It execs the checkout's bin/camdash-gui, so a
# git pull updates the GUI and the launcher never goes stale. It needs no
# camera grant: the GUI only reads the stream and the API.
#
# Idempotent: rerunning rebuilds the bundle and leaves one Dock tile.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
NAME="Laptop LiveCam"   # what the Dock tooltip says; `camdash` is the terminal command
APP="$HOME/Applications/$NAME.app"
OLD="$HOME/Applications/camdash.app"    # this script's first name for the bundle

mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
cp "$ROOT/gui/assets/AppIcon.icns" "$APP/Contents/Resources/AppIcon.icns"
cat > "$APP/Contents/MacOS/camdash" <<EOF
#!/bin/bash
exec "$ROOT/bin/camdash-gui" "\$@"
EOF
chmod +x "$APP/Contents/MacOS/camdash"
cat > "$APP/Contents/Info.plist" <<'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleName</key><string>Laptop LiveCam</string>
  <key>CFBundleDisplayName</key><string>Laptop LiveCam</string>
  <key>CFBundleIdentifier</key><string>com.livecam.camdash-launcher</string>
  <key>CFBundleExecutable</key><string>camdash</string>
  <key>CFBundleIconFile</key><string>AppIcon</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
  <key>LSMinimumSystemVersion</key><string>10.15</string>
</dict></plist>
EOF
codesign --force -s - "$APP" >/dev/null 2>&1 || true
/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister -f "$APP" 2>/dev/null || true

# One tile, wherever it was; appended if new.
rm -rf "$OLD"
/usr/bin/python3 - "$APP" "$OLD" "$NAME" <<'PY'
import plistlib, subprocess, sys, urllib.parse
app, old, name = sys.argv[1:4]
url = 'file://' + urllib.parse.quote(app) + '/'
old_url = 'file://' + urllib.parse.quote(old) + '/'
raw = subprocess.run(['defaults', 'export', 'com.apple.dock', '-'],
                     capture_output=True, check=True).stdout
d = plistlib.loads(raw)
apps = d.setdefault('persistent-apps', [])
before = len(apps)
apps[:] = [a for a in apps
           if a.get('tile-data', {}).get('file-data', {}).get('_CFURLString') != old_url]
changed = len(apps) != before
if not any(a.get('tile-data', {}).get('file-data', {}).get('_CFURLString') == url for a in apps):
    apps.append({'tile-type': 'file-tile', 'tile-data': {
        'file-label': name,
        'file-data': {'_CFURLString': url, '_CFURLStringType': 15}}})
    changed = True
    print(name + ': pinned in the Dock')
else:
    print(name + ': already in the Dock')
if changed:
    subprocess.run(['defaults', 'import', 'com.apple.dock', '-'],
                   input=plistlib.dumps(d), check=True)
    subprocess.run(['killall', 'Dock'])
PY
echo "$NAME: $APP -> $ROOT/bin/camdash-gui"
