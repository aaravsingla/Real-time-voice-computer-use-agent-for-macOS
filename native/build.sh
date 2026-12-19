#!/bin/bash
# Builds blinkerd + arena and wraps blinkerd in Blinker.app so macOS permissions attach to "Blinker".
set -euo pipefail
cd "$(dirname "$0")"
swift build -c release
APP=.build/Blinker.app
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS"
cp .build/release/blinkerd "$APP/Contents/MacOS/blinkerd"
cp Sources/blinkerd/Info.plist "$APP/Contents/Info.plist"
# ad-hoc signature: re-enable Blinker in Privacy & Security after each rebuild
codesign --force --sign - --identifier dev.blinker.Blinker "$APP"
echo "built $APP"
