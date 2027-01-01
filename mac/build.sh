#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
url=${1:?Usage: ./build.sh https://nas.example.org:8888/music/}
python3 - "$url" <<'PY'
import sys, urllib.parse
u=urllib.parse.urlsplit(sys.argv[1])
if (u.scheme != "https" or not u.hostname or u.username is not None or
    u.path != "/music/" or u.query or u.fragment or u.port == 0 or
    any(c.isspace() for c in sys.argv[1])):
    sys.exit("Use a clean HTTPS URL ending in /music/ without credentials")
PY
app="../build/FnOS Music Enhancer.app"
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources"
swiftc -O -parse-as-library -target "$(uname -m)-apple-macosx14.0" \
  -framework Cocoa -framework WebKit -framework CoreAudio -framework AudioToolbox \
  MacAudioMonitor.swift MiniPlayerController.swift main.swift -o "$app/Contents/MacOS/FeiniuMusic"
cp -X mini.html "$app/Contents/Resources/"
python3 - "$url" "$app/Contents/Info.plist" <<'PY'
import sys, plistlib
with open(sys.argv[2],"wb") as f:
    plistlib.dump(dict(CFBundleExecutable="FeiniuMusic", CFBundleName="FnOS Music Enhancer",
        CFBundleIdentifier="org.fnosmusic.enhancer", CFBundlePackageType="APPL",
        CFBundleShortVersionString="0.1.0", CFBundleVersion="1", LSMinimumSystemVersion="14.0",
        NSPrincipalClass="NSApplication", NSHighResolutionCapable=True,
        NSLocalNetworkUsageDescription="连接你配置的飞牛音乐服务器", MusicServerURL=sys.argv[1]),f)
PY
xattr -cr "$app"
codesign --force --sign - "$app"
codesign --verify --strict "$app"
echo "$app"
