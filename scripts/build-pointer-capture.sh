#!/bin/sh
# Build the optional local ScreenCaptureKit tool outside the input-sharing app.
set -eu
src=$(dirname "$0")
dest=${1:?pass the path for the new capture .app}
identity=${MOUSESHARE_SIGN_IDENTITY:-$(cat "$HOME/Library/Application Support/MouseShare-build/signing-identity")}
mkdir -p "$dest/Contents/MacOS" "$dest/Contents/Resources"
swiftc -parse-as-library "$src/capture-pointer.swift" -o "$dest/Contents/MacOS/PointerCapture"
cp "$src/collect-pointer-sample.py" "$dest/Contents/Resources/"
cat > "$dest/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict>
<key>CFBundleIdentifier</key><string>io.github.makesail.mouseshare.pointer-sample</string>
<key>CFBundleName</key><string>MouseShare 指针采集</string>
<key>CFBundleExecutable</key><string>PointerCapture</string>
<key>CFBundlePackageType</key><string>APPL</string>
<key>LSUIElement</key><true/>
<key>NSScreenCaptureUsageDescription</key><string>记录指针周围的小块桌面画面 20 秒，用于诊断打字时的闪烁。</string>
</dict></plist>
PLIST
codesign --force --sign "$identity" "$dest"
codesign --verify --strict "$dest"
