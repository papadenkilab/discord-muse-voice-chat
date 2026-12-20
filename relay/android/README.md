# Android 対応について

結論: **Android はネイティブアプリ (方式B) が実機で通し確認済み。Termux (方式A) は未検証。**
コード自体は共通 (`relay/` 配下) で、プラットフォーム差は入口スクリプトと
依存の入れ方だけに閉じている。

## 方式A: Termux (最小実装・同梱)

- `setup_termux.sh` / `run_termux.sh`。共通コードをそのまま実行する。
- VAD はエネルギーVAD固定想定 (`vad_engine: "energy"`)。
  Silero VAD 用 sherpa-onnx は Android 向け wheel が無く入れない。
  コード側は sherpa-onnx が無ければ自動でエネルギーVADへ落ちる。
- 最大の関門は `davey` (DAVE E2EE の Rust 拡張)。Android 向け wheel が
  無いため、Termux 上で Rust + maturin によるソースビルドが必要。
  公開事例ではビルドに 10〜20 分程度かかり、Python 3.13 +
  discord.py 2.7.1 の組み合わせで Termux 上の音声 Bot が動作したと
  報告されている:
  https://github.com/sajidbytes/ytbeats
  本リポジトリの手順はその事例 (libsodium/libopus/libffi/clang、
  `SODIUM_INSTALL=system`、`ANDROID_API_LEVEL` 設定) を踏襲したもので、
  **こちらの実機では未検証**。davey の版固定 (0.1.6) でビルドが通るかも
  未確認。
- ffmpeg は不要 (返答 wav/opus は自前デコード。opus は Termux の
  `libopus` パッケージを使う)。
- 常駐時の注意: Android のバッテリー最適化で Termux が止められやすい。
  最適化の無効化と `termux-wake-lock` の併用が前提になる見込み。

## 方式B: ネイティブ Android アプリ (実機確認済み)

`../android-app/` に Java 製アプリがある (v0.1.1)。Foreground Service
常駐、Discord Gateway / Voice Gateway / UDP / DAVE (libdave-jvm、
arm64-v8a) 自前実装、voice_bridge 互換APIサーバー、エネルギーVAD。
対象VCに人がいる間だけ参加する。ビルド・使い方・既知の制限は
`../android-app/README.md` を参照。Pixel 8a + Tailscale 経由で、
VC参加・挨拶・復唱・Muse返答まで通し確認済み (2026-12-20)。

## 方式C: 実用上の代替

中継は Windows PC (または小型 Linux 機) で動かし、Android は
Discord アプリで VC に参加する側に回る。現行 HA アドオン方式と
同じ役割分担で、最も確実。
