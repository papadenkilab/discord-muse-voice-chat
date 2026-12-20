#!/usr/bin/env bash
# Gradleを使わず、Android SDKコマンドラインツールだけでAPKをビルドする。
# (discord-recorder-android/build.sh の方式を流用)
# 必要: JDK 17 (PATH か JAVA_HOME)、curl、unzip、sha256sum (または shasum)
# Android SDK は ANDROID_HOME / ANDROID_SDK_ROOT があればそれを使い、
# 無ければこのフォルダの .android-sdk へダウンロードする。
#
# バージョンは APK を作るたびに必ず上げること:
#   AndroidManifest.xml の versionCode と versionName を両方更新してから実行。
#   成果物は dist/discord-muse-voice-v<versionName>.apk になる。
set -euo pipefail
cd "$(dirname "$0")"

# JDK: PATH、無ければ JAVA_HOME を使う (個人環境の配置は前提にしない)
if ! command -v javac >/dev/null 2>&1 && [ -n "${JAVA_HOME:-}" ] \
    && [ -x "$JAVA_HOME/bin/javac" ]; then
  export PATH="$JAVA_HOME/bin:$PATH"
fi
command -v javac >/dev/null 2>&1 || { echo "javac が見つかりません (JDK 17 を PATH か JAVA_HOME に設定してください)"; exit 1; }

# Android SDK: ANDROID_HOME / ANDROID_SDK_ROOT → ローカルへダウンロード
PLATFORM="${ANDROID_PLATFORM:-android-34}"
BUILD_TOOLS="${ANDROID_BUILD_TOOLS:-34.0.0}"
SDK_ENV="${ANDROID_HOME:-${ANDROID_SDK_ROOT:-}}"
if [ -n "$SDK_ENV" ] && [ -f "$SDK_ENV/platforms/$PLATFORM/android.jar" ]; then
  SDK_DIR="$SDK_ENV"
else
  SDK_DIR="$PWD/.android-sdk"
  CMDTOOLS_ZIP="commandlinetools-linux-11076708_latest.zip"
  # 上記zipのSHA-256 (dl.google.com 配布物。公式リポジトリXMLの
  # SHA-1 d313adb7aedccf6cf0cfca51ec180f0059f5f8f8 / サイズ
  # 153607504 と一致する実物から算出して固定)。バージョンを上げる
  # ときは両方更新すること。platform/build-tools は sdkmanager が
  # 公式リポジトリのチェックサムで検証する。
  CMDTOOLS_SHA256="2d2d50857e4eb553af5a6dc3ad507a17adf43d115264b1afc116f95c92e5e258"
  if [ ! -x "$SDK_DIR/cmdline-tools/latest/bin/sdkmanager" ]; then
    echo "Android SDKコマンドラインツールを取得します..."
    mkdir -p "$SDK_DIR/cmdline-tools"
    curl -fL -o "$SDK_DIR/cmdtools.zip" \
      "https://dl.google.com/android/repository/$CMDTOOLS_ZIP"
    if command -v sha256sum >/dev/null 2>&1; then
      ACTUAL_SHA256="$(sha256sum "$SDK_DIR/cmdtools.zip" | cut -d' ' -f1)"
    elif command -v shasum >/dev/null 2>&1; then
      ACTUAL_SHA256="$(shasum -a 256 "$SDK_DIR/cmdtools.zip" | cut -d' ' -f1)"
    else
      echo "sha256sum / shasum が無いためチェックサム検証できません"
      rm -f "$SDK_DIR/cmdtools.zip"
      exit 1
    fi
    if [ "$ACTUAL_SHA256" != "$CMDTOOLS_SHA256" ]; then
      echo "チェックサム不一致のため中止します: $ACTUAL_SHA256"
      rm -f "$SDK_DIR/cmdtools.zip"
      exit 1
    fi
    echo "チェックサムOK: $CMDTOOLS_ZIP"
    unzip -q -o "$SDK_DIR/cmdtools.zip" -d "$SDK_DIR/cmdline-tools"
    rm -f "$SDK_DIR/cmdtools.zip"
    mv "$SDK_DIR/cmdline-tools/cmdline-tools" "$SDK_DIR/cmdline-tools/latest"
  fi
  if [ ! -f "$SDK_DIR/platforms/$PLATFORM/android.jar" ] || \
     [ ! -x "$SDK_DIR/build-tools/$BUILD_TOOLS/aapt2" ]; then
    SDKMANAGER="$SDK_DIR/cmdline-tools/latest/bin/sdkmanager"
    yes | "$SDKMANAGER" --licenses > /dev/null 2>&1 || true
    "$SDKMANAGER" "platforms;$PLATFORM" "build-tools;$BUILD_TOOLS" > /dev/null
  fi
fi
export ANDROID_HOME="$SDK_DIR"
echo "SDK: $SDK_DIR"

