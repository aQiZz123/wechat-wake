#!/usr/bin/env bash
# 通知助手 APK 手工构建：aapt2 + javac + d8 + zipalign + apksigner（debug 签名）
# 用法：./build.sh [输出APK路径]，默认 ../magisk/helper.apk
set -euo pipefail
cd "$(dirname "$0")"
OUT="${1:-$PWD/../magisk/helper.apk}"

if [ -z "${JAVA_HOME:-}" ]; then
  for d in "$HOME/workspace/android-sdk/jdk" /usr/lib/jvm/java-17-openjdk-amd64; do
    [ -x "$d/bin/javac" ] && JAVA_HOME="$d" && break
  done
fi
JAVAC="${JAVA_HOME:+$JAVA_HOME/bin/}javac"
KEYTOOL="${JAVA_HOME:+$JAVA_HOME/bin/}keytool"
command -v "$JAVAC" >/dev/null || { echo "找不到 javac，请装 JDK 17 并设 JAVA_HOME" >&2; exit 1; }
[ -n "${JAVA_HOME:-}" ] && export JAVA_HOME PATH="$JAVA_HOME/bin:$PATH"

SDK="${ANDROID_SDK_ROOT:-${ANDROID_HOME:-}}"
if [ -z "$SDK" ]; then
  for d in "$HOME/workspace/android-sdk/sdk" "$HOME/Android/Sdk" /opt/android-sdk; do
    [ -d "$d/platforms" ] && SDK="$d" && break
  done
fi
[ -n "$SDK" ] && [ -d "$SDK" ] || { echo "找不到 Android SDK，请设 ANDROID_SDK_ROOT" >&2; exit 1; }
ANDROID_JAR="$SDK/platforms/android-34/android.jar"
BT="$SDK/build-tools/34.0.0"

BUILD=build
rm -rf "$BUILD"
mkdir -p "$BUILD/classes" "$(dirname "$OUT")"

"$BT/aapt2" link -o "$BUILD/unsigned.apk" -I "$ANDROID_JAR" \
  --manifest AndroidManifest.xml \
  --min-sdk-version 26 --target-sdk-version 34 \
  --version-code 1 --version-name 1.0

find src -name '*.java' > "$BUILD/sources.txt"
"$JAVAC" -source 8 -target 8 -encoding UTF-8 \
  -bootclasspath "$ANDROID_JAR" -d "$BUILD/classes" @"$BUILD/sources.txt"

"$BT/d8" --lib "$ANDROID_JAR" --min-api 26 \
  --output "$BUILD" $(find "$BUILD/classes" -name '*.class')

cp "$BUILD/unsigned.apk" "$BUILD/with-dex.apk"
(cd "$BUILD" && zip -q with-dex.apk classes.dex)
"$BT/zipalign" -f 4 "$BUILD/with-dex.apk" "$BUILD/aligned.apk"

KEYSTORE="${DEBUG_KEYSTORE:-$HOME/.android/debug.keystore}"
if [ ! -f "$KEYSTORE" ]; then
  mkdir -p "$(dirname "$KEYSTORE")"
  "$KEYTOOL" -genkeypair -keystore "$KEYSTORE" -storepass android -keypass android \
    -alias androiddebugkey -keyalg RSA -keysize 2048 -validity 10000 \
    -dname "CN=Android Debug,O=Android,C=US" >/dev/null 2>&1
fi
"$BT/apksigner" sign --ks "$KEYSTORE" --ks-pass pass:android --key-pass pass:android \
  --out "$OUT" "$BUILD/aligned.apk"
"$BT/apksigner" verify "$OUT"
echo "完成: $OUT ($(du -h "$OUT" | cut -f1))"
"$BT/aapt2" dump badging "$OUT" | head -5
