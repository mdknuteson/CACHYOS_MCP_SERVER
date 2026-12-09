#!/usr/bin/env bash
# Wireless OTA deploy for AI_OS Eye OS (Galaxy Note 4) over Wi-Fi ADB :5555 (no USB cable needed)
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"
TARGET="${1:-192.168.8.229:5555}"

"$ROOT/build.sh"
adb connect "$TARGET"
adb -s "$TARGET" install -r "$ROOT/build/aios-eye.apk"
for perm in CAMERA ACCESS_FINE_LOCATION ACCESS_COARSE_LOCATION BODY_SENSORS RECORD_AUDIO; do
  adb -s "$TARGET" shell pm grant com.aios.eye "android.permission.$perm" 2>/dev/null || true
done
adb -s "$TARGET" shell am start -n com.aios.eye/.MainActivity
echo "Wireless OTA deployed to $TARGET"
