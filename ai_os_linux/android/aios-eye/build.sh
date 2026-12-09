#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"
SDK="${ANDROID_SDK_ROOT:-$HOME/.local/share/android-sdk}"
BT="$SDK/build-tools/35.0.0"
[[ -d "$BT" ]] || BT="$SDK/build-tools/34.0.0"
PLATFORM="$SDK/platforms/android-28/android.jar"   # compile target only
MINSDK=21
TARGETSDK=23
BUILD="$ROOT/build"
KEYSTORE="$SDK/aios-eye.jks"

rm -rf "$BUILD"
mkdir -p "$BUILD/gen" "$BUILD/obj" "$BUILD/dex"

# Create local signing key once
if [[ ! -f "$KEYSTORE" ]]; then
  keytool -genkeypair -v -keystore "$KEYSTORE" -storepass aios1234 -keypass aios1234 \
    -alias aios -keyalg RSA -keysize 2048 -validity 10000 \
    -dname "CN=AI_OS Eye, O=AI_OS, C=US" >/dev/null 2>&1
fi

# Package manifest + resources
"$BT/aapt2" link \
  --manifest "$ROOT/AndroidManifest.xml" \
  -I "$PLATFORM" \
  --java "$BUILD/gen" \
  -o "$BUILD/unaligned.apk" \
  --min-sdk-version "$MINSDK" \
  --target-sdk-version "$TARGETSDK"

# Compile Java 8 bytecode against Android 23 SDK
javac --release 8 -g:none -cp "$PLATFORM" -d "$BUILD/obj" \
  $(find "$ROOT/src" "$BUILD/gen" -name '*.java')

# Convert to DEX
"$BT/d8" --min-api "$MINSDK" --lib "$PLATFORM" --output "$BUILD/dex" \
  $(find "$BUILD/obj" -name '*.class')

# Add classes.dex to APK, align, and sign (v1+v2 for Android 6.0.1!)
python3 -c 'import sys, zipfile
with zipfile.ZipFile(sys.argv[1], "a", compression=zipfile.ZIP_DEFLATED) as z:
    z.write(sys.argv[2], "classes.dex")
' "$BUILD/unaligned.apk" "$BUILD/dex/classes.dex"
"$BT/zipalign" -f 4 "$BUILD/unaligned.apk" "$BUILD/aligned.apk"
"$BT/apksigner" sign --ks "$KEYSTORE" --ks-pass pass:aios1234 --key-pass pass:aios1234 \
  --v1-signing-enabled true --v2-signing-enabled true \
  --out "$BUILD/aios-eye.apk" "$BUILD/aligned.apk"

echo "Built $BUILD/aios-eye.apk ($(stat -c%s "$BUILD/aios-eye.apk") bytes)"
