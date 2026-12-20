#!/data/data/com.termux/files/usr/bin/bash
# Discord Voice Relay セットアップ (Android / Termux) - 最小実装・実機未検証
#
# 前提: F-Droid 版 Termux。davey (Rust拡張) は Android 向け wheel が
# 無いためソースビルドが必要で、10〜20分程度かかる場合がある
# (電源接続推奨)。Silero VAD (sherpa-onnx) は入れずエネルギーVADで動く。
set -e
cd "$(dirname "$0")"

pkg update -y
pkg install -y python libsodium libopus libffi clang make binutils rust

# PyNaCl は Termux の libsodium を使う
SODIUM_INSTALL=system pip install "PyNaCl==1.5.0"
pip install "discord.py==2.7.1" "discord-ext-voice-recv==0.5.2a179"

# davey をソースビルド (maturin 経由)
export ANDROID_API_LEVEL="$(getprop ro.build.version.sdk)"
pip install maturin
pip install --no-build-isolation "davey==0.1.6"

if [ ! -f config.json ]; then
  cp config.example.json config.json
  echo "[setup] config.json を作成しました。編集して"
  echo "        discord_bot_token / voice_channel_id / bridge_token を入力し、"
  echo "        vad_engine は energy にしてください。"
fi
python run_relay.py --self-test
python run_relay.py --check || true
echo "[setup] 完了。起動は ./run_termux.sh (停止は Ctrl+C)"
echo "[setup] 常駐させる場合は Termux のバッテリー最適化を無効化し、"
echo "        termux-wake-lock の併用を検討してください。"
