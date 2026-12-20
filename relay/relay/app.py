"""中継アプリの入口。

使い方:
  python -m relay.app                 # config.json で起動
  python -m relay.app --config path   # 設定ファイル指定
  python -m relay.app --check         # 設定・依存の確認だけ (接続しない)
  python -m relay.app --self-test     # オフライン自己診断
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import shutil
import sys

from . import __version__
from .bridge_server import RelayBridgeServer
from .config import ConfigError, RelayConfig, load_config
from .local_bridge import LocalBridge
from .storage import VoiceBridgeStore
from .voice_bot import VoiceBot


def check_environment(cfg: RelayConfig) -> int:
    """設定と依存ライブラリの有無を表示する (外部接続なし)。

    設定NG・必須依存NG・DAVE前提NGのいずれかで終了コード1を返す
    (任意依存の不足は警告のみで0)。
    """
    print(f"Discord Voice Relay v{__version__}")
    print(f"Python: {sys.version.split()[0]} ({sys.platform})")
    all_ok = True
    try:
        cfg.validate()
        print("設定: OK (トークン類は表示しません)")
    except ConfigError as e:
        all_ok = False
        print(f"設定: NG\n{e}")
    print(f"待ち受け: {cfg.bind_host}:{cfg.bind_port} "
          f"({'HTTPS' if cfg.tls_cert_file else 'HTTP'})")
    for warning in cfg.bind_warnings():
        print(f"警告: {warning}")
    print(f"発話許可リスト: "
          + (f"{len(cfg.allowed_user_ids)}件"
             if cfg.allowed_user_ids else "未設定 (人間全員、他Bot除外)"))
    print(f"データ保存先: {cfg.data_path()}")
    print(f"VAD: {cfg.vad_engine} (無音確定 {cfg.vad_silence}秒) / "
          f"割り込み: {'有効' if cfg.barge_in_enabled else '無効'}")

    def report(name: str, import_name: str, hint: str) -> bool:
        try:
            module = __import__(import_name)
            version = getattr(module, "__version__", "")
            print(f"{name}: OK {version}".rstrip())
            return True
        except Exception as e:  # noqa: BLE001
            print(f"{name}: NG ({e!r}) - {hint}")
            return False

    ok = report("discord.py", "discord",
                "pip install -r requirements.txt")
    ok = report("discord-ext-voice-recv", "discord.ext.voice_recv",
                "pip install -r requirements.txt") and ok
    ok = report("davey (DAVE復号)", "davey",
                "pip install -r requirements.txt") and ok
    ok = report("PyNaCl", "nacl", "pip install -r requirements.txt") and ok
    if not ok:
        all_ok = False
    if ok:
        from . import dave_patch

        problems = dave_patch.check_patch_prerequisites()
        if problems:
            all_ok = False
            print("DAVEパッチ前提: NG")
            for problem in problems:
                print(f"  - {problem}")
        else:
            print("DAVEパッチ前提: OK")
        try:
            import discord.opus

            if not discord.opus.is_loaded():
                discord.opus.load_opus("opus")
            print("libopus (opus返答の再生): OK")
        except Exception as e:  # noqa: BLE001
            print(f"libopus (opus返答の再生): NG ({e!r}) - "
                  "ffmpegを入れるかワーカー側 reply_format=wav に")
    silero_ok = report("sherpa-onnx (Silero VAD、任意)", "sherpa_onnx",
                       "無ければエネルギーVADで動作")
    if cfg.vad_engine == "silero" and not silero_ok:
        print("  → Silero指定ですが sherpa-onnx が無いため"
              "エネルギーVADで起動します")
    ffmpeg = shutil.which("ffmpeg")
    print(f"ffmpeg (任意フォールバック): {ffmpeg or 'なし (通常は不要)'}")
    print(f"確認結果: {'OK' if all_ok else 'NG (上記のNGを解消してください)'}")
    return 0 if all_ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=f"Discord Voice Relay v{__version__} "
                    "(HAなしで動くVC中継)")
    parser.add_argument("--config", default=None,
                        help="設定ファイル (既定: ./config.json)")
    parser.add_argument("--check", action="store_true",
                        help="設定・依存の確認だけして終了")
    parser.add_argument("--self-test", action="store_true",
                        help="オフライン自己診断を実行して終了")
    parser.add_argument("--version", action="store_true",
                        help="バージョンを表示して終了")
    args = parser.parse_args(argv)

    if args.version:
        print(__version__)
        return 0
    if args.self_test:
        from .self_test import run_self_test

        return run_self_test()

    try:
        cfg = load_config(args.config)
    except ConfigError as e:
        print(f"[relay] {e}", flush=True)
        return 2
    if args.check:
        return check_environment(cfg)
    try:
        cfg.validate()
    except ConfigError as e:
        print("[relay] 設定が不足しています。config.example.json を"
              f"コピーして config.json を作ってください:\n{e}", flush=True)
        return 2

    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # LOG_LEVEL=quiet|normal|verbose (既定normal)。ライブラリINFOは
    # verboseのときだけ出す
    from . import loglevel

    loglevel.configure_library_logging()

    from . import dave_patch

    problems = dave_patch.check_patch_prerequisites()
    if problems:
        print("[relay] 内部APIチェックに失敗しました。"
              "requirements.txt の版で入れてください:")
        for problem in problems:
            print(f"  - {problem}")
        return 2
    dave_patch.apply_dave_patch()

    try:
        store = VoiceBridgeStore(cfg.data_path())
    except OSError as e:
        print(f"[relay] データ保存先を使えません "
              f"({cfg.data_path()}): {e}", flush=True)
        return 2
    tls_cert, tls_key = cfg.tls_paths()  # 相対パスは設定ファイル基準
    try:
        server = RelayBridgeServer(
            store, cfg.bridge_token, host=cfg.bind_host, port=cfg.bind_port,
            tls_cert_file=tls_cert, tls_key_file=tls_key,
        )
    except (OSError, ValueError) as e:
        print(f"[relay] APIサーバーを起動できません "
              f"({cfg.bind_host}:{cfg.bind_port}): {e}", flush=True)
        return 2
    server.start()
    print(f"[relay] Discord Voice Relay v{__version__} 起動 "
          f"(ワーカー接続先: {server.scheme}://<このPCのアドレス>:"
          f"{cfg.bind_port}、bridge_token は config.json と同じ値)",
          flush=True)
    for warning in cfg.bind_warnings():
        print(f"[relay] 注意: {warning}", flush=True)
    bot = VoiceBot(cfg, LocalBridge(store))
    try:
        return asyncio.run(bot.run())
    except KeyboardInterrupt:
        print("[relay] 中断しました", flush=True)
        return 130
    except Exception as e:  # noqa: BLE001 - ログイン失敗等を終了コードへ
        print(f"[relay] Botが異常終了しました: {e!r}", flush=True)
        return 1
    finally:
        server.shutdown()


if __name__ == "__main__":
    sys.exit(main())
