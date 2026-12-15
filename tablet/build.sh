#!/usr/bin/env bash
# 平板监听 App 手工构建（不依赖 Gradle）：aapt2 + javac + d8 + zipalign + apksigner
# 前置：JDK 17 + Android SDK（platforms;android-34、build-tools;34.0.0）
# 用法：./build.sh [输出APK路径]
#   JAVA_HOME / ANDROID_SDK_ROOT 可用环境变量指定；
#   默认找 ~/workspace/android-sdk/{jdk,sdk}（本项目开发机约定），其次系统 java / ~/Android/Sdk。
set -euo pipefail
cd "$(dirname "$0")"
OUT="${1:-$HOME/workspace/your_files/wechat-wake-tablet.apk}"

# ---- 定位 JDK ----
if [ -z "${JAVA_HOME:-}" ]; then
  for d in "$HOME/workspace/android-sdk/jdk" /usr/lib/jvm/java-17-openjdk-amd64; do
    [ -x "$d/bin/javac" ] && JAVA_HOME="$d" && break
  done
fi
JAVAC="${JAVA_HOME:+$JAVA_HOME/bin/}javac"
KEYTOOL="${JAVA_HOME:+$JAVA_HOME/bin/}keytool"
command -v "$JAVAC" >/dev/null || { echo "找不到 javac，请装 JDK 17 并设 JAVA_HOME" >&2; exit 1; }
# d8/apksigner 是 shell 脚本，靠 PATH/JAVA_HOME 找 java
[ -n "${JAVA_HOME:-}" ] && export JAVA_HOME PATH="$JAVA_HOME/bin:$PATH"

# ---- 定位 Android SDK ----
SDK="${ANDROID_SDK_ROOT:-${ANDROID_HOME:-}}"
if [ -z "$SDK" ]; then
  for d in "$HOME/workspace/android-sdk/sdk" "$HOME/Android/Sdk" /opt/android-sdk; do
    [ -d "$d/platforms" ] && SDK="$d" && break
  done
fi
[ -n "$SDK" ] && [ -d "$SDK" ] || { echo "找不到 Android SDK，请设 ANDROID_SDK_ROOT" >&2; exit 1; }
ANDROID_JAR="$SDK/platforms/android-34/android.jar"
BT="$SDK/build-tools/34.0.0"
[ -f "$ANDROID_JAR" ] || { echo "缺 platforms;android-34: $ANDROID_JAR" >&2; exit 1; }
[ -x "$BT/aapt2" ] || { echo "缺 build-tools;34.0.0: $BT" >&2; exit 1; }

BUILD=build
rm -rf "$BUILD"
mkdir -p "$BUILD/classes" "$(dirname "$OUT")"

echo "[1/5] aapt2 link"
"$BT/aapt2" link \
  -o "$BUILD/unsigned.apk" \
  -I "$ANDROID_JAR" \
  --manifest AndroidManifest.xml \
  --min-sdk-version 26 \
  --target-sdk-version 34 \
  --version-code 2 \
  --version-name 1.1

echo "[2/5] javac"
find src -name '*.java' > "$BUILD/sources.txt"
"$JAVAC" -source 8 -target 8 -encoding UTF-8 \
  -bootclasspath "$ANDROID_JAR" \
  -d "$BUILD/classes" @"$BUILD/sources.txt"

echo "[3/5] d8"
"$BT/d8" --lib "$ANDROID_JAR" --min-api 26 \
  --output "$BUILD" $(find "$BUILD/classes" -name '*.class')
# d8 在 $BUILD 生成 classes.dex

echo "[4/5] 打包 + zipalign"
cp "$BUILD/unsigned.apk" "$BUILD/with-dex.apk"
(cd "$BUILD" && zip -q with-dex.apk classes.dex)
"$BT/zipalign" -f 4 "$BUILD/with-dex.apk" "$BUILD/aligned.apk"

echo "[5/5] apksigner (debug 签名)"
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