VERSION_NAME="$(grep -o 'android:versionName="[^"]*"' AndroidManifest.xml | head -1 | cut -d'"' -f2)"
VERSION_CODE="$(grep -o 'android:versionCode="[^"]*"' AndroidManifest.xml | head -1 | cut -d'"' -f2)"
echo "バージョン: v$VERSION_NAME (versionCode $VERSION_CODE)"
OUT_APK="dist/discord-muse-voice-v$VERSION_NAME.apk"

BT="$SDK_DIR/build-tools/$BUILD_TOOLS"
ANDROID_JAR="$SDK_DIR/platforms/$PLATFORM/android.jar"
BUILD="$PWD/build"
rm -rf "$BUILD"
mkdir -p "$BUILD/classes" "$BUILD/dex" dist

echo "リソースをコンパイル..."
"$BT/aapt2" compile --dir res -o "$BUILD/res.zip"
# assets/ (chibi-tts モデル・WASM 約11MB) があれば同梱する
ASSETS_ARGS=()
if [ -d assets ]; then
  ASSETS_ARGS=(-A assets)
fi
"$BT/aapt2" link -o "$BUILD/app-unsigned.apk" \
  -I "$ANDROID_JAR" \
  --manifest AndroidManifest.xml \
  --min-sdk-version 26 --target-sdk-version 34 \
  "${ASSETS_ARGS[@]}" \
  "$BUILD/res.zip"

echo "Javaをコンパイル..."
find src -name '*.java' > "$BUILD/sources.txt"
javac -encoding UTF-8 -source 8 -target 8 -classpath "$ANDROID_JAR" \
  -d "$BUILD/classes" @"$BUILD/sources.txt"

echo "dex化..."
"$BT/d8" --lib "$ANDROID_JAR" --min-api 26 --output "$BUILD/dex" \
  $(find "$BUILD/classes" -name '*.class')

cd "$BUILD/dex"
zip -q ../app-unsigned.apk classes.dex
cd ../..

# DAVE用ネイティブライブラリ (arm64-v8a のみ。入手元は libs/arm64-v8a/README.md)
if ls libs/arm64-v8a/*.so >/dev/null 2>&1; then
  echo "ネイティブライブラリを同梱..."
  mkdir -p "$BUILD/apk-lib/lib/arm64-v8a"
  cp libs/arm64-v8a/*.so "$BUILD/apk-lib/lib/arm64-v8a/"
  (cd "$BUILD/apk-lib" && zip -q -r ../app-unsigned.apk lib)
else
  echo "警告: libs/arm64-v8a/*.so がありません (Discord VC参加は無効になります)"
fi

echo "署名..."
# リリース署名: 環境変数 RELEASE_KEYSTORE / RELEASE_KEYSTORE_PASSWORD /
# RELEASE_KEY_ALIAS / RELEASE_KEY_PASSWORD を全て設定するとリリース鍵で署名する。
# 未設定の場合はデバッグ鍵（配布用ではない）で署名する。
# 署名鍵はビルドごとに作り直さない（更新インストールできるように保持する。
# 鍵を失うと既存インストールへの上書き更新ができなくなる）
"$BT/zipalign" -f 4 "$BUILD/app-unsigned.apk" "$BUILD/app-aligned.apk"
if [ -n "${RELEASE_KEYSTORE:-}" ]; then
  : "${RELEASE_KEYSTORE_PASSWORD:?RELEASE_KEYSTORE_PASSWORD が未設定です}"
  : "${RELEASE_KEY_ALIAS:?RELEASE_KEY_ALIAS が未設定です}"
  : "${RELEASE_KEY_PASSWORD:?RELEASE_KEY_PASSWORD が未設定です}"
  [ -f "$RELEASE_KEYSTORE" ] || { echo "リリース鍵が見つかりません: $RELEASE_KEYSTORE"; exit 1; }
  echo "リリース署名で署名します (alias: $RELEASE_KEY_ALIAS)"
  "$BT/apksigner" sign --ks "$RELEASE_KEYSTORE" \
    --ks-pass "pass:$RELEASE_KEYSTORE_PASSWORD" \
    --ks-key-alias "$RELEASE_KEY_ALIAS" \
    --key-pass "pass:$RELEASE_KEY_PASSWORD" \
    --out "$OUT_APK" "$BUILD/app-aligned.apk"
else
  echo "警告: RELEASE_KEYSTORE 未設定のためデバッグ署名でビルドします (配布用ではありません)"
  KEYSTORE="$PWD/debug.keystore"
  if [ ! -f "$KEYSTORE" ]; then
    keytool -genkeypair -keystore "$KEYSTORE" -storepass android -keypass android \
      -alias debug -keyalg RSA -keysize 2048 -validity 3650 \
      -dname "CN=Discord Muse Voice Debug" > /dev/null 2>&1
  fi
  "$BT/apksigner" sign --ks "$KEYSTORE" --ks-pass pass:android \
    --out "$OUT_APK" "$BUILD/app-aligned.apk"
fi
"$BT/apksigner" verify "$OUT_APK"
echo "完了: $OUT_APK"
