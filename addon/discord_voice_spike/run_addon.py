#!/usr/bin/env python3
"""HAアドオン用ラッパー: /data/options.json を環境変数に変換して実行する。

mode=hybrid (既定): voice_bot.py がVC参加者の入退室に合わせて参加し、
  発話音声を HA統合 voice_bridge API (Supervisor経由) へPOST、返答音声を
  同APIから取得して再生する (宅内STT/TTS不使用、Discordテキスト
  チャンネルへの投稿なし)。
mode=conversation: voice_bot.py がVCに常駐し宅内STT/TTSで相槌を返す。
mode=spike: spike.py を1回実行する (参加→ビープ→録音)。
conversation/hybrid で子プロセスが終了したら、その終了コードで
アドオン自体も終了する (死んだBotが「開始中」に見えないように)。
spike のみ終了後に待機する。再実行はアドオンの再起動で行う。
SIGTERM/SIGINT は子プロセスへ転送し、猶予内に終わらなければ
SIGKILL へエスカレーションする (2回目の停止要求では即時)。
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

OPTIONS_PATH = Path(os.environ.get("OPTIONS_PATH", "/data/options.json"))
OUT_DIR = os.environ.get("SPIKE_OUT_DIR", "/share/discord-voice-spike")
# 設定ファイルの読み取り上限 (巨大ファイルでメモリを食い潰さない)
MAX_OPTIONS_BYTES = 1024 * 1024
# 停止要求を子へ転送してから SIGKILL するまでの猶予 (秒)。
# Supervisor 側の停止タイムアウトより短くし、親が先に畳む。
STOP_GRACE_SECONDS = 5.0


def load_options(path: Path = OPTIONS_PATH) -> dict:
    """options.json を上限付きで読む。非dict・超過は ValueError。"""
    with path.open("rb") as fh:
        raw = fh.read(MAX_OPTIONS_BYTES + 1)
    if len(raw) > MAX_OPTIONS_BYTES:
        raise ValueError(
            f"設定ファイルが上限 {MAX_OPTIONS_BYTES} bytes を超えています")
    options = json.loads(raw.decode("utf-8"))
    if not isinstance(options, dict):
        raise ValueError("設定ファイルがオブジェクト形式ではありません")
    return options


def options_to_env(options: dict) -> dict[str, str]:
    """アドオン設定を各スクリプト用の環境変数に変換する。"""
    return {
        "MODE": str(options.get("mode") or "hybrid").strip(),
        "DISCORD_BOT_TOKEN": str(options.get("bot_token") or "").strip(),
        "VOICE_CHANNEL_ID": str(options.get("voice_channel_id") or "").strip(),
        "ALLOWED_USER_IDS": str(options.get("allowed_user_ids") or "").strip(),
        "STT_LOCATION": str(options.get("stt_location") or "worker").strip(),
        "STT_ENGINE": str(options.get("stt_engine") or "sensevoice").strip(),
        # 廃止設定 (ONNX int8化)。明示された場合だけ渡して無視ログを出す
        "HAAS_QUANT": str(options.get("haas_quant") or "").strip(),
        "HAAS_MODE": str(options.get("haas_mode") or "intended").strip(),
        "HAAS_THREADS": str(options.get("haas_threads") or 0),
        "HAAS_MODEL_DIR": "/data/haas-model",
        "SENSEVOICE_MODEL_DIR": "/data/sensevoice-model",
        "WHISPER_MODEL": str(options.get("whisper_model") or "small").strip(),
        "WHISPER_MODEL_DIR": "/data/whisper-models",
        "TTS_ENGINE": str(options.get("tts_engine") or "irodori").strip(),
        "TTS_VOICE": str(options.get("tts_voice") or "ja-JP-NanamiNeural").strip(),
        "CHIBI_VOICE": str(options.get("chibi_voice") or "mio").strip(),
        "IRODORI_MODEL": str(options.get("irodori_model") or "irodori-tts-v5-mf").strip(),
        "IRODORI_VOICE_FILE": str(options.get("irodori_voice_file") or "").strip(),
        "IRODORI_THREADS": str(options.get("irodori_threads") or 0),
        "IRODORI_PRECISION": str(options.get("irodori_precision") or "f32").strip(),
        "REPLY_ECHO_TRANSCRIPT": "1" if options.get("reply_echo_transcript") else "0",
        # 話者名・文字起こし・返答文のログ出力 (既定OFF=メタ情報のみ)
        "DEBUG_LOG_CONTENT": "1" if options.get("debug_log_content") else "0",
        # ログ量 quiet/normal/verbose (既定normal。不正値はnormal扱い)
        "LOG_LEVEL": str(options.get("log_level") or "normal").strip().lower(),
        # 旧設定に項目が無ければ既定ON
        "BARGE_IN_ENABLED": "1" if options.get("barge_in_enabled", True) else "0",
        "DUPLEX_MODE": str(options.get("duplex_mode") or "duck").strip().lower(),
        "DUCK_VOLUME": str(options.get("duck_volume", 0.3)),
        "BARGE_IN_SECONDS": str(options.get("barge_in_seconds", 0.8)),
        "ECHO_GUARD_FACTOR": str(options.get("echo_guard_factor", 1.25)),
        "ECHO_GRACE_SECONDS": str(options.get("echo_grace_seconds", 0.3)),
        "FILLER_ENABLED": "1" if options.get("filler_enabled") else "0",
        "FILLER_DELAY_SECONDS": str(options.get("filler_delay_seconds", 2.5)),
        # WS直結 (試作、既定OFF)。トークンはログに出さない
        "WS_ENABLED": "1" if options.get("ws_enabled") else "0",
        "WS_URL": str(options.get("ws_url") or "").strip(),
        "WS_TOKEN": str(options.get("ws_token") or "").strip(),
        "VAD_ENGINE": str(options.get("vad_engine") or "silero").strip(),
        "UTTERANCE_FORMAT": str(
            options.get("utterance_format") or "auto").strip().lower(),
        "VAD_SILENCE_SECONDS": str(options.get("vad_silence_seconds") or 0),
        "RECORD_SECONDS": str(options.get("record_seconds") or 15),
        "SPIKE_OUT_DIR": OUT_DIR,
    }


def wait_forever(message: str) -> None:
    """再起動待ちで待機する。SIGTERM/SIGINT では必ず終了する。

    spike 終了後の待機では、子プロセスへの転送ハンドラが残っていると
    SIGTERM を受けても転送先が無く無視され、アドオンを止められなく
    なる。そのため待機に入る時点でハンドラを終了用に差し替える。
    """
    print(message, flush=True)

    def _exit(signum, _frame):
        raise SystemExit(128 + signum)

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, _exit)
    while True:
        time.sleep(3600)


def wait_for_child(proc, stop_requested: list,
                   grace_seconds: float = STOP_GRACE_SECONDS,
                   poll_interval: float = 0.1,
                   _clock=time.monotonic, _sleep=time.sleep) -> int:
    """子プロセスの終了を待ち、停止要求後は猶予付きで強制終了する。

    SIGTERM/SIGINT は呼び出し側のハンドラが子へ転送し
    stop_requested に積む。子が無視して猶予 (grace_seconds) を
    超えたら SIGKILL する。2回目の停止要求では猶予を待たず
    即座に SIGKILL する (止めたいのに止まらない状態を残さない)。
    停止要求が無い通常終了では何もしない。
    """
    deadline = None
    killed = False
    while True:
        returncode = proc.poll()
        if returncode is not None:
            return returncode
        if stop_requested and not killed:
            now = _clock()
            if deadline is None:
                deadline = now + grace_seconds
            if len(stop_requested) >= 2 or now >= deadline:
                print(
                    "[addon] 子プロセスが停止要求に応じないため"
                    "強制終了します (SIGKILL)",
                    flush=True,
                )
                try:
                    proc.kill()
                except OSError:
                    pass
                killed = True
        _sleep(poll_interval)


def main() -> int:
    try:
        options = load_options()
    except (OSError, ValueError) as e:
        wait_forever(
            f"[addon] 設定ファイル {OPTIONS_PATH} を読めませんでした: {e}\n"
            "[addon] アドオンの設定タブで bot_token と voice_channel_id を入力して、"
            "アドオンを再起動してください。"
        )
        return 0

    env = options_to_env(options)
    missing = [k for k in ("DISCORD_BOT_TOKEN", "VOICE_CHANNEL_ID") if not env[k]]
    if missing:
        wait_forever(
            "[addon] 未設定の項目があります: "
            + ", ".join(missing)
            + "\n[addon] アドオンの設定タブで bot_token と voice_channel_id を入力して、"
            "アドオンを再起動してください。（待機中。再起動ループはしません）"
        )
        return 0

    mode = str(options.get("mode") or "hybrid").strip()

    # 使っていないモデルキャッシュの自動削除 (モデル読み込み前)。
    # spike モードはモデルを使わないので掃除しない。
    if mode != "spike" and options.get("cleanup_unused_models", True):
        try:
            from cleanup import cleanup_unused_models

            cleanup_unused_models(
                # hybrid+stt_location=worker は宅内STT不使用のため none
                stt_engine=("none" if mode == "hybrid"
                            and env["STT_LOCATION"] != "ha"
                            else env["STT_ENGINE"]),
                haas_dir=env["HAAS_MODEL_DIR"],
                haas_quant=env["HAAS_QUANT"],
                whisper_model=env["WHISPER_MODEL"],
                whisper_dir=env["WHISPER_MODEL_DIR"],
                sensevoice_dir=env["SENSEVOICE_MODEL_DIR"],
                # hybridは chibi 以外宅内TTS不使用のため edge 相当
                # (irodoriキャッシュ削除対象)。chibiはモデル同梱で削除対象なし
                tts_engine=(env["TTS_ENGINE"] if env["TTS_ENGINE"] == "chibi"
                            else "edge") if mode == "hybrid"
                else env["TTS_ENGINE"],
                irodori_model=env["IRODORI_MODEL"],
                irodori_home=os.environ.get("IRODORI_HOME", "/data/irodori"),
            )
        except Exception as e:  # noqa: BLE001 - 掃除の失敗で起動を止めない
            print(f"[addon] 警告: モデル自動削除でエラー: {e!r}", flush=True)

    if mode == "spike":
        Path(OUT_DIR).mkdir(parents=True, exist_ok=True)
        script = "/app/spike.py"
        print(f"[addon] spike モード: {script} を実行します（録音の保存先: {OUT_DIR}）", flush=True)
    else:
        script = "/app/voice_bot.py"
        print(f"[addon] {mode} モード: {script} を常駐起動します", flush=True)

    stop_requested = []
    proc_holder: list = []

    def forward(signum, _frame):
        stop_requested.append(signum)
        proc = proc_holder[0] if proc_holder else None
        if proc is not None and proc.poll() is None:
            proc.send_signal(signum)

    # 子プロセス起動前にハンドラを入れる (起動直後の停止要求で
    # 親だけ死んで子が孤児になる競合を避ける)
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, forward)
    proc = subprocess.Popen(
        [sys.executable, script],
        env={**os.environ, **env},
    )
    proc_holder.append(proc)
    if stop_requested and proc.poll() is None:
        proc.send_signal(stop_requested[-1])
    returncode = wait_for_child(proc, stop_requested)
    if mode == "spike" and stop_requested:
        # 停止要求で終わった場合は待機せず終了する
        return 0
    if mode == "spike":
        wait_forever(
            f"[addon] 終了しました（{script} 終了コード {returncode}）。"
            "ログを確認したらアドオンを停止してください。再実行はアドオンの再起動で。"
        )
        return 0
    # 常駐モードの子が死んだらアドオンも終了コード付きで止まる
    # (HA上で停止状態として見える。再実行はアドオンの再起動で)
    print(
        f"[addon] {script} が終了しました（終了コード {returncode}）。"
        "アドオンを終了します。再実行はアドオンの再起動で。",
        flush=True,
    )
    if stop_requested:
        return 0  # アドオン停止に伴う正常終了
    return returncode if returncode != 0 else 1


if __name__ == "__main__":
    sys.exit(main())
