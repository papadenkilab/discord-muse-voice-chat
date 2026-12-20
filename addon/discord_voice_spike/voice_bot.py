#!/usr/bin/env python3
"""Discord ボイス常駐ボット (第2段階): 聞く → 文字起こし → 定型返答を読み上げ。

- VCに常駐し、話者ごとにVADで発話を区切る (vad.py。既定はSilero、
  VAD_ENGINE=energy で従来のエネルギーVAD)
- 文字起こしは宅内エンジン (既定 SenseVoice / sherpa-onnx、代替 faster-whisper)
- 返答を合成して再生 (既定 irodori-cpu で宅内合成、代替 edge-tts)。
  再生中も録音・VADを続け、割り込み発話 (高め閾値で0.4秒有声) を検知したら
  再生を止めてその発話を処理する (BARGE_IN_ENABLED=0 で従来の半二重)
- 既定の返答は発話内容を含まない相槌のみ。
  REPLY_ECHO_TRANSCRIPT=1 のときだけ「『〜』と聞こえました」と復唱する
  (tts_engine=edge の場合、発話内容が edge-tts 経由で外部送信される。irodori なら宅内完結)
- MODE=hybrid: 宅内STT/TTSを使わず、発話音声そのものを HA統合
  voice_bridge API (Supervisor経由 http://supervisor/core/api/voice_bridge/...)
  へPOSTし、返答音声 (opus/wav) を同APIからポーリング取得してVCで再生する。
  Discordテキストチャンネルへの投稿はしない。
  文字起こしと返答合成はVM側で行う。
  hybrid時はVCに常駐せず、対象VCにBot以外のメンバーがいる間だけ参加する
  (voice state監視。参加時にjoined、全員退出で退出してleftを送る。
   返答ポーリングも参加中のみ)
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import traceback
import uuid
from collections import deque
import wave
import io
import time
from pathlib import Path

import dave_patch
import loglevel
import reflex
import ws_proto
from ws_client import WsClient
import stt
from loglevel import emit
import tts
import voice_bridge
from vad import BYTES_PER_SECOND, BargeInDetector, UtteranceSegmenter

logging.basicConfig(
    level=logging.INFO,
    stream=sys.stderr,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
# ライブラリ (discord.py / voice_recv) の INFO は verbose のときだけ出す。
# normal/quiet では extra keys 警告・RTCP通知・ハンドシェイク行を抑制し、
# 切断などの WARNING 以上だけ残す (log_level 設定)
loglevel.configure_library_logging()
log = logging.getLogger("voice-bot")

ACKS = ["はい、聞こえました。", "なるほど。", "了解です。", "うん、聞いてます。"]

# 常駐運用でキュー・集合が無制限に増えないよう上限を設ける
UTTERANCE_QUEUE_MAX = 20
REPLY_QUEUE_MAX = 20
REMEMBERED_IDS_MAX = 500
MAX_SPEAKERS = 64
PLAYBACK_TIMEOUT_SECONDS = 180.0
POST_ATTEMPTS = 3  # 発話POST・joined/left・返答ダウンロードの再試行回数


class BoundedSet:
    """上限付き集合 (古いものから捨てる)。常駐中のメモリリーク防止。"""

    def __init__(self, max_size: int = REMEMBERED_IDS_MAX) -> None:
        self.max_size = max_size
        self._items: dict[str, None] = {}

    def add(self, item: str) -> None:
        self._items[item] = None
        while len(self._items) > self.max_size:
            self._items.pop(next(iter(self._items)))

    def discard(self, item: str) -> None:
        self._items.pop(item, None)

    def clear(self) -> None:
        self._items.clear()

    def __contains__(self, item: str) -> bool:
        return item in self._items

    def __iter__(self):
        return iter(list(self._items))

    def __len__(self) -> int:
        return len(self._items)


class ReconnectGuard:
    """切断→再参加の挨拶ループ抑制と短命接続バックオフ (純粋ロジック)。

    音声WSが接続約10秒で切れる事象では、再参加のたびに left→joined を
    送るとワーカーが挨拶を繰り返す。そのため:
    - 予期しない切断 (人が残っている) では left を送らずセッションを
      開いたままにし、再参加でも joined を送り直さない
      (session_open の間は joined を抑制する)
    - left 送信後に60秒以内で再参加した場合も joined を抑制する
      (退出→即再入室での挨拶連発防止。発話が届けばワーカーは
      再アクティブ化する)
    - 接続寿命30秒未満の切断が続くと再参加待ちを 5→10→20→40→60秒
      と伸ばす。60秒以上安定したらリセットする。最初の再参加は
      5秒と速く、一時的な切断はすぐ回復する
    - 再参加できない状態が180秒続いたらセッションを諦めて left を
      送る (ワーカー側が参加中のまま固まらないため)
    時刻は monotonic 秒を呼び出し側が渡す (単体テスト可能にするため)。
    """

    JOINED_SUPPRESSION_SECONDS = 60.0
    SHORT_CONNECTION_SECONDS = 30.0
    STABLE_CONNECTION_SECONDS = 60.0
    TRANSIENT_GIVE_UP_SECONDS = 180.0
    BACKOFF_SECONDS = (5.0, 10.0, 20.0, 40.0, 60.0)

    def __init__(self) -> None:
        # joined を送った (または抑制した) 直近の参加時刻
        self.last_joined_at: float | None = None
        self.connected_at: float | None = None
        # joined 済み/抑制済みで left 未送信のセッションがあるか
        self.session_open = False
        self.short_streak = 0
        # 切断してから再参加できていない期間の開始時刻
        self.transient_since: float | None = None

    def note_connected(self, now: float) -> None:
        self.connected_at = now
        self.transient_since = None

    def connection_lifetime(self, now: float) -> float | None:
        if self.connected_at is None:
            return None
        return max(0.0, now - self.connected_at)

    def note_stable(self, now: float) -> bool:
        """60秒以上安定していたら短命ストリークをリセットする。"""
        lifetime = self.connection_lifetime(now)
        if lifetime is not None \
                and lifetime >= self.STABLE_CONNECTION_SECONDS \
                and self.short_streak:
            self.short_streak = 0
            return True
        return False

    def _delay_for_streak(self) -> float:
        index = min(max(self.short_streak - 1, 0),
                    len(self.BACKOFF_SECONDS) - 1)
        return self.BACKOFF_SECONDS[index]

    def current_delay(self) -> float:
        return self._delay_for_streak()

    def note_disconnect(self, now: float) -> float:
        """切断を記録し、再参加まで待つ秒数を返す。"""
        lifetime = self.connection_lifetime(now)
        if lifetime is not None \
                and lifetime >= self.STABLE_CONNECTION_SECONDS:
            self.short_streak = 0
            delay = self.BACKOFF_SECONDS[0]
        elif lifetime is not None \
                and lifetime >= self.SHORT_CONNECTION_SECONDS:
            # 短命でも安定でもない: ストリークは維持し、再参加は速く
            delay = self.BACKOFF_SECONDS[0]
        else:
            # 短命接続 (または接続時刻不明) はストリークを伸ばす
            self.short_streak += 1
            delay = self._delay_for_streak()
        self.connected_at = None
        if self.transient_since is None:
            self.transient_since = now
        return delay

    def note_join_failure(self, now: float) -> float:
        """再参加そのものの失敗を記録し、次回まで待つ秒数を返す。"""
        self.short_streak += 1
        if self.session_open and self.transient_since is None:
            self.transient_since = now
        return self._delay_for_streak()

    def joined_suppression_reason(self, now: float) -> str | None:
        """joined を送ってよいか。抑制する場合は理由を返す。"""
        if self.session_open:
            return "切断からの再参加のため (left未送信のセッション継続中)"
        if self.last_joined_at is not None and \
                now - self.last_joined_at < self.JOINED_SUPPRESSION_SECONDS:
            return "前回の参加から60秒以内のため"
        return None

    def should_post_joined(self, now: float) -> bool:
        return self.joined_suppression_reason(now) is None

    def note_joined_posted(self, now: float) -> None:
        self.session_open = True
        self.last_joined_at = now

    def note_joined_suppressed(self, now: float) -> None:
        # 抑制した参加も「挨拶済みセッション」として扱い、left を
        # 送るまでは joined を送り直さない (抑制窓のスライド防止も兼ねる)
        self.session_open = True
        self.last_joined_at = now

    def note_left_posted(self) -> None:
        self.session_open = False
        self.transient_since = None
        self.connected_at = None

    def transient_expired(self, now: float) -> bool:
        return self.transient_since is not None and \
            now - self.transient_since >= self.TRANSIENT_GIVE_UP_SECONDS


def voice_diagnostics(vc) -> str:
    """切断・参加時の診断情報 (ユーザーID等は含めない)。

    音声WSのクローズコードと DAVE セッション状態を、内部APIが
    取れる範囲で文字列化する。取れない項目は None のまま出す。
    """
    close_code = None
    dave_ready = None
    dave_protocol = None
    try:
        state = getattr(vc, "_connection", None)
        ws = getattr(state, "ws", None)
        close_code = getattr(ws, "close_code", None)
        if close_code is None:
            close_code = getattr(ws, "_close_code", None)
        if close_code is None:
            # DiscordVoiceWebSocket.ws は aiohttp のソケット
            close_code = getattr(getattr(ws, "ws", None), "close_code", None)
        if close_code is None:
            close_code = getattr(state, "_close_code", None)
        session = getattr(state, "dave_session", None)
        if session is not None:
            dave_ready = getattr(session, "ready", None)
            if dave_ready is None:
                dave_ready = True  # セッション自体は存在する
        dave_protocol = getattr(state, "dave_protocol_version", None)
    except Exception:  # noqa: BLE001 - 診断で常駐を落とさない
        pass
    return (f"close_code={close_code} dave_ready={dave_ready} "
            f"dave_protocol={dave_protocol}")


def is_http_status(exc: BaseException, status: int) -> bool:
    """例外が指定HTTPステータスの拒否か (status属性・本文の両方を見る)。"""
    if getattr(exc, "status", None) == status:
        return True
    return f"HTTP {status}" in str(exc)


# 許可リストが「設定あり・全項目不正」のときの fail-close 用番兵。
# 空集合 (=全員許可) に倒れると、設定ミスで全員許可になる fail-open
# になるため、実在しないID -1 だけの集合にして全員拒否する
ALLOWED_FAIL_CLOSED = frozenset({-1})


def parse_allowed_user_ids(raw: str) -> set[int]:
    """許可リスト設定 (カンマ/空白区切りのユーザーID) を解析する。

    空なら空集合 = 全員許可 (従来動作)。数値でない項目は警告して無視。
    ただし項目があるのに有効なIDが1つも無ければ ALLOWED_FAIL_CLOSED
    を返し、全員拒否する (fail-open防止)。
    """
    allowed: set[int] = set()
    invalid = False
    for token in (raw or "").replace(",", " ").split():
        try:
            allowed.add(int(token))
        except ValueError:
            invalid = True
            emit("quiet",
                "[voice-bot] 警告: allowed_user_ids の項目が数値ではありません"
                " (無視します)",
                flush=True,
            )
    if invalid and not allowed:
        return set(ALLOWED_FAIL_CLOSED)
    return allowed


def display_name_of(user) -> str:
    """表示名の出所を統一する (joined の names と発話の name で揃える)。

    display_name (サーバーニックネーム含む) → global_name → name →
    str(user)。以前は joined が display_name、発話が str(user)
    (ユーザー名) で、同じ人でも名前が食い違っていた。許可判定は
    表示名ではなくユーザーID方式が推奨 (同名・改名で崩れない)。
    名前は挨拶・表示用に過ぎない。
    """
    for attr in ("display_name", "global_name", "name"):
        value = str(getattr(user, attr, "") or "").strip()
        if value:
            return value[:30]
    return str(user).strip()[:30]


_FFMPEG_ENV_ALLOWLIST = (
    "PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TMPDIR",
    "SSL_CERT_FILE", "SSL_CERT_DIR",
)
# Discord 音声の標準フレーム: 48kHz / 16bit / ステレオ / 20ms
PCM_FRAME_BYTES = 48000 * 2 * 2 // 50


def minimal_ffmpeg_env() -> dict[str, str]:
    """ffmpeg 子プロセスへ渡す最小環境 (秘密・プロキシ等を継承しない)。"""
    return {k: os.environ[k] for k in _FFMPEG_ENV_ALLOWLIST
            if k in os.environ}


UTTERANCE_OPUS_BITRATE = "24k"


def encode_utterance_opus(wav_bytes: bytes,
                          ffmpeg_bin: str | None = None) -> bytes | None:
    """16kHzモノラルwavをopus (Ogg, 24kbps) に圧縮する。

    ffmpegが無い/失敗/小さくならない場合はNone (wavのまま送る)。
    アドオンイメージにはffmpeg同梱済み (Dockerfile)。
    """
    ffmpeg = ffmpeg_bin or shutil.which("ffmpeg")
    if not ffmpeg:
        return None
    try:
        result = subprocess.run(
            [ffmpeg, "-nostdin", "-v", "error",
             "-protocol_whitelist", "pipe",
             "-i", "pipe:0",
             "-c:a", "libopus", "-b:a", UTTERANCE_OPUS_BITRATE,
             "-ac", "1", "-ar", "16000", "-application", "voip",
             "-f", "ogg", "pipe:1"],
            input=wav_bytes, capture_output=True, timeout=15,
            env=minimal_ffmpeg_env(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0 or not result.stdout:
        return None
    if len(result.stdout) >= len(wav_bytes):
        return None
    if result.stdout[0:4] != b"OggS" \
            or b"OpusHead" not in result.stdout[:128]:
        return None
    return result.stdout


class FfmpegPcmReader:
    """ffmpeg を最小環境で起動し、PCMフレームを読む中核部分。

    以前は discord.py の FFmpegPCMAudio が env 引数を持たないため
    生成の瞬間だけ os.environ 全体を差し替えていたが、他スレッドが
    その間に環境変数を読んだり子プロセスを起動したりすると
    空・最小環境を見てしまう競合があった。ここでは自前で
    subprocess.Popen(env=最小環境) し、親の os.environ には触れない。
    """

    def __init__(self, path, popen=None, ffmpeg_bin=None) -> None:
        env = minimal_ffmpeg_env()
        ffmpeg = ffmpeg_bin or shutil.which(
            "ffmpeg", path=env.get("PATH") or os.environ.get("PATH"))
        if not ffmpeg:
            raise RuntimeError("ffmpeg が見つかりません")
        self._proc = (popen or subprocess.Popen)(
            [ffmpeg, "-nostdin", "-v", "error",
             "-protocol_whitelist", "file,pipe",
             "-i", str(path),
             "-f", "s16le", "-ar", "48000", "-ac", "2", "pipe:1"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=env)
        self._lock = threading.Lock()
        self._cleanup_lock = threading.Lock()
        self._closed = False
        # duplex試作: 相槌duck用の再生音量 (1.0=通常)。read側で適用
        self.volume = 1.0

    def set_volume(self, volume: float) -> None:
        self.volume = max(0.0, min(1.0, float(volume)))

    def read(self) -> bytes:
        """20ms分のPCMを返す。終端では b""、不足分は無音で埋める。"""
        with self._lock:
            proc = self._proc
            if self._closed or proc is None or proc.stdout is None:
                return b""
            chunks = []
            remaining = PCM_FRAME_BYTES
            while remaining > 0:
                # read1 は1回の受信分しか返らないことがあるため
                # フレーム分が揃うまで読み続ける
                read1 = getattr(proc.stdout, "read1", None)
                chunk = (read1(remaining) if read1
                         else proc.stdout.read(remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            data = b"".join(chunks)
            if not data:
                return b""
            if len(data) < PCM_FRAME_BYTES:
                data += b"\x00" * (PCM_FRAME_BYTES - len(data))
            return reflex.scale_pcm_volume(data, self.volume)

    def is_opus(self) -> bool:
        return False

    def cleanup(self) -> None:
        # read() がロック保持中にブロックしていても止められるよう、
        # 先にプロセスを終了させてから読み取り側の後始末をする
        with self._cleanup_lock:
            if self._closed:
                return
            self._closed = True
            proc = self._proc
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        pass
        except OSError:
            pass
        with self._lock:
            self._proc = None
            try:
                if proc.stdout is not None:
                    proc.stdout.close()
            except OSError:
                pass


_ffmpeg_source_class = None
_ffmpeg_source_lock = threading.Lock()


def make_ffmpeg_pcm_audio(path, factory=None, popen=None):
    """最小環境の ffmpeg で再生する AudioSource を作る。

    factory はテスト用差し替えで、(path, env=最小環境) で呼ばれる。
    本番では discord.AudioSource のサブクラスに FfmpegPcmReader を
    組み合わせる (vc.play は AudioSource でないと受け付けない)。
    親の os.environ は一切変更しない。
    """
    if factory is not None:
        return factory(str(path), env=minimal_ffmpeg_env())
    global _ffmpeg_source_class
    with _ffmpeg_source_lock:
        if _ffmpeg_source_class is None:
            import discord

            # MRO注意: discord.AudioSource を先に置くと、その
            # read()/is_opus()/cleanup() (NotImplementedError) が
            # FfmpegPcmReader の実装を隠して再生が即エラーになる。
            # 実装側を先に置くこと。
            class FfmpegPcmAudio(FfmpegPcmReader, discord.AudioSource):
                def __init__(self, source_path, popen=None):
                    FfmpegPcmReader.__init__(
                        self, source_path, popen=popen)

            _ffmpeg_source_class = FfmpegPcmAudio
    return _ffmpeg_source_class(path, popen=popen)


def is_allowed_speaker(user, allowed_user_ids: set[int]) -> bool:
    """発話を受け付ける相手か。他Botは常に除外する。"""
    if user is None or getattr(user, "bot", False):
        return False
    if not allowed_user_ids:
        return True
    try:
        return int(user.id) in allowed_user_ids
    except (TypeError, ValueError, AttributeError):
        return False


def env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


class Config:
    def __init__(self) -> None:
        self.mode = os.environ.get("MODE", "hybrid").strip().lower() or "hybrid"
        self.token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
        self.voice_channel_id = os.environ.get("VOICE_CHANNEL_ID", "").strip()
        self.stt_engine = (
            os.environ.get("STT_ENGINE", "sensevoice").strip().lower() or "sensevoice"
        )
        # hybrid時の文字起こし場所: worker (既定、音声送信) / ha
        # (宅内で文字起こししてtranscriptだけ送信)
        self.stt_location = (
            os.environ.get("STT_LOCATION", "worker").strip().lower()
            or "worker"
        )
        if self.stt_location not in ("worker", "ha"):
            emit("quiet",
                f"[voice-bot] stt_location='{self.stt_location}' は"
                "不明な値です。worker として扱います",
                flush=True,
            )
            self.stt_location = "worker"
        self.haas_quant = (
            os.environ.get("HAAS_QUANT", "").strip().lower()
        )
        self.haas_mode = (
            os.environ.get("HAAS_MODE", "intended").strip().lower()
            or "intended"
        )
        if self.haas_mode not in ("intended", "verbatim"):
            self.haas_mode = "intended"
        try:
            self.haas_threads = int(
                os.environ.get("HAAS_THREADS", "0") or 0)
        except ValueError:
            self.haas_threads = 0
        self.haas_dir = os.environ.get(
            "HAAS_MODEL_DIR", "/data/haas-model")
        self.whisper_model = os.environ.get("WHISPER_MODEL", "small").strip() or "small"
        self.model_dir = os.environ.get("WHISPER_MODEL_DIR", "/data/whisper-models")
        self.sensevoice_dir = os.environ.get(
            "SENSEVOICE_MODEL_DIR", "/data/sensevoice-model"
        )
        self.tts_engine = (
            os.environ.get("TTS_ENGINE", "irodori").strip().lower() or "irodori"
        )
        self.tts_voice = (
            os.environ.get("TTS_VOICE", "ja-JP-NanamiNeural").strip()
            or "ja-JP-NanamiNeural"
        )
        self.chibi_voice = (
            os.environ.get("CHIBI_VOICE", "mio").strip().lower() or "mio"
        )
        self.irodori_model = (
            os.environ.get("IRODORI_MODEL", "irodori-tts-v5-mf").strip()
            or "irodori-tts-v5-mf"
        )
        self.irodori_voice_file = os.environ.get("IRODORI_VOICE_FILE", "").strip()
        try:
            self.irodori_threads = int(os.environ.get("IRODORI_THREADS", "0"))
        except ValueError:
            self.irodori_threads = 0
        self.irodori_precision = (
            os.environ.get("IRODORI_PRECISION", "f32").strip().lower() or "f32"
        )
        self.echo_transcript = env_flag("REPLY_ECHO_TRANSCRIPT")
        # 話者名・文字起こし・返答文をログに出すのは明示有効化時のみ。
        # 既定はメタ情報 (秒数・文字数・ID) だけを出す
        self.debug_log_content = env_flag("DEBUG_LOG_CONTENT")
        # ログ量 (quiet/normal/verbose)。実効レベルは loglevel 側で
        # import 時に LOG_LEVEL から初期化済み
        self.log_level = loglevel.parse_log_level(
            os.environ.get("LOG_LEVEL", "normal"))
        # 割り込み発話対応は既定ON。明示的に無効値のときだけOFF
        self.barge_in_enabled = os.environ.get(
            "BARGE_IN_ENABLED", ""
        ).strip().lower() not in ("0", "false", "no", "off")
        # duplex試作 (ローカル): 再生中の発話を相槌duck/割り込みcancelに
        # 段階判定する。off で従来どおり即停止。試作のため既定 duck
        self.duplex_mode = (
            os.environ.get("DUPLEX_MODE", "duck").strip().lower() or "duck"
        )
        if self.duplex_mode not in ("off", "duck"):
            self.duplex_mode = "duck"
        def _env_float(name, default):
            try:
                return float(os.environ.get(name, "") or default)
            except ValueError:
                return default
        self.duck_volume = min(1.0, max(0.0, _env_float("DUCK_VOLUME", 0.3)))
        self.barge_in_seconds = max(0.1, _env_float("BARGE_IN_SECONDS", 0.8))
        self.echo_guard_factor = max(1.0, _env_float("ECHO_GUARD_FACTOR", 1.25))
        self.echo_grace_seconds = max(0.0, _env_float("ECHO_GRACE_SECONDS", 0.3))
        # 相槌フィラー事前合成キャッシュ (既定OFF、opt-in)
        self.filler_enabled = env_flag("FILLER_ENABLED")
        self.filler_delay_seconds = max(0.0, _env_float("FILLER_DELAY_SECONDS", 2.5))
        # VMワーカーへのWebSocket直結 (試作、既定OFF)。
        # ONでも未接続・送信失敗時は従来HTTP (voice_bridge) へ倒す。
        # トークン・URLはログに出さない
        self.ws_enabled = env_flag("WS_ENABLED")
        self.ws_url = os.environ.get("WS_URL", "").strip()
        self.ws_token = os.environ.get("WS_TOKEN", "").strip()
        # 発話判定: silero (既定、学習済みモデル) / energy (従来の音量閾値)
        self.vad_engine = (
            os.environ.get("VAD_ENGINE", "silero").strip().lower() or "silero"
        )
        if self.vad_engine not in ("silero", "energy"):
            emit("quiet",
                f"[voice-bot] vad_engine='{self.vad_engine}' は不明な値です。"
                "silero として扱います",
                flush=True,
            )
            self.vad_engine = "silero"
        # 無音確定秒数。0以下なら自動 (silero: 0.3 / energy: 0.45)
        try:
            self.vad_silence = float(os.environ.get("VAD_SILENCE_SECONDS", "0"))
        except ValueError:
            self.vad_silence = 0.0
        if self.vad_silence <= 0:
            self.vad_silence = 0.3 if self.vad_engine == "silero" else 0.45
        # hybrid: HA Core API (Supervisor経由)。トークンはログに出さない
        # 発話者許可リスト。空なら全員許可 (他Botは常に除外)。
        # 音声経由でAIへ指示が届くため、家族以外が入れるVCでは設定推奨
        self.allowed_user_ids = parse_allowed_user_ids(
            os.environ.get("ALLOWED_USER_IDS", "")
        )
        self.supervisor_token = os.environ.get("SUPERVISOR_TOKEN", "").strip()
        self.ha_api_base = os.environ.get(
            "HA_API_BASE", voice_bridge.DEFAULT_BASE_URL
        ).strip() or voice_bridge.DEFAULT_BASE_URL


# ---------------------------------------------------------------------------
# ボット本体
# ---------------------------------------------------------------------------


class VoiceBot:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.engine = None
        self.tts_engine = None
        self.vc = None
        self.segmenters: dict[int, UtteranceSegmenter] = {}
        self.barge_detectors: dict[int, BargeInDetector] = {}
        # Silero VAD (話者ごと)。読み込み失敗時はエネルギーVADへ落とす
        self._silero_failed = False
        # 話者ごとの共有Silero判定関数 (区切り用と割り込み用で1モデルを
        # 共有する。以前は話者ごとに2モデル生成していた)
        self._voiced_fns: dict[int, object] = {}
        if cfg.vad_engine == "silero":
            try:
                import silero_vad

                silero_vad.load_silero_vad()  # 起動時に読めるか確認だけする
                emit("normal",
                    "[voice-bot] VAD: Silero"
                    f" (無音確定 {cfg.vad_silence}秒)",
                    flush=True,
                )
            except Exception as e:  # noqa: BLE001 - VADで常駐を落とさない
                self._silero_failed = True
                emit("quiet",
                    "[voice-bot] 警告: Silero VADを読み込めませんでした "
                    f"({type(e).__name__})。"
                    "エネルギーVADで続行します",
                    flush=True,
                )
        else:
            emit("normal",
                f"[voice-bot] VAD: エネルギー (無音確定 {cfg.vad_silence}秒)",
                flush=True,
            )
        # on_pcm (受信スレッド) と再生・poll (イベントループ) の競合防止
        self._audio_lock = threading.Lock()
        self.names: dict[int, str] = {}
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=UTTERANCE_QUEUE_MAX)
        self.playing = False
        self._playback_started_at: float | None = None
        self._barge_triggered = False
        # duplex試作: 反射層 (判定器・ducked_by・聞かれた分) とフィラー
        self._reflex = reflex.ReflexLayer(
            echo_guard_factor=cfg.echo_guard_factor,
            grace=cfg.echo_grace_seconds,
            cancel_seconds=cfg.barge_in_seconds,
            duck_volume=cfg.duck_volume,
            filler_delay_seconds=cfg.filler_delay_seconds,
            max_speakers=MAX_SPEAKERS,
            voiced_fn_factory=self._make_voiced_fn,
        )
        self._current_source = None
        self._heard = self._reflex.heard
        # WS直結 (ws_enabled時のみ run() で開始。OFF時はNoneのまま)
        self._ws_client: WsClient | None = None
        self._ws_task: asyncio.Task | None = None
        self._ws_filler_tasks: set[asyncio.Task] = set()
        # partial文字起こし: 話者ごとのタイミング判定と、
        # partial/finalで共有する utterance_client_id のFIFO
        self._partial_trackers: dict[int, reflex.PartialTracker] = {}
        self._utterance_client_ids: dict[int, deque] = {}
        self._partial_inflight = False
        self._partial_task: asyncio.Task | None = None
        self._filler_cache: list[Path] = []
        self._filler_cycle = itertools.cycle(range(3))
        self._awaiting_reply_since: float | None = None
        self._last_reply_played_at: float = 0.0
        # 割り込みで破棄した返答 (遅れて届く同系統の返答も再生しない)
        self._current_reply: dict | None = None
        self._discarded_reply_ids = BoundedSet()
        self._discarded_in_reply_to = BoundedSet()
        self.ack_cycle = itertools.cycle(ACKS)
        self.loop: asyncio.AbstractEventLoop | None = None
        self.greeted = False
        self.tasks_started = False
        # processed はダウンロード成功後にだけ入れる (失敗した返答を
        # 処理済みにして消さない)。キュー投入済みは inflight で重複防止
        self.processed_reply_ids = BoundedSet()
        self._inflight_reply_ids = BoundedSet()
        self.reply_queue: asyncio.Queue = asyncio.Queue(maxsize=REPLY_QUEUE_MAX)
        self._play_lock = asyncio.Lock()
        self._listening = False
        self._fatal_code: int | None = None
        self._tasks: list[asyncio.Task] = []
        self.bridge = voice_bridge.VoiceBridgeClient(
            base_url=cfg.ha_api_base, token=cfg.supervisor_token
        )
        self.last_reply_id = None  # None=未取得 (初回ポーリングで最新IDだけ拾う)
        # 返答セッション世代。全員退出 (意図的退出) で進め、旧世代の
        # ポーリング/合成/再生タスクがキャンセル待ち上限を超えて
        # 生き残っても、その結果を新セッションへ投入・再生させない
        self._reply_generation = 0
        self._reply_task_generation: int | None = None
        # cancel待ち上限を超えても終わらなかった旧返答タスク (参照保持)
        self._stale_reply_tasks: set[asyncio.Task] = set()
        # 割り込み時点で存在した返答IDの上限。これ以下の未取得返答
        # (キュー満杯・ロングポーリング中で未投入等) も再生しない
        self._discard_watermark: int | None = None
        # 現セッションで送信した発話ID。退出/割り込み時に破棄対象へ
        # 移し、遅れて届く旧発話への回答を再入室後に再生しない
        self._session_utterance_ids = BoundedSet()
        # 観測した返答IDの最大値 (退出後の初回取得でID巻き戻りを検知)
        self._reply_id_high_water: int | None = None
        # カーソル再取得完了の通知 (挨拶がカーソル取得前に投稿されて
        # 読み飛ばされる競合を避けるため、joined送信前に待つ)
        self._cursor_ready_event: asyncio.Event | None = None
        # 全員退出を voice state イベントで観測した印。再入室が
        # supervise の再判定より速くても退出→再入室として扱う
        self._saw_empty = False
        # hybrid入退室検知用。Eventはループ内で遅延生成する
        self.voice_state_changed: asyncio.Event | None = None
        self._reply_poll_task: asyncio.Task | None = None
        self._reply_download_task: asyncio.Task | None = None
        self._reply_play_task: asyncio.Task | None = None
        # ダウンロード済み返答 (reply, Path)。再生中に次を先読みする
        self.prepared_reply_queue: asyncio.Queue = asyncio.Queue(maxsize=2)
        self._hybrid_joined = False
        # leave_hybrid の直列化 (supervise と終了処理の競合防止)
        self._leave_lock = asyncio.Lock()
        # joined 送信済みで left 未送信か (退出処理がキャンセルされた
        # 場合に終了処理側で left を送り直すため)
        self._left_pending = False
        # 切断→再参加の挨拶ループ抑制・短命接続バックオフ
        self._reconnect_guard = ReconnectGuard()
        # opus発話がHTTP 400で拒否されたら、以後はwavで送る
        # (旧統合対策。統合更新後はアドオン再起動でopusに戻る)
        self._opus_utterance_rejected = False
        self._transcript_rejected = False

    # -- hybrid入退室判定 (モック確認できるよう純粋関数に分離) --
    @staticmethod
    def _is_counted_member(member, bot_id, allowed_user_ids) -> bool:
        if getattr(member, "bot", False):
            return False
        try:
            member_id = int(getattr(member, "id", -1))
        except (TypeError, ValueError):
            return False
        if bot_id is not None and member_id == int(bot_id):
            return False
        # 許可リスト設定時は、許可された人がいる間だけ参加する
        if allowed_user_ids and member_id not in allowed_user_ids:
            return False
        return True

    @classmethod
    def count_humans(cls, members, bot_id=None, allowed_user_ids=None) -> int:
        """参加判定に数えるメンバー数 (Bot・許可外を除外)。"""
        return sum(
            1
            for member in members or []
            if cls._is_counted_member(member, bot_id, allowed_user_ids)
        )

    @classmethod
    def human_names(cls, members, bot_id=None, allowed_user_ids=None) -> list[str]:
        """参加者の表示名 (話者別挨拶用。Bot・許可外を除外)。"""
        names = []
        for member in members or []:
            if not cls._is_counted_member(member, bot_id, allowed_user_ids):
                continue
            name = display_name_of(member)
            if name and name not in names:
                names.append(name)
        return names

    @classmethod
    def human_ids(cls, members, bot_id=None, allowed_user_ids=None) -> list[str]:
        """参加者のユーザーID (VMワーカーの許可リストID方式判定用)。

        表示名は同名・改名で判定が崩れるため、joined には名前と
        合わせてIDも送る (ログには出さない。Bot・許可外を除外)。
        """
        ids = []
        for member in members or []:
            if not cls._is_counted_member(member, bot_id, allowed_user_ids):
                continue
            member_id = str(int(member.id))
            if member_id not in ids:
                ids.append(member_id)
        return ids

    @staticmethod
    def hybrid_action(human_count: int, connected: bool) -> str:
        """入退室判定: 人がいて未参加ならjoin、全員退出で参加中ならleave。"""
        if human_count > 0 and not connected:
            return "join"
        if human_count == 0 and connected:
            return "leave"
        return "wait"

    def _state_event(self) -> asyncio.Event:
        if self.voice_state_changed is None:
            self.voice_state_changed = asyncio.Event()
        return self.voice_state_changed

    def notify_voice_state_change(self) -> None:
        if self.voice_state_changed is not None:
            self.voice_state_changed.set()

    def note_voice_state_members(self, members, bot_id=None) -> None:
        """対象VCから人が退出した直後の残りメンバーを記録する。

        全員退出→再入室が supervise の再判定より速いと、退出が
        観測されずセッション継続扱いになり未再生の前の回答が
        再生されるため、無人になった事実を印に残す。
        """
        if self._hybrid_joined and self.count_humans(
                members, bot_id, self.cfg.allowed_user_ids) == 0:
            self._saw_empty = True

    def _make_voiced_fn(self, uid: int):
        """話者ごとのSilero判定関数 (区切り/割り込みで共有)。

        Sileroモデル生成は重いため話者ごとに1つだけ作り、同じ
        パケットへの判定結果をキャッシュして区切りと割り込みの
        両方で使い回す (割り込みの厳しさはRMS閾値と持続時間で
        確保する)。使えない場合は None (エネルギー判定)。
        """
        if uid in self._voiced_fns:
            return self._voiced_fns[uid]
        if self.cfg.vad_engine != "silero" or self._silero_failed:
            return None
        try:
            import silero_vad

            vad = silero_vad.load_silero_vad(threshold=0.5)
        except Exception as e:  # noqa: BLE001
            self._silero_failed = True
            emit("quiet",
                "[voice-bot] 警告: Silero VAD生成に失敗 "
                f"({type(e).__name__})。エネルギーVADで続行します",
                flush=True,
            )
            return None
        cache: dict = {}

        def voiced_fn(pcm: bytes) -> bool:
            # 同じパケットオブジェクトへの2回目の判定は再計算しない
            if cache.get("pcm") is pcm:
                return cache["result"]
            result = bool(vad.feed(pcm))
            cache["pcm"] = pcm
            cache["result"] = result
            return result

        self._voiced_fns[uid] = voiced_fn
        return voiced_fn

    def _drop_speaker(self, uid: int) -> None:
        self.segmenters.pop(uid, None)
        self.barge_detectors.pop(uid, None)
        self._reflex.drop_speaker(uid)
        self._partial_trackers.pop(uid, None)
        self._voiced_fns.pop(uid, None)
        self.names.pop(uid, None)

    def _segmenter(self, uid: int) -> UtteranceSegmenter | None:
        """話者の区切り器。上限到達で全員発話中なら None (新規を捨てる)。

        以前は上限到達時に全員発話中だと落とせる話者がおらず、
        そのまま無制限に追加されていた (Sileroモデルも増え続ける)。
        """
        seg = self.segmenters.get(uid)
        if seg is None:
            if len(self.segmenters) >= MAX_SPEAKERS:
                # 発話中でない最古の話者を落として上限を守る
                for old_uid, old_seg in list(self.segmenters.items()):
                    if not old_seg.in_speech:
                        self._drop_speaker(old_uid)
                        break
                else:
                    return None  # 全員発話中: 新規話者は受け付けない
            seg = UtteranceSegmenter(
                silence=self.cfg.vad_silence,
                voiced_fn=self._make_voiced_fn(uid),
            )
            self.segmenters[uid] = seg
        return seg

    def _barge_detector(self, uid: int) -> BargeInDetector | None:
        detector = self.barge_detectors.get(uid)
        if detector is None:
            if len(self.barge_detectors) >= MAX_SPEAKERS:
                return None  # 上限到達: 割り込み判定なしで続行
            # 割り込みはRMS閾値 + Silero有声 + 持続時間を要求する
            detector = BargeInDetector(voiced_fn=self._make_voiced_fn(uid))
            self.barge_detectors[uid] = detector
        return detector

    # -- WS直結 (ws_enabled時のみ。OFF時は全て素通りして従来HTTP) --
    @property
    def _ws_connected(self) -> bool:
        return self._ws_client is not None and self._ws_client.connected

    async def _send_ws(self, frame: dict, label: str) -> bool:
        """WS送信を試す。失敗理由をログして False (呼び出し側がHTTPへ)。"""
        if not self._ws_connected:
            if getattr(self.cfg, "ws_enabled", False):
                emit("verbose",
                     f"[voice-bot] ws: {label}は未接続のため"
                     "HTTPへフォールバックします (not_connected)",
                     flush=True)
            return False
        if await self._ws_client.send_frame(frame):
            return True
        emit("quiet",
             f"[voice-bot] ws: {label}の送信に失敗したため"
             "HTTPへフォールバックします (send_failed)",
             flush=True)
        return False

    def _start_ws_client(self) -> None:
        """hybrid + ws_enabled のときだけWSクライアントタスクを開始する。"""
        if not getattr(self.cfg, "ws_enabled", False):
            return
        if self.cfg.mode != "hybrid":
            emit("verbose",
                 "[voice-bot] ws: hybridモード以外ではWS直結を使いません",
                 flush=True)
            return
        if not self.cfg.ws_url or not self.cfg.ws_token:
            emit("quiet",
                 "[voice-bot] ws: ws_enabled ですが ws_url / ws_token が"
                 "未設定のためWS直結は使わずHTTPのみで続けます",
                 flush=True)
            return
        self._ws_client = WsClient(
            self.cfg.ws_url, self.cfg.ws_token, self._on_ws_frame)
        self._ws_task = asyncio.create_task(self._ws_client.run())
        emit("normal",
             "[voice-bot] ws: ワーカーへのWebSocket直結を開始します"
             " (未接続時はHTTPへフォールバック)",
             flush=True)

    async def _stop_ws_client(self) -> None:
        client, task = self._ws_client, self._ws_task
        self._ws_client = None
        self._ws_task = None
        if client is not None:
            await client.stop()
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _on_ws_frame(self, frame: dict) -> None:
        frame_type = frame.get("type")
        if frame_type == "reply_sentence":
            if self._enqueue_ws_reply(frame) \
                    and self._ws_client is not None:
                await self._ws_client.send_frame(
                    ws_proto.ack_frame(frame["id"]))
        elif frame_type == "filler":
            # 再生で受信ループを塞がないよう別タスクで出す
            task = asyncio.create_task(self._handle_ws_filler(frame))
            self._ws_filler_tasks.add(task)
            task.add_done_callback(self._ws_filler_tasks.discard)
        else:
            emit("verbose",
                 f"[voice-bot] ws: 未対応フレーム {frame_type} を無視しました",
                 flush=True)

    def _enqueue_ws_reply(self, frame: dict) -> bool:
        """WS返答文を既存の返答キューへ入れる (破棄/処理済みを尊重)。"""
        reply = {
            "id": frame.get("id"),
            "delivery": frame.get("delivery") or "text",
            "text": str(frame.get("text") or ""),
            "in_reply_to": frame.get("in_reply_to"),
            "_generation": self._reply_generation,
        }
        rid = str(reply["id"])
        if not self._hybrid_joined:
            # HTTPポーリング同様、参加中だけ受け取る。ackも処理済みも
            # 付けない (参加後の再送に期待する)
            emit("verbose",
                 f"[voice-bot] ws: 未参加のため返答 id={rid} を"
                 "受け取りません",
                 flush=True)
            return False
        self._note_reply_id_seen(reply["id"])
        if rid in self.processed_reply_ids \
                or rid in self._inflight_reply_ids:
            emit("verbose",
                 f"[voice-bot] ws: 処理済み返答 id={rid} を無視しました",
                 flush=True)
            return False
        if self._is_discarded_reply(reply):
            self.processed_reply_ids.add(rid)
            emit("verbose",
                 f"[voice-bot] ws: 破棄済み返答 id={rid} を再生しません",
                 flush=True)
            return False
        try:
            self.reply_queue.put_nowait(reply)
        except asyncio.QueueFull:
            # ackを返さず、処理済みにもしない (再送に期待する)
            emit("quiet",
                 "[voice-bot] ws: 返答キューが満杯のため"
                 f"返答 id={rid} を受け取れませんでした",
                 flush=True)
            return False
        self._inflight_reply_ids.add(rid)
        emit("verbose",
             f"[voice-bot] ws: 返答文を受信しました (id={rid}、"
             f"{len(reply['text'])}文字)",
             flush=True)
        return True

    async def _handle_ws_filler(self, frame: dict) -> None:
        """WSフィラー: キャッシュ優先、無ければ宅内TTSで合成して再生。"""
        text = str(frame.get("text") or "").strip()
        in_reply_to = frame.get("in_reply_to")
        if in_reply_to is not None and str(in_reply_to) \
                in self._discarded_in_reply_to:
            emit("verbose",
                 "[voice-bot] ws: 破棄済み発話へのフィラーを無視しました",
                 flush=True)
            return
        if self.playing:
            emit("verbose",
                 "[voice-bot] ws: 再生中のためフィラーを出しません",
                 flush=True)
            return
        if self.vc is None or not self.vc.is_connected():
            emit("verbose",
                 "[voice-bot] ws: VC未接続のためフィラーを出しません",
                 flush=True)
            return
        if self._filler_cache:
            emit("normal",
                 "[voice-bot] ws: フィラーを再生します (キャッシュ)",
                 flush=True)
            await self._play_filler_cache()
            return
        if self.tts_engine is not None and text:
            emit("normal",
                 "[voice-bot] ws: フィラーを宅内合成して再生します "
                 f"({len(text)}文字)",
                 flush=True)
            try:
                path = await asyncio.to_thread(
                    self.tts_engine.synthesize, text)
            except Exception as e:  # noqa: BLE001
                emit("quiet",
                     f"[voice-bot] ws: フィラー合成に失敗しました: {e!r}",
                     flush=True)
                return
            await self.play_path(Path(path))
            return
        emit("normal",
             "[voice-bot] ws: フィラーを受信しましたが再生手段が"
             "ありません (filler_enabled+宅内TTSで有効化)",
             flush=True)

    # -- partial文字起こしのセッションID管理 --
    def _partial_tracker(self, uid: int) -> reflex.PartialTracker:
        tracker = self._partial_trackers.get(uid)
        if tracker is None:
            tracker = reflex.PartialTracker()
            self._partial_trackers[uid] = tracker
        return tracker

    def _note_partial_session(self, uid: int) -> str:
        """発話セッションIDを採番し、final用FIFOへ積む (新規時のみ)。"""
        tracker = self._partial_tracker(uid)
        is_new = tracker.utterance_client_id is None
        client_id = tracker.ensure_session()
        if is_new:
            self._utterance_client_ids.setdefault(uid, deque()).append(
                client_id)
        return client_id

    def _discard_partial_session(self, uid: int) -> None:
        """破棄された発話のセッションIDをFIFOから外す。"""
        tracker = self._partial_trackers.get(uid)
        if tracker is None:
            return
        client_id = tracker.finish()
        queue = self._utterance_client_ids.get(uid)
        if queue is not None and client_id is not None:
            try:
                queue.remove(client_id)
            except ValueError:
                pass

    def _close_partial_session(self, uid: int) -> None:
        """発話確定時: セッションを閉じる (IDはfinal用FIFOに残す)。"""
        tracker = self._partial_trackers.get(uid)
        if tracker is None:
            return
        self._note_partial_session(uid)
        tracker.finish()

    def _pop_utterance_client_id(self, uid: int) -> str | None:
        queue = self._utterance_client_ids.get(uid)
        if queue:
            return queue.popleft()
        return None

    def _set_playback_volume(self, volume: float) -> None:
        source = self._current_source
        setter = getattr(source, "set_volume", None)
        if callable(setter):
            setter(volume)

    # -- 受信 (voice-recv のワーカースレッドから呼ばれる) --
    def on_pcm(self, user, pcm: bytes) -> None:
        # 受信スレッドで例外を漏らさない (漏れると聞き取りが止まる)
        try:
            self._on_pcm_inner(user, pcm)
        except Exception as e:  # noqa: BLE001
            # 例外メッセージ経由で話者名等が漏れないよう型名だけ出す
            if self.cfg.debug_log_content:
                log.exception("音声受信処理でエラー")
            else:
                log.error("音声受信処理でエラー: %s", type(e).__name__)

    def _on_pcm_inner(self, user, pcm: bytes) -> None:
        if not is_allowed_speaker(user, self.cfg.allowed_user_ids):
            return  # 他Bot・許可リスト外の発話は処理しない
        uid = int(user.id)
        now = time.monotonic()
        trigger = False
        with self._audio_lock:
            if self.playing and not self.cfg.barge_in_enabled:
                return  # 従来の半二重: 再生中の音は捨てる
            seg = self._segmenter(uid)
            if seg is None:
                return  # 話者上限 (全員発話中): 新規話者の音は捨てる
            if len(self.names) >= MAX_SPEAKERS and uid not in self.names:
                self.names.pop(next(iter(self.names)), None)
            self.names[uid] = display_name_of(user)
            if self.playing and not self._barge_triggered:
                if self.cfg.duplex_mode == "duck":
                    action, _reason = self._reflex.feed(
                        uid, pcm, now, self._playback_started_at or now)
                    if action == "duck":
                        self._set_playback_volume(self.cfg.duck_volume)
                        emit("normal",
                            "[voice-bot] duplex: 相槌かもしれないため"
                            f"再生音量を{int(self.cfg.duck_volume * 100)}%"
                            "へ下げました (duck)",
                            flush=True)
                    elif action == "restore":
                        if self._reflex.ducked_by is None:
                            self._set_playback_volume(1.0)
                        # 相槌は発話として送らない
                        seg.reset()
                        self._discard_partial_session(uid)
                        emit("normal",
                            "[voice-bot] duplex: 短い発話のため相槌と"
                            "判定し音量を戻しました (restore)",
                            flush=True)
                    elif action == "cancel":
                        self._barge_triggered = True
                        trigger = True
                    elif action == "echo":
                        emit("verbose",
                            "[voice-bot] duplex: 再生開始直後の音を"
                            "エコー疑いとして無視しました (echo guard)",
                            flush=True)
                else:
                    detector = self._barge_detector(uid)
                    if detector is not None and detector.feed(
                        pcm, now, self._playback_started_at or now
                    ):
                        self._barge_triggered = True
                        trigger = True
            # 再生中も区切りに流し込む。割り込みが確定すれば発話の頭から
            # そのまま処理でき、確定しなければ再生終了時に捨てる (エコー対策)
            was_in_speech = seg.in_speech
            utterance = seg.feed(pcm, now)
            if utterance is not None and (
                not self.playing or self._barge_triggered
            ):
                self._close_partial_session(uid)
                self._enqueue(uid, utterance)
            elif was_in_speech and not seg.in_speech:
                # 短すぎて捨てられた発話のpartialセッションを外す
                self._discard_partial_session(uid)
        if trigger:
            emit("normal",
                "[voice-bot] 割り込み発話を検知しました。再生を停止します",
                flush=True,
            )
            if self.loop is not None:
                self.loop.call_soon_threadsafe(self._handle_barge_in, uid)
            else:
                self._handle_barge_in(uid)

    def _enqueue(self, uid: int, pcm: bytes) -> None:
        if self.loop is not None:
            self.loop.call_soon_threadsafe(self._enqueue_nowait, uid, pcm)

    def _enqueue_nowait(self, uid: int, pcm: bytes) -> None:
        try:
            self.queue.put_nowait((uid, pcm, time.monotonic()))
        except asyncio.QueueFull:
            emit("quiet",
                "[voice-bot] 発話キューが満杯のため1件破棄しました",
                flush=True,
            )

    # -- 割り込み発話 (イベントループ側) --
    @staticmethod
    def _reply_id_int(value) -> int | None:
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    def _note_reply_id_seen(self, value) -> None:
        numeric = self._reply_id_int(value)
        if numeric is not None and (
                self._reply_id_high_water is None
                or numeric > self._reply_id_high_water):
            self._reply_id_high_water = numeric

    def _is_stale_generation(self, generation) -> bool:
        return generation is not None \
            and generation != self._reply_generation

    def _mark_reply_discarded(self, reply: dict | None) -> None:
        if not reply:
            return
        if reply.get("id") is not None:
            self._discarded_reply_ids.add(str(reply["id"]))
            self._note_reply_id_seen(reply["id"])
        if reply.get("in_reply_to") is not None:
            self._discarded_in_reply_to.add(str(reply["in_reply_to"]))

    def _is_discarded_reply(self, reply: dict) -> bool:
        if str(reply.get("id")) in self._discarded_reply_ids:
            return True
        numeric = self._reply_id_int(reply.get("id"))
        if numeric is not None and self._discard_watermark is not None \
                and numeric <= self._discard_watermark:
            return True
        in_reply_to = reply.get("in_reply_to")
        return (
            in_reply_to is not None
            and str(in_reply_to) in self._discarded_in_reply_to
        )

    def _discard_session_utterances(self) -> None:
        """現セッションの発話への回答を今後届いても再生しない。"""
        for utterance_id in self._session_utterance_ids:
            self._discarded_in_reply_to.add(utterance_id)
        self._session_utterance_ids.clear()

    def _drain_reply_queues_marking_discarded(self) -> int:
        """未再生返答を破棄済みにしてキューを空にする。件数を返す。"""
        discarded = 0
        self._mark_reply_discarded(self._current_reply)
        # 合成/ダウンロード中の返答も破棄対象にする (完了後に
        # prepared へ入って再生されるのを防ぐ)
        for rid in self._inflight_reply_ids:
            self._discarded_reply_ids.add(rid)
            self.processed_reply_ids.add(rid)
        while not self.reply_queue.empty():
            reply = self.reply_queue.get_nowait()
            self._mark_reply_discarded(reply)
            self.processed_reply_ids.add(str(reply["id"]))
            self.reply_queue.task_done()
            discarded += 1
        while not self.prepared_reply_queue.empty():
            reply, path = self.prepared_reply_queue.get_nowait()
            self._mark_reply_discarded(reply)
            self.processed_reply_ids.add(str(reply["id"]))
            Path(path).unlink(missing_ok=True)
            self.prepared_reply_queue.task_done()
            discarded += 1
        return discarded

    def discard_pending_replies(self) -> int:
        """割り込み時: 未再生の古い返答を破棄する。破棄件数を返す。

        キュー内だけでなく、合成中 (inflight)・未取得 (キュー満杯や
        ロングポーリング中でカーソル未進行) の分も、ID上限
        (watermark) と発話IDで後から届く分まで破棄対象にする。
        割り込み発話自体はこの後に送信されるため対象にならない。
        """
        known_ids = [
            self._reply_id_int(self.last_reply_id),
            self._reply_id_int((self._current_reply or {}).get("id")),
        ]
        known_ids += [self._reply_id_int(rid)
                      for rid in self._inflight_reply_ids]
        discarded = self._drain_reply_queues_marking_discarded()
        known_ids += [self._reply_id_int(rid)
                      for rid in self._discarded_reply_ids]
        numeric = [value for value in known_ids if value is not None]
        if numeric:
            watermark = max(numeric)
            if self._discard_watermark is None \
                    or watermark > self._discard_watermark:
                self._discard_watermark = watermark
        self._discard_session_utterances()
        return discarded

    def _handle_barge_in(self, uid: int) -> None:
        if not self.playing:
            return
        if self.cfg.mode == "hybrid":
            # 聞かれた分を報告してから破棄する (current_reply が必要)
            try:
                asyncio.get_running_loop().create_task(self.report_heard())
            except RuntimeError:
                pass
        discarded = self.discard_pending_replies()
        if discarded:
            emit("normal",
                f"[voice-bot] 割り込みのため未再生の返答 {discarded} 件を"
                "破棄しました",
                flush=True,
            )
        vc = self.vc
        if vc is not None:
            try:
                vc.stop()
            except Exception as e:  # noqa: BLE001
                emit("quiet", f"[voice-bot] 再生停止エラー: {e!r}", flush=True)

    async def poll_loop(self) -> None:
        """パケットが止まった話者の発話を確定させる。

        1回の失敗で常駐を落とさない (例外は吸収して次周期へ)。
        ここが死ぬと無音確定が止まり、発話が一切処理されなくなる。
        """
        while True:
            await asyncio.sleep(0.05)
            try:
                now = time.monotonic()
                if self.playing and not self._barge_triggered:
                    # duplex: パケット停止でも相槌restoreを判定する
                    if self.cfg.duplex_mode == "duck":
                        with self._audio_lock:
                            for uid, _action, _reason in \
                                    self._reflex.poll(now):
                                if self._reflex.ducked_by is None:
                                    self._set_playback_volume(1.0)
                                seg = self.segmenters.get(uid)
                                if seg is not None:
                                    seg.reset()
                                self._discard_partial_session(uid)
                                emit("normal",
                                    "[voice-bot] duplex: 短い発話の"
                                    "ため相槌と判定し音量を戻しました"
                                    " (restore)",
                                    flush=True)
                    continue
                ready: list[tuple[int, bytes]] = []
                partial = None
                # partialはWS接続中+宅内STTのときだけ (OFF時は従来どおり)
                partial_enabled = (
                    self._ws_connected
                    and self.cfg.mode == "hybrid"
                    and getattr(self.cfg, "stt_location", "worker") == "ha"
                    and self.engine is not None)
                with self._audio_lock:
                    for uid, seg in list(self.segmenters.items()):
                        was_in_speech = seg.in_speech
                        utterance = seg.poll(now)
                        if utterance is not None:
                            self._close_partial_session(uid)
                            ready.append((uid, utterance))
                            continue
                        if was_in_speech and not seg.in_speech:
                            self._discard_partial_session(uid)
                            continue
                        if not partial_enabled or not seg.in_speech:
                            continue
                        client_id = self._note_partial_session(uid)
                        # CPU保護: partial文字起こしは同時1件まで。
                        # 実行中は判定を消費せず次周期に回す
                        if partial is not None or self._partial_inflight:
                            continue
                        tracker = self._partial_tracker(uid)
                        if tracker.check(
                                now, in_speech=True,
                                buffer_seconds=seg.buffer_seconds,
                                last_voiced_at=seg.last_voiced_at):
                            snapshot = seg.snapshot()
                            partial = (uid, client_id, snapshot,
                                       len(snapshot) / BYTES_PER_SECOND,
                                       self.names.get(uid, str(uid)))
                for uid, utterance in ready:
                    try:
                        self.queue.put_nowait((uid, utterance, now))
                    except asyncio.QueueFull:
                        emit("quiet",
                            "[voice-bot] 発話キューが満杯のため1件破棄しました",
                            flush=True,
                        )
                if partial is not None:
                    self._partial_inflight = True
                    self._partial_task = asyncio.create_task(
                        self._send_partial(*partial))
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - 1回の失敗で常駐を落とさない
                if self.cfg.debug_log_content:
                    log.exception("発話確定ポーリングでエラー")
                else:
                    log.error("発話確定ポーリングでエラー: %s",
                              type(e).__name__)

    async def _send_partial(self, uid: int, client_id: str,
                            pcm: bytes, seconds: float,
                            name: str) -> None:
        """途中経過を宅内文字起こしして transcript_partial を送る。

        スナップショットに対して行うため発話の継続を邪魔しない。
        失敗しても最終確定で全文が届くので再送しない。
        """
        try:
            text = await asyncio.wait_for(
                asyncio.to_thread(self.engine.transcribe, pcm),
                timeout=getattr(stt, "transcribe_timeout_for",
                                lambda _n: 180)(len(pcm)) + 30)
            text = (text or "").strip()
            if not text:
                return
            frame = ws_proto.transcript_partial_frame(
                utterance_client_id=client_id, text=text,
                seconds=seconds, name=name, user_id=uid)
            if self._ws_connected and await self._ws_client.send_frame(
                    frame):
                emit("verbose",
                     f"[voice-bot] ws: partialを送信しました "
                     f"({seconds:.1f}秒、{len(text)}文字)",
                     flush=True)
                if self.cfg.debug_log_content:
                    emit("verbose",
                         f"[voice-bot] (debug) partial: 「{text}」",
                         flush=True)
            else:
                emit("verbose",
                     "[voice-bot] ws: partial送信を見送りました "
                     "(未接続または送信失敗)",
                     flush=True)
        except Exception as e:  # noqa: BLE001 - partialで常駐を落とさない
            emit("verbose",
                 f"[voice-bot] ws: partial文字起こしに失敗しました "
                 f"({type(e).__name__})",
                 flush=True)
        finally:
            self._partial_inflight = False

    # -- 処理 (文字起こし → 投稿 → 読み上げ) --
    async def process_loop(self, client) -> None:
        while True:
            uid, pcm, ended_at = await self.queue.get()
            try:
                await self.handle_utterance(client, uid, pcm, ended_at)
            except Exception as e:  # noqa: BLE001 - 1発話の失敗で常駐を落とさない
                if self.cfg.debug_log_content:
                    log.exception("発話処理でエラー")
                else:
                    log.error("発話処理でエラー: %s", type(e).__name__)
            finally:
                self.queue.task_done()

    async def handle_utterance(self, client, uid: int, pcm: bytes, ended_at: float) -> None:
        seconds = len(pcm) / BYTES_PER_SECOND
        name = self.names.get(uid, str(uid))
        if self.cfg.mode == "hybrid":
            # 話者名・ユーザーIDはログに出さない (APIへだけ送る。
            # IDはVMワーカーの許可リストID方式判定用)
            if self.cfg.debug_log_content:
                emit("verbose", f"[voice-bot] (debug) 話者: {name} (id={uid})", flush=True)
            # partialとfinalで同じ utterance_client_id を使う
            # (WS無効時はFIFOが空でNoneのまま=従来どおり)
            client_id = self._pop_utterance_client_id(uid)
            extra = ({"utterance_client_id": client_id}
                     if client_id is not None else {})
            if (getattr(self.cfg, "stt_location", "worker") == "ha"
                    and self.engine is not None
                    and not self._transcript_rejected):
                await self.post_transcript_utterance(
                    name, pcm, seconds, ended_at, user_id=uid, **extra)
                return
            emit("verbose", f"[voice-bot] {seconds:.1f}秒の発話 → voice_bridgeへ送信", flush=True)
            await self.post_audio(name, pcm, seconds, user_id=uid, **extra)
            return
        # 文字起こしが固まっても常駐を止めないよう期限を課す
        # (エンジン側でも期限付き。ここは呼び出し側の最終防衛)
        text = await asyncio.wait_for(
            asyncio.to_thread(self.engine.transcribe, pcm),
            timeout=getattr(stt, "transcribe_timeout_for", lambda _n: 180)(
                len(pcm)) + 30)
        t_transcribed = time.monotonic()
        emit("normal",
            f"[voice-bot] {seconds:.1f}秒の発話を文字起こし "
            f"({self.engine.name} {t_transcribed - ended_at:.1f}秒、"
            f"{len(text or '')}文字)",
            flush=True,
        )
        if not text:
            return
        if self.cfg.debug_log_content:
            emit("verbose", f"[voice-bot] (debug) 文字起こし: 「{text}」", flush=True)

        if self.cfg.echo_transcript:
            reply = f"「{text[:100]}」と聞こえました。"
        else:
            reply = next(self.ack_cycle)
        if self.cfg.debug_log_content:
            emit("verbose", f"[voice-bot] (debug) 返答: 「{reply}」", flush=True)
        await self.speak(reply)
        emit("verbose",
            f"[voice-bot] 返答再生開始まで発話終了から "
            f"{time.monotonic() - ended_at:.1f}秒",
            flush=True,
        )

    @staticmethod
    def pcm48k_stereo_to_16k_mono(pcm: bytes) -> bytes:
        """48kHz/16bit/stereo PCM を 16kHz/16bit/mono PCM に変換する。

        VM側SenseVoiceは16kHzモノラル前提のため精度影響はなく、
        送信サイズが1/6になる (遅延短縮)。
        """
        # フレーム境界 (4バイト) に切り詰める
        pcm = pcm[: len(pcm) - (len(pcm) % 4)]
        try:
            import audioop

            mono = audioop.tomono(pcm, 2, 0.5, 0.5)
            converted, _ = audioop.ratecv(mono, 2, 1, 48000, 16000, None)
            return converted
        except ImportError:
            # audioop が無い環境 (Python 3.13+) 向けの素朴な変換:
            # L/R平均でモノラル化し、3サンプル平均で1/3に間引く
            import array

            samples = array.array("h")
            samples.frombytes(pcm)
            if sys.byteorder == "big":
                samples.byteswap()
            mono = [
                (samples[i] + samples[i + 1]) // 2
                for i in range(0, len(samples), 2)
            ]
            out = array.array(
                "h",
                (
                    (mono[i] + mono[i + 1] + mono[i + 2]) // 3
                    for i in range(0, len(mono) - 2, 3)
                ),
            )
            if sys.byteorder == "big":
                out.byteswap()
            return out.tobytes()

    @classmethod
    def pcm_to_wav(cls, pcm: bytes) -> bytes:
        """発話PCM (48kHz/16bit/stereo) を16kHzモノラルwavバイト列にする。"""
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            wf.writeframes(cls.pcm48k_stereo_to_16k_mono(pcm))
        return buf.getvalue()

    @staticmethod
    def reply_suffix(reply: dict, data: bytes) -> str:
        """返答音声ファイルの拡張子を決める (ffmpeg再生用)。

        reply情報の filename 系フィールドがあればその拡張子を優先し、
        無ければ中身 (マジックバイト) で判定する。opus/wav 両対応。
        """
        allowed = {".opus", ".ogg", ".wav", ".mp3", ".m4a", ".flac"}
        for key in ("filename", "file_name", "name", "file"):
            value = reply.get(key)
            if isinstance(value, str) and "." in value:
                suffix = "." + value.rsplit(".", 1)[-1].lower()
                if suffix in allowed:
                    return suffix
        if data.startswith(b"OggS"):
            return ".opus" if b"OpusHead" in data[:64] else ".ogg"
        if data.startswith(b"RIFF") and data[8:12] == b"WAVE":
            return ".wav"
        if data.startswith(b"fLaC"):
            return ".flac"
        if data.startswith(b"ID3") or data[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
            return ".mp3"
        return ".wav"

    @staticmethod
    async def _with_retry(description: str, factory, retryable=None):
        """factory() を最大 POST_ATTEMPTS 回試す (間隔 1秒→3秒)。

        応答だけ失われた場合の二重登録は冪等キー (client_id) で統合側が防ぐ。
        全て失敗したら最後の例外を上げる。retryable(例外) が False の
        失敗 (形式拒否のHTTP 400等、再送しても直らないもの) は即座に上げる。
        """
        delay = 1.0
        for attempt in range(1, POST_ATTEMPTS + 1):
            try:
                return await factory()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                if attempt >= POST_ATTEMPTS or (
                        retryable is not None and not retryable(e)):
                    raise
                emit("quiet",
                    f"[voice-bot] {description}に失敗 ({attempt}/{POST_ATTEMPTS}): {e}。"
                    f"{delay:.0f}秒後に再試行します",
                    flush=True,
                )
                await asyncio.sleep(delay)
                delay *= 3

    def _note_utterance_posted(self, utterance_id) -> None:
        if utterance_id is not None:
            self._session_utterance_ids.add(str(utterance_id))
        try:
            self._schedule_filler()
        except RuntimeError:
            pass

    async def post_transcript_utterance(
            self, name: str, pcm: bytes, seconds: float,
            ended_at: float, user_id=None,
            utterance_client_id: str | None = None) -> None:
        """hybrid+stt_location=ha: 宅内文字起こししてtextだけ送る。

        文字起こし失敗・統合のtext拒否 (旧統合) では発話を失わない
        よう音声送信へフォールバックする。拒否されたら以後は最初
        から音声送信にする (毎回400を踏まない)。
        """
        try:
            text = await asyncio.wait_for(
                asyncio.to_thread(self.engine.transcribe, pcm),
                timeout=getattr(stt, "transcribe_timeout_for",
                                lambda _n: 180)(len(pcm)) + 30)
        except Exception as e:  # noqa: BLE001
            emit("quiet",
                f"[voice-bot] 宅内文字起こしに失敗しました ({e!r})。"
                "音声送信へフォールバックします",
                flush=True)
            await self.post_audio(
                name, pcm, seconds, user_id=user_id,
                **({"utterance_client_id": utterance_client_id}
                   if utterance_client_id is not None else {}))
            return
        stt_sec = time.monotonic() - ended_at
        text = (text or "").strip()
        emit("normal",
            f"[voice-bot] {seconds:.1f}秒の発話を宅内文字起こし "
            f"({self.engine.name} {stt_sec:.1f}秒、{len(text)}文字)",
            flush=True)
        if self.cfg.debug_log_content:
            emit("verbose", f"[voice-bot] (debug) 文字起こし: 「{text}」", flush=True)
        if not text:
            return
        client_id = utterance_client_id or uuid.uuid4().hex
        # WS接続中は transcript_final を先に試し、失敗時だけHTTPへ
        if getattr(self.cfg, "ws_enabled", False):
            frame = ws_proto.transcript_final_frame(
                utterance_client_id=client_id, text=text,
                seconds=seconds, name=name, user_id=user_id,
                stt_engine=self.engine.name)
            if await self._send_ws(frame, "transcript_final"):
                self._note_utterance_posted(client_id)
                emit("normal",
                    f"[voice-bot] ws: transcriptを送信しました "
                    f"(id={client_id}, {self.engine.name}、"
                    f"文字起こし{stt_sec:.1f}秒)",
                    flush=True)
                return
        try:
            utterance_id = await self._with_retry(
                "transcript送信",
                lambda: self.bridge.post_transcript(
                    name, seconds, text, client_id=client_id,
                    user_id=user_id, stt_engine=self.engine.name),
                retryable=lambda e: not is_http_status(e, 400),
            )
        except Exception as e:  # noqa: BLE001
            if is_http_status(e, 400):
                self._transcript_rejected = True
                emit("quiet",
                    "[voice-bot] transcript発話がHTTP 400で拒否され"
                    "ました。統合 voice_bridge が旧版 (0.1.3未満) の"
                    "可能性があります。統合を0.1.3以上へ更新して"
                    "ください (更新後はアドオン再起動でtranscript"
                    "送信に戻ります)。今回は音声で再送し、以後も"
                    "音声で送信します",
                    flush=True)
            else:
                emit("quiet",
                    f"[voice-bot] transcript送信エラー: {e}。"
                    "音声送信へフォールバックします",
                    flush=True)
            await self.post_audio(
                name, pcm, seconds, user_id=user_id,
                **({"utterance_client_id": utterance_client_id}
                   if utterance_client_id is not None else {}))
            return
        self._note_utterance_posted(utterance_id)
        emit("normal",
            f"[voice-bot] transcriptを送信しました "
            f"(id={utterance_id}, {self.engine.name}、"
            f"文字起こし{stt_sec:.1f}秒)",
            flush=True)

    async def post_audio(self, name: str, pcm: bytes, seconds: float,
                         user_id=None,
                         utterance_client_id: str | None = None) -> None:
        """hybrid: 発話音声を voice_bridge API へPOSTする (再試行あり)。

        user_id はVMワーカーの許可リストID方式判定用に名前と合わせて
        送る (表示名だけでは同名・改名で判定が崩れるため)。
        """
        wav = self.pcm_to_wav(pcm)
        audio, filename = wav, "utterance.wav"
        utterance_format = os.environ.get(
            "UTTERANCE_FORMAT", "auto").strip().lower()
        if utterance_format in ("auto", "opus") \
                and not self._opus_utterance_rejected:
            opus = await asyncio.to_thread(encode_utterance_opus, wav)
            if opus is not None:
                audio, filename = opus, "utterance.opus"
            elif utterance_format == "opus":
                emit("normal", "[voice-bot] opus圧縮できないためwavで送信します",
                      flush=True)
        client_id = utterance_client_id or uuid.uuid4().hex
        # WS接続中は chunk+final を先に試し、失敗時だけHTTPへ。
        # 途中まで送れた場合もfinal未送信ならワーカー側で発話に
        # ならない前提で、HTTP再送を正とする
        if getattr(self.cfg, "ws_enabled", False) and self._ws_connected:
            audio_format = filename.rsplit(".", 1)[-1]
            chunks = ws_proto.audio_chunk_frames(
                audio, utterance_client_id=client_id,
                audio_format=audio_format)
            sent = True
            for chunk in chunks:
                if not await self._ws_client.send_frame(chunk):
                    sent = False
                    break
            if sent:
                sent = await self._ws_client.send_frame(
                    ws_proto.audio_final_frame(
                        utterance_client_id=client_id, seconds=seconds,
                        name=name, user_id=user_id,
                        audio_format=audio_format, chunks=len(chunks)))
            if sent:
                self._note_utterance_posted(client_id)
                emit("normal",
                    f"[voice-bot] ws: 発話を送信しました (id={client_id}, "
                    f"{audio_format} {len(audio) / 1024:.1f}KB、"
                    f"{len(chunks)}チャンク)",
                    flush=True)
                return
            emit("quiet",
                 "[voice-bot] ws: 発話音声の送信に失敗したため"
                 "HTTPへフォールバックします (send_failed)",
                 flush=True)
        elif getattr(self.cfg, "ws_enabled", False):
            emit("verbose",
                 "[voice-bot] ws: 発話音声は未接続のため"
                 "HTTPへフォールバックします (not_connected)",
                 flush=True)
        try:
            try:
                utterance_id = await self._with_retry(
                    "発話送信",
                    lambda: self.bridge.post_utterance(
                        name, seconds, audio, client_id=client_id,
                        user_id=user_id, filename=filename,
                    ),
                    # opusのHTTP 400は形式拒否 (旧統合がopus未対応) で
                    # 再送しても直らないため、即wavフォールバックへ回す
                    retryable=lambda e: not (
                        filename.endswith(".opus")
                        and is_http_status(e, 400)),
                )
            except Exception as e:  # noqa: BLE001
                if not (filename.endswith(".opus")
                        and is_http_status(e, 400)):
                    raise
                # 統合がopus対応 (0.1.1) より古い可能性が高い。wavで
                # 送り直す。client_id は新規にする (opus側が万一
                # 登録されていた場合に冪等キーで弾かれないため)。
                # 以後の発話は最初からwavにする (毎回400を踏まない)。
                self._opus_utterance_rejected = True
                emit("quiet",
                    "[voice-bot] opus発話がHTTP 400で拒否されました。"
                    "統合 voice_bridge が旧版 (0.1.1未満) の可能性が"
                    "あります。統合を0.1.1以上へ更新してください"
                    " (更新後はアドオン再起動でopus送信に戻ります)。"
                    "今回はwavで再送し、以後もwavで送信します",
                    flush=True)
                audio, filename = wav, "utterance.wav"
                client_id = uuid.uuid4().hex
                utterance_id = await self._with_retry(
                    "発話送信 (wavフォールバック)",
                    lambda: self.bridge.post_utterance(
                        name, seconds, audio, client_id=client_id,
                        user_id=user_id, filename=filename,
                    ),
                )
                self._note_utterance_posted(utterance_id)
                emit("quiet", f"[voice-bot] 発話を送信しました (id={utterance_id}, "
                      f"wav {len(audio) / 1024:.1f}KB, "
                      "opus拒否のためフォールバック)", flush=True)
                return
            self._note_utterance_posted(utterance_id)
            emit("normal", f"[voice-bot] 発話を送信しました (id={utterance_id}, "
                  f"{filename.rsplit('.', 1)[-1]} "
                  f"{len(audio) / 1024:.1f}KB)", flush=True)
        except Exception as e:  # noqa: BLE001 - 失敗しても常駐は落とさない
            emit("quiet", f"[voice-bot] 発話送信エラー (voice_bridge): {e}", flush=True)

    async def post_bridge_event(self, event_type: str,
                                names: list[str] | None = None,
                                user_ids: list[str] | None = None,
                                extra_payload: dict | None = None) -> bool:
        """hybrid: 入退室イベントを voice_bridge へ通知する (再試行あり)。

        送信できたら True (呼び出し側のセッション状態更新用)。

        joined には表示名 (挨拶用) とユーザーID (VMワーカーの
        許可リストID方式判定用) の両方を送る。名前もIDも無い参加は
        ワーカー側で許可リスト設定時に拒否される (fail-close) ため、
        ここで送り忘れるとID方式の許可リストが機能しない。
        """
        label = {"joined": "参加", "left": "退出",
                 "heard": "聞かれた分"}.get(event_type, event_type)
        payload: dict = dict(extra_payload or {})
        if names:
            payload["names"] = names
        if user_ids:
            payload["user_ids"] = [str(v) for v in user_ids]
        # WS接続中は joined/left/heard を先に試し、失敗時だけHTTPへ
        if getattr(self.cfg, "ws_enabled", False) \
                and event_type in ("joined", "left", "heard"):
            frame = ws_proto.event_frame(event_type, **payload)
            if await self._send_ws(frame, f"{label}イベント"):
                emit("verbose",
                     f"[voice-bot] ws: {label}イベントを送信しました",
                     flush=True)
                return True
        payload = payload or None
        client_id = uuid.uuid4().hex
        try:
            await self._with_retry(
                f"{label}イベント送信",
                lambda: self.bridge.post_event(
                    event_type, payload, client_id=client_id
                ),
            )
            emit("verbose", f"[voice-bot] {label}イベントを送信しました", flush=True)
            return True
        except Exception as e:  # noqa: BLE001
            emit("quiet",
                f"[voice-bot] {label}イベント送信エラー (voice_bridge): {e}",
                flush=True,
            )
            return False

    async def report_heard(self) -> None:
        """割り込み時: 聞かれた分だけを heard イベントでワーカーへ送る。

        旧ワーカーは未知イベントとして無視する (後方互換)。
        返答文そのものはログに出さない。
        """
        current = self._current_reply or {}
        snap = self._heard.snapshot(current.get("in_reply_to"))
        if snap is None:
            snap = {"in_reply_to": current.get("in_reply_to"),
                    "heard_reply_ids": [], "heard_text": ""}
        payload = {
            "in_reply_to": snap.get("in_reply_to"),
            "heard_reply_ids": snap.get("heard_reply_ids") or [],
            "heard_text": (snap.get("heard_text") or "")[:4000],
            "interrupted_reply_id": current.get("id"),
            "interrupted": True,
        }
        emit("normal",
            "[voice-bot] duplex: 聞かれた分を報告します "
            f"(再生済み{len(payload['heard_reply_ids'])}文、"
            f"{len(payload['heard_text'])}文字、割り込み)",
            flush=True)
        await self.post_bridge_event("heard", extra_payload=payload)

    # -- 相槌フィラー事前合成キャッシュ (opt-in) --
    FILLER_TEXTS = ("うん、考え中です。", "なるほど、少し待ってください。",
                    "はい、確認しています。")

    async def prepare_filler_cache(self) -> None:
        """起動時に相槌を事前合成してキャッシュする (filler_enabled時)。"""
        if not self.cfg.filler_enabled or self.tts_engine is None:
            return
        for text in self.FILLER_TEXTS:
            try:
                path = await asyncio.to_thread(
                    self.tts_engine.synthesize, text)
                self._filler_cache.append(Path(path))
            except Exception as e:  # noqa: BLE001
                emit("quiet",
                    f"[voice-bot] フィラー事前合成に失敗しました: {e!r}",
                    flush=True)
                break
        if self._filler_cache:
            emit("normal",
                f"[voice-bot] duplex: フィラー{len(self._filler_cache)}件を"
                "事前合成しました (キャッシュ)",
                flush=True)

    def _schedule_filler(self) -> None:
        if not self.cfg.filler_enabled or not self._filler_cache:
            return
        self._awaiting_reply_since = time.monotonic()
        asyncio.create_task(self._filler_task(
            self._awaiting_reply_since))

    async def _filler_task(self, awaiting_since: float) -> None:
        await asyncio.sleep(self.cfg.filler_delay_seconds)
        # 新しい発話で待ち直しになっていたら出さない
        if self._awaiting_reply_since != awaiting_since:
            return
        ok, _reason = self._reflex.should_filler(
            time.monotonic(), awaiting_since, self.playing)
        if not ok:
            return
        if self.vc is None or not self.vc.is_connected():
            return
        emit("normal", "[voice-bot] duplex: フィラーを再生します (キャッシュ)",
             flush=True)
        await self._play_filler_cache()

    async def _play_filler_cache(self) -> None:
        """事前合成フィラーのコピーを再生する (ローカル/WS共用)。"""
        if not self._filler_cache:
            return
        cached = self._filler_cache[
            next(self._filler_cycle) % len(self._filler_cache)]
        # play_path はファイルを消すためコピーを渡す
        fd, name = tempfile.mkstemp(suffix=cached.suffix or ".wav",
                                     prefix="voice-filler-")
        os.close(fd)
        shutil.copyfile(cached, name)
        await self.play_path(Path(name))

    async def post_joined_event(self, names: list[str] | None = None,
                                user_ids: list[str] | None = None) -> bool:
        return await self.post_bridge_event("joined", names, user_ids)

    async def post_left_event(self) -> bool:
        return await self.post_bridge_event("left")

    async def speak(self, text: str) -> None:
        if self.vc is None or not self.vc.is_connected():
            emit("quiet", "[voice-bot] VC未接続のため読み上げを省略します", flush=True)
            return
        t0 = time.monotonic()
        path = await asyncio.to_thread(self.tts_engine.synthesize, text)
        emit("normal",
            f"[voice-bot] {self.tts_engine.name} 合成 {time.monotonic() - t0:.1f}秒",
            flush=True,
        )
        await self.play_path(path)

    async def play_path(self, path: Path) -> bool:
        """音声ファイルを再生する。最後まで再生できたら True。

        同時再生はロックで直列化し、完了コールバックが来ない場合は
        タイムアウトで止める。割り込みで止めた場合は False
        (聞かれた分の記録用)。"""
        async with self._play_lock:
            return await self._play_path_locked(path)

    async def _play_path_locked(self, path: Path) -> bool:

        if self.vc is None or not self.vc.is_connected():
            emit("quiet", "[voice-bot] VC未接続のため再生を省略します", flush=True)
            path.unlink(missing_ok=True)
            return False
        done = asyncio.Event()
        loop = asyncio.get_running_loop()
        play_error: list = []

        def _after(err) -> None:
            if err is not None:
                play_error.append(err)
            loop.call_soon_threadsafe(done.set)

        self.playing = True
        self._playback_started_at = time.monotonic()
        self._barge_triggered = False
        with self._audio_lock:
            for detector in self.barge_detectors.values():
                detector.reset()
            self._reflex.reset_playback()
        vc = self.vc
        completed = False
        try:
            source = make_ffmpeg_pcm_audio(path)
            self._current_source = source
            vc.play(source, after=_after)
            deadline = time.monotonic() + PLAYBACK_TIMEOUT_SECONDS
            while not done.is_set():
                if not vc.is_connected():
                    # 切断で完了コールバックが来ないまま再生タスクが
                    # 長時間塞がらないようにする (再参加後の返答を守る)
                    emit("quiet",
                        "[voice-bot] 再生中にVCが切断されたため"
                        "再生を中止します",
                        flush=True,
                    )
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    emit("quiet",
                        "[voice-bot] 再生がタイムアウトしたため停止します",
                        flush=True,
                    )
                    try:
                        vc.stop()
                    except Exception:  # noqa: BLE001
                        pass
                    break
                try:
                    await asyncio.wait_for(
                        done.wait(), timeout=min(1.0, remaining))
                except TimeoutError:
                    pass
            completed = done.is_set() and not play_error \
                and not self._barge_triggered
            if play_error:
                # reprだけでは原因が分からなかった (NotImplementedError
                # の発生箇所が追えなかった) ためトレースバックを出す。
                # 音声・発話内容は含まない。
                emit("quiet",
                    "[voice-bot] 再生エラー:\n"
                    + "".join(traceback.format_exception(play_error[0])),
                    flush=True,
                )
        finally:
            barged = self._barge_triggered
            self.playing = False
            self._playback_started_at = None
            self._barge_triggered = False
            self._current_source = None
            with self._audio_lock:
                for detector in self.barge_detectors.values():
                    detector.reset()
                self._reflex.reset_playback()
                if not barged:
                    # 割り込みでなければ再生中に溜まった音はエコーとして捨てる。
                    # 割り込み時は発話の途中なので区切り状態を残し、
                    # 続きを聞いて通常どおり確定させる
                    for uid, seg in self.segmenters.items():
                        if seg.in_speech:
                            self._discard_partial_session(uid)
                        seg.reset()
            path.unlink(missing_ok=True)
        return completed

    # -- hybrid: voice_bridge から返答音声 (opus/wav) を受信 --
    def _forget_reply_id_memory(self) -> None:
        """返答ID巻き戻り時: 旧ID空間の記憶を捨てる (再発行ID対策)。"""
        self.processed_reply_ids.clear()
        self._inflight_reply_ids.clear()
        self._discarded_reply_ids.clear()
        self._discarded_in_reply_to.clear()
        self._session_utterance_ids.clear()
        self._discard_watermark = None

    async def reply_poll_loop(self, generation: int | None = None) -> None:
        """repliesをロングポーリング (wait=25) で待ち、新着を再生キューへ入れる。

        初回は最新IDだけ取得し、参加前の古い返答は再生しない。
        統合がwait未対応で即時空応答が返る場合や
        接続失敗時は、0.3秒間隔ポーリングにフォールバックする。
        全員退出で世代が進んだら、取得中だったロングポーリングの
        結果は新セッションへ投入せず、旧タスクとして終了する
        (キャンセルが効かず生き残った場合の再再生防止)。
        """
        if generation is None:
            generation = self._reply_generation
        while True:
            if self._is_stale_generation(generation):
                return
            started = time.monotonic()
            after = self.last_reply_id
            try:
                wait = None if after is None else 25
                replies, latest = await self.bridge.fetch_replies(
                    after=after, wait=wait
                )
                if self._is_stale_generation(generation):
                    # 退出→再入室を跨いだ取得結果。カーソルもキューも
                    # 触らずに終了する
                    return
                if after is None:
                    latest_int = self._reply_id_int(latest)
                    if latest_int is not None \
                            and self._reply_id_high_water is not None \
                            and latest_int < self._reply_id_high_water:
                        # 不在中にストアが作り直されIDが巻き戻った。
                        # 旧IDの処理済み/破棄済み記憶で新しい挨拶等を
                        # 飛ばさないよう捨てる
                        emit("verbose",
                            "[voice-bot] 返答IDの巻き戻りを検知。"
                            f"{self._reply_id_high_water} -> {latest}",
                            flush=True,
                        )
                        self._forget_reply_id_memory()
                    self.last_reply_id = latest if latest is not None else 0
                    self._reply_id_high_water = self._reply_id_int(
                        self.last_reply_id)
                    if self._cursor_ready_event is not None:
                        self._cursor_ready_event.set()
                    emit("verbose",
                        f"[voice-bot] voice_bridge 接続OK (最新reply id={self.last_reply_id})",
                        flush=True,
                    )
                else:
                    # ストア側IDが巻き戻っていたら追従する (relayと共通仕様。
                    # 残すと新しいID空間の同じIDが処理済みとして捨てられ、
                    # 返答が再生されなくなる)
                    if latest is not None and not replies:
                        latest_int = self._reply_id_int(latest)
                        after_int = self._reply_id_int(after)
                        if latest_int is not None and after_int is not None \
                                and latest_int < after_int:
                            emit("verbose",
                                "[voice-bot] 返答IDの巻き戻りを検知。"
                                f"{after} -> {latest}",
                                flush=True,
                            )
                            self.last_reply_id = latest
                            self._reply_id_high_water = latest_int
                            self._forget_reply_id_memory()
                            continue
                    self._note_reply_id_seen(latest)
                    # 文単位で複数replyが届いてもID順にキューへ入れ、順序を保つ。
                    # processed 化はダウンロード成功後 (reply_download_loop)。
                    # ここでは inflight で重複投入だけ防ぐ
                    advanced = after
                    for reply in sorted(replies, key=lambda r: str(r["id"]).zfill(20)):
                        rid = str(reply["id"])
                        self._note_reply_id_seen(reply["id"])
                        if rid in self.processed_reply_ids or rid in self._inflight_reply_ids:
                            advanced = reply["id"]
                            continue
                        if self._is_discarded_reply(reply):
                            # 割り込み/退出で破棄した返答の続きは再生しない
                            self.processed_reply_ids.add(rid)
                            advanced = reply["id"]
                            continue
                        reply["_generation"] = generation
                        try:
                            self.reply_queue.put_nowait(reply)
                        except asyncio.QueueFull:
                            # 満杯分は last_reply_id を進めず次回ポーリングで
                            # 取り直す (処理済みにして消さない)。退出時は
                            # 世代とカーソルがリセットされるため再入室後に
                            # 取り直して再生することはない
                            emit("verbose",
                                "[voice-bot] 返答キューが満杯のため残りは次回取得します",
                                flush=True,
                            )
                            break
                        self._inflight_reply_ids.add(rid)
                        advanced = reply["id"]
                    else:
                        if latest is not None:
                            advanced = latest
                    if self._is_stale_generation(generation):
                        return
                    self.last_reply_id = advanced
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - 再試行し続ける
                if self._is_stale_generation(generation):
                    return
                now = time.monotonic()
                if now - getattr(self, "_last_poll_error_log", 0) >= 60:
                    self._last_poll_error_log = now
                    emit("quiet",
                        f"[voice-bot] voice_bridge ポーリングエラー: {e}",
                        flush=True,
                    )
                await asyncio.sleep(0.3)
                continue
            # ロングポーリングが効いていれば応答まで時間が掛かる。
            # 即時空応答 (wait未対応) のときだけ間隔を空けて忙回転を防ぐ
            if time.monotonic() - started < 1.0:
                await asyncio.sleep(0.3)

    def _reply_tasks_alive(self) -> bool:
        tasks = (
            self._reply_poll_task,
            self._reply_download_task,
            self._reply_play_task,
        )
        return all(t is not None and not t.done() for t in tasks)

    async def _cancel_and_wait(self, tasks, timeout: float = 10.0) -> None:
        """タスクをキャンセルして完了まで待つ (上限付き)。

        キャンセルだけして即再作成すると、旧タスクが新タスクと
        並行してキュー・カーソルを触る競合が起きるため、再作成前に
        必ず完了を待つ。無限に待たないよう上限を付け、超過時は
        ログして先へ進む (生き残った旧タスクは世代ガードで
        無効化される)。wait_for(gather) はキャンセルを無視する
        子がいると上限を超えて待ち続けるため asyncio.wait を使う。
        """
        live = [t for t in tasks if t is not None and not t.done()]
        for task in live:
            task.cancel()
        if not live:
            return
        done, pending = await asyncio.wait(live, timeout=timeout)
        for task in done:
            if not task.cancelled():
                task.exception()  # 例外を回収 (警告防止)
        if pending:
            for task in pending:
                task.cancel()
                self._stale_reply_tasks.add(task)
                task.add_done_callback(self._stale_reply_tasks.discard)
            emit("quiet", "[voice-bot] 警告: 旧返答タスクの終了待ちが"
                  f"{timeout:.0f}秒を超えました", flush=True)

    async def start_reply_tasks(self, *, reset_cursor: bool = True) -> None:
        """hybrid: VC参加中だけ返答ポーリング/再生タスクを動かす。

        3タスクのどれか1つでも死んでいたら、生き残りを止めて全て
        作り直す (一部死亡のまま無言で返答が止まるのを防ぐ)。
        reset_cursor=False は参加中/切断復旧用で、カーソルとキューを
        保持して続きから再開する。reset_cursor=True (新規参加) は
        タスクが生きていても必ず破棄+リセットを適用する (退出検知が
        遅れて旧タスクが残ったまま再入室した場合に、前の回答を
        再生しないため)。
        """
        if self._reply_tasks_alive() and not reset_cursor \
                and not self._is_stale_generation(
                    self._reply_task_generation):
            return
        if self._reply_tasks_alive():
            # 新規参加なのに旧タスクが生きている: 先に意図的退出と
            # 同じ破棄 (世代更新・未再生破棄・カーソルリセット) を行う
            await self.stop_reply_tasks()
        # 旧タスクのキャンセル完了を待ってから作り直す (競合防止)。
        # 上限を超えて生き残った旧タスクは世代ガードで無効化される
        await self._cancel_and_wait((
            self._reply_poll_task,
            self._reply_download_task,
            self._reply_play_task,
        ))
        if reset_cursor:
            # 参加前の古い返答は再生しない (初回ポーリングで最新IDだけ拾う)。
            # stop_reply_tasks 経由で既に破棄済みでも冪等に再適用する
            self._reply_generation += 1
            self._discard_session_utterances()
            self._drain_reply_queues_marking_discarded()
            self._inflight_reply_ids.clear()
            self._current_reply = None
            self.last_reply_id = None
        else:
            # 死んだタスクが掴んでいた分の inflight は残すと重複防止に
            # 引っかかり続けるため、復旧時は捨てる (カーソルは進んでいる
            # ので再取得はされない。その1件は諦めて次から再生する)。
            # キュー内の未再生返答は保持する (切断復旧で再生する)
            self._inflight_reply_ids = BoundedSet()
        if self.last_reply_id is None:
            self._cursor_ready_event = asyncio.Event()
        else:
            self._cursor_ready_event = None
        generation = self._reply_generation
        self._reply_task_generation = generation
        self._reply_poll_task = asyncio.create_task(
            self.reply_poll_loop(generation))
        self._reply_download_task = asyncio.create_task(
            self.reply_download_loop(generation)
        )
        self._reply_play_task = asyncio.create_task(
            self.reply_play_loop(generation))

    async def wait_reply_cursor_ready(self, timeout: float = 3.0) -> None:
        """初回カーソル取得を待つ (joined送信前用)。

        待たないと、挨拶がカーソル取得前に投稿された場合に初回
        ポーリングが挨拶IDを最新として拾い、挨拶を読み飛ばす。
        取得できない場合は上限で諦めて joined を送る (挨拶が
        読み飛ばされる可能性は残るが、参加自体を止めない)。
        """
        event = self._cursor_ready_event
        if event is None or event.is_set():
            return
        try:
            await asyncio.wait_for(event.wait(), timeout=timeout)
        except TimeoutError:
            emit("verbose", "[voice-bot] 返答カーソルの初回取得が"
                  f"{timeout:.0f}秒以内に終わらなかったため、"
                  "参加イベントを先に送ります", flush=True)

    async def ensure_reply_tasks(self) -> None:
        """参加中に返答タスクが死んでいたらカーソル保持で再起動する。"""
        if self._hybrid_joined and not self._reply_tasks_alive():
            emit("quiet",
                "[voice-bot] 返答タスクの停止を検知。再起動します",
                flush=True,
            )
            await self.start_reply_tasks(reset_cursor=False)

    async def stop_reply_tasks(self) -> None:
        """意図的退出/終了: 未再生返答を破棄してタスクを止める。

        先に世代を進めて未再生分 (キュー・prepared・合成中) と
        現セッション発話への遅延回答を破棄対象にし、カーソルを
        リセットする。キャンセルが上限内に効かず旧タスクが
        生き残っても、世代ガードで新セッションへ投入・再生
        できない。切断 (人が残っている) では呼ばないこと
        (キューとカーソルを保持して再参加後に続きを再生する)。
        """
        self._reply_generation += 1
        self._discard_session_utterances()
        self._drain_reply_queues_marking_discarded()
        self._inflight_reply_ids.clear()
        self._current_reply = None
        self.last_reply_id = None
        tasks = [
            t
            for t in (
                self._reply_poll_task,
                self._reply_download_task,
                self._reply_play_task,
            )
            if t is not None and not t.done()
        ]
        self._reply_poll_task = None
        self._reply_download_task = None
        self._reply_play_task = None
        self._reply_task_generation = None
        await self._cancel_and_wait(tasks)
        # キャンセル待ちの間に旧タスクが投入した分も破棄する
        # (prepared へ put 中だった分など)
        self._drain_reply_queues_marking_discarded()
        self._inflight_reply_ids.clear()

    async def reply_download_loop(
            self, generation: int | None = None) -> None:
        """返答音声を順序どおり先読みダウンロードする (再生と並行)。

        文単位で複数replyが届いても、単一ループで処理するので
        ダウンロード順・再生順はID順のまま保たれる。退出で世代が
        進んだら、合成/ダウンロード中の結果は破棄して終了する。
        """
        if generation is None:
            generation = self._reply_generation
        while True:
            reply = await self.reply_queue.get()
            rid = str(reply["id"])
            requeued = False
            try:
                if self._is_stale_generation(generation):
                    if not self._is_stale_generation(
                            reply.get("_generation")):
                        # 新セッションの返答を旧タスクが掴んでしまった。
                        # 捨てずにキューへ戻して終了する
                        try:
                            self.reply_queue.put_nowait(reply)
                        except asyncio.QueueFull:
                            await self.reply_queue.put(reply)
                        requeued = True
                    else:
                        self.processed_reply_ids.add(rid)
                    return
                if self._is_discarded_reply(reply):
                    self.processed_reply_ids.add(rid)
                    continue
                if reply.get("delivery") == "text":
                    # text返答: 宅内chibiで直列合成する (並行合成は
                    # CPU競合で大幅に遅くなる実測があるため単一ループ)。
                    # 合成中に割り込み/退出が入ったら破棄する
                    text = str(reply.get("text") or "").strip()
                    if not text:
                        self.processed_reply_ids.add(rid)
                        continue
                    if self.tts_engine is None:
                        emit("quiet", "[voice-bot] text返答を受信しましたが"
                              "宅内TTSが未設定です。tts_engine=chibi に"
                              "するか、ワーカー reply_delivery=audio に"
                              "してください", flush=True)
                        self.processed_reply_ids.add(rid)
                        continue
                    t0 = time.monotonic()
                    path = await asyncio.to_thread(
                        self.tts_engine.synthesize, text)
                    emit("normal", f"[voice-bot] chibi合成 {len(text)}文字 "
                          f"{time.monotonic() - t0:.2f}秒 (id={reply['id']})",
                          flush=True)
                    if self._is_stale_generation(generation) \
                            or self._is_discarded_reply(reply):
                        Path(path).unlink(missing_ok=True)
                        self.processed_reply_ids.add(rid)
                        if self._is_stale_generation(generation):
                            return
                        continue
                    self.processed_reply_ids.add(rid)
                    await self.prepared_reply_queue.put((reply, Path(path)))
                    continue
                audio_bytes = await self._with_retry(
                    "返答音声の取得",
                    lambda: self.bridge.download_reply(reply["id"]),
                )
                if self._is_stale_generation(generation) \
                        or self._is_discarded_reply(reply):
                    # ダウンロード中に割り込み/退出が入った古い返答は捨てる
                    self.processed_reply_ids.add(rid)
                    if self._is_stale_generation(generation):
                        return
                    continue
                suffix = self.reply_suffix(reply, audio_bytes)
                fd, name = tempfile.mkstemp(suffix=suffix, prefix="voice-reply-")
                with os.fdopen(fd, "wb") as f:
                    f.write(audio_bytes)
                # ダウンロード成功後に初めて処理済みにする
                self.processed_reply_ids.add(rid)
                await self.prepared_reply_queue.put((reply, Path(name)))
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                # 再試行しても取れなかった返答は、ここで初めて諦めて
                # 処理済みにする (無限に取り直して順序を止めない)
                self.processed_reply_ids.add(rid)
                emit("quiet", f"[voice-bot] 返答の取得/宅内合成エラー: {e}", flush=True)
            finally:
                if not requeued:
                    self._inflight_reply_ids.discard(rid)
                    self.reply_queue.task_done()

    async def reply_play_loop(self, generation: int | None = None) -> None:
        """ダウンロード済み返答を順序どおり再生する。"""
        if generation is None:
            generation = self._reply_generation
        while True:
            reply, path = await self.prepared_reply_queue.get()
            requeued = False
            try:
                if self._is_stale_generation(generation):
                    if not self._is_stale_generation(
                            reply.get("_generation")):
                        # 新セッションの返答を旧タスクが掴んでしまった
                        try:
                            self.prepared_reply_queue.put_nowait(
                                (reply, path))
                        except asyncio.QueueFull:
                            await self.prepared_reply_queue.put(
                                (reply, path))
                        requeued = True
                    else:
                        Path(path).unlink(missing_ok=True)
                    return
                if self._is_discarded_reply(reply):
                    Path(path).unlink(missing_ok=True)
                    continue
                # 切断からの再参加待ちの間は再生せず保持する
                # (未接続のまま play_path に渡すと返答が捨てられる)。
                # 全員退出で世代が進んだら保持せず破棄して終了する
                while self.vc is None or not self.vc.is_connected():
                    if self._is_stale_generation(generation):
                        Path(path).unlink(missing_ok=True)
                        return
                    await asyncio.sleep(0.5)
                if self._is_stale_generation(generation) \
                        or self._is_discarded_reply(reply):
                    Path(path).unlink(missing_ok=True)
                    if self._is_stale_generation(generation):
                        return
                    continue
                self._current_reply = reply
                self._awaiting_reply_since = None
                # 返答文はログに出さない
                emit("normal",
                    f"[voice-bot] 返答を再生します (id={reply['id']})",
                    flush=True,
                )
                completed = await self.play_path(path)
                if completed:
                    self._heard.note_played(reply)
                    self._last_reply_played_at = time.monotonic()
            except asyncio.CancelledError:
                Path(path).unlink(missing_ok=True)
                raise
            except Exception as e:  # noqa: BLE001
                emit("quiet", f"[voice-bot] 返答音声の再生エラー: {e}", flush=True)
                Path(path).unlink(missing_ok=True)
            finally:
                if self._current_reply is reply:
                    self._current_reply = None
                if not requeued:
                    self.prepared_reply_queue.task_done()

    # -- 接続管理 --
    async def run(self) -> int:
        import discord
        from discord.ext import voice_recv

        self.loop = asyncio.get_running_loop()
        ha_stt = (self.cfg.mode == "hybrid"
                  and getattr(self.cfg, "stt_location", "worker") == "ha")
        if self.cfg.mode == "hybrid" and not ha_stt:
            emit("normal", "[voice-bot] hybridモード: 宅内STTは使いません (VM側で文字起こし)", flush=True)
        else:
          if ha_stt:
            emit("normal",
                "[voice-bot] hybridモード: 宅内で文字起こしします "
                f"(stt_engine={self.cfg.stt_engine}、transcript送信。"
                "ワーカー stt_location=ha 推奨)",
                flush=True)
          try:
            self.engine = await asyncio.to_thread(
                stt.load_engine,
                self.cfg.stt_engine,
                self.cfg.whisper_model,
                self.cfg.model_dir,
                self.cfg.sensevoice_dir,
                self.cfg.haas_dir,
                self.cfg.haas_quant,
                self.cfg.haas_mode,
                getattr(self.cfg, "haas_threads", 0),
            )
          except Exception as e:  # noqa: BLE001
            if ha_stt:
                # 宅内STTが使えなくても会話は止めない: 音声送信へ倒す
                emit("quiet",
                    f"[voice-bot] 宅内文字起こしエンジンの準備に"
                    f"失敗しました: {e}。音声送信 (ワーカー側"
                    "文字起こし) へフォールバックします",
                    flush=True)
                self.engine = None
            else:
                emit("quiet", f"[voice-bot] 文字起こしエンジンの準備に失敗しました: {e}", flush=True)
                return 1
        if self.cfg.mode == "hybrid" and self.cfg.tts_engine != "chibi":
            emit("normal", "[voice-bot] hybridモード: 宅内TTSは使いません (VM側で合成)。""ワーカーの reply_delivery は既定で text のため、このままではtext返答を再生できません。""tts_engine=chibi にするか、ワーカーを reply_delivery=audio にしてください", flush=True)
        else:
            # hybrid+chibi: ワーカーのtext返答を宅内で合成する
            # (ワーカー側 reply_delivery=text が必要。音声返答が
            # 届いた場合はそのまま再生するので混在も可)
            if self.cfg.mode == "hybrid":
                emit("normal", "[voice-bot] hybridモード: chibi-ttsで宅内合成します "
                      "(text返答用。ワーカー reply_delivery=text)", flush=True)
            try:
                  self.tts_engine = await asyncio.to_thread(
                      tts.load_tts,
                      self.cfg.tts_engine,
                      self.cfg.tts_voice,
                      self.cfg.irodori_model,
                      self.cfg.irodori_voice_file,
                      self.cfg.irodori_threads,
                      self.cfg.irodori_precision,
                      self.cfg.chibi_voice,
                  )
            except Exception as e:  # noqa: BLE001 - 原因を出して止める (自動切替なし)
                  emit("quiet", f"[voice-bot] 読み上げエンジンの準備に失敗しました: {e}", flush=True)
                  return 1

        await self.prepare_filler_cache()
        self._start_ws_client()

        intents = discord.Intents.default()
        intents.voice_states = True
        client = discord.Client(intents=intents)
        bot = self

        def make_sink():
            class Sink(voice_recv.AudioSink):
                def wants_opus(self) -> bool:
                    return False

                def write(self, user, data) -> None:
                    bot.on_pcm(user, data.pcm)

                def cleanup(self) -> None:
                    pass

            return Sink()

        async def disconnect_vc() -> None:
            """VC接続を確実に畳む (listen失敗後の再接続詰まり防止)。"""
            vc = bot.vc
            bot.vc = None
            bot._listening = False
            if vc is not None:
                try:
                    vc.stop_listening()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    await vc.disconnect()
                except Exception:  # noqa: BLE001
                    pass

        async def fatal_channel_type(channel) -> None:
            """チャンネル種別違いは設定ミスなので、無反応で常駐せず
            明示エラーでプロセスを終了させる。"""
            emit("quiet",
                f"[voice-bot] エラー: チャンネル {bot.cfg.voice_channel_id} は"
                f"ボイスチャンネルではありません ({type(channel).__name__})。"
                "voice_channel_id の設定を確認してください。終了します",
                flush=True,
            )
            bot._fatal_code = 2
            await client.close()

        async def supervise() -> None:
            channel_id = int(bot.cfg.voice_channel_id)
            guard = bot._reconnect_guard
            while True:
                delay = ReconnectGuard.BACKOFF_SECONDS[0]
                try:
                    channel = client.get_channel(
                        channel_id
                    ) or await client.fetch_channel(channel_id)
                    if not isinstance(channel, discord.VoiceChannel):
                        await fatal_channel_type(channel)
                        return
                    bot.vc = await channel.connect(
                        cls=voice_recv.VoiceRecvClient, self_deaf=False,
                        reconnect=False
                    )
                    try:
                        bot.vc.listen(make_sink())
                    except Exception:
                        # 接続済み・未listen のまま残すと再接続できず詰まる
                        await disconnect_vc()
                        raise
                    bot._listening = True
                    guard.note_connected(time.monotonic())
                    emit("quiet",
                        "[voice-bot] 対象VCに参加しました。"
                        "話しかけてください"
                        + (f" (#{channel.name})"
                           if bot.cfg.debug_log_content else "")
                        + f" ({voice_diagnostics(bot.vc)})",
                        flush=True,
                    )
                    if not bot.greeted:
                        bot.greeted = True
                        await bot.speak("聞こえています。話しかけてください。")
                    while (
                        bot.vc is not None
                        and bot.vc.is_connected()
                        and bot._listening
                    ):
                        guard.note_stable(time.monotonic())
                        await asyncio.sleep(5)
                    now = time.monotonic()
                    lifetime = guard.connection_lifetime(now)
                    delay = guard.note_disconnect(now)
                    emit("quiet",
                        "[voice-bot] VCから切断されました "
                        f"(接続 {lifetime or 0:.0f}秒, "
                        f"{voice_diagnostics(bot.vc)})。"
                        f"{delay:.0f}秒後に再接続します",
                        flush=True)
                    await disconnect_vc()
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001
                    delay = guard.note_join_failure(time.monotonic())
                    emit("quiet",
                        f"[voice-bot] 接続エラー: {e!r}。"
                        f"{delay:.0f}秒後に再試行します",
                        flush=True,
                    )
                    await disconnect_vc()
                await asyncio.sleep(delay)

        async def leave_hybrid(post_left: bool = True) -> None:
            """hybrid: 返答ポーリングを止めてVCから退出し、leftを送る。

            supervise と終了処理が同時に呼んでも直列化する。先行した
            退出で参加状態が畳まれていれば後続は left を再送しない。
            """
            async with bot._leave_lock:
                was_joined = bot._hybrid_joined or bot.vc is not None
                await bot.stop_reply_tasks()
                vc = bot.vc
                bot.vc = None
                bot._listening = False
                bot._hybrid_joined = False
                bot._saw_empty = False
                bot.playing = False
                bot._playback_started_at = None
                bot._barge_triggered = False
                bot._current_reply = None
                with bot._audio_lock:
                    bot.segmenters.clear()
                    bot.barge_detectors.clear()
                    bot._partial_trackers.clear()
                    bot._utterance_client_ids.clear()
                    bot._voiced_fns.clear()
                    bot.names.clear()
                while not bot.queue.empty():
                    bot.queue.get_nowait()
                    bot.queue.task_done()
                if vc is not None:
                    try:
                        await vc.disconnect()
                    except Exception as e:  # noqa: BLE001
                        emit("quiet", f"[voice-bot] VC退出エラー: {e!r}", flush=True)
                if post_left and (was_joined or bot._left_pending
                                  or bot._reconnect_guard.session_open):
                    if await bot.post_left_event():
                        bot._left_pending = False
                        bot._reconnect_guard.note_left_posted()
                    # 送信失敗時はセッションを開いたままにし、次回退出・
                    # 終了処理で left を送り直す (joined抑制も継続する)

        async def supervise_hybrid() -> None:
            """hybrid: 対象VCにBot以外のメンバーがいる間だけ参加する。

            voice stateイベントで即時判定し、取りこぼし対策に5秒間隔でも
            再判定する。起動時に既に人がいればそのまま参加する。
            予期しない切断 (人が残っている) では left/joined を送り直さず
            セッションと返答タスク・カーソルを保持して再参加する
            (挨拶ループ防止)。短命接続が続く場合は再参加間隔を伸ばす。
            """
            channel_id = int(bot.cfg.voice_channel_id)
            guard = bot._reconnect_guard
            announced_waiting = False
            pending_transient = False
            retry_not_before = 0.0
            while True:
                humans = None
                try:
                    event = bot._state_event()
                    event.clear()
                    channel = client.get_channel(
                        channel_id
                    ) or await client.fetch_channel(channel_id)
                    if not isinstance(channel, discord.VoiceChannel):
                        await fatal_channel_type(channel)
                        return
                    bot_id = client.user.id if client.user is not None else None
                    humans = bot.count_humans(
                        channel.members, bot_id, bot.cfg.allowed_user_ids
                    )
                    connected = (
                        bot.vc is not None
                        and bot.vc.is_connected()
                        and bot._listening
                    )
                    now = time.monotonic()
                    if connected:
                        pending_transient = False
                        if bot._hybrid_joined:
                            guard.note_stable(now)
                    if humans == 0 and not guard.session_open:
                        retry_not_before = 0.0
                    if bot._saw_empty and connected and humans > 0 \
                            and bot._hybrid_joined:
                        # 全員退出→再入室が再判定より速かった。退出と
                        # して未再生返答を破棄し、次周期で新規参加する
                        # (セッション継続扱いで前の回答を再生しない)
                        emit("quiet",
                            "[voice-bot] 全員退出後の再入室を検知したため、"
                            "退出してから参加し直します",
                            flush=True,
                        )
                        bot._saw_empty = False
                        await leave_hybrid(post_left=True)
                        continue
                    if humans == 0:
                        bot._saw_empty = False
                    if bot._hybrid_joined and not connected and humans == 0:
                        # 切断されたまま全員退出していた場合の後始末
                        emit("quiet",
                            "[voice-bot] VC切断中に全員退出したため待機に戻ります",
                            flush=True,
                        )
                        await leave_hybrid(post_left=True)
                        connected = False
                        pending_transient = False
                        retry_not_before = 0.0
                    elif bot._hybrid_joined and not connected \
                            and humans > 0 and not pending_transient:
                        # 予期しない切断: left を送らず、返答タスクと
                        # カーソルを保持したまま再参加を待つ
                        lifetime = guard.connection_lifetime(now)
                        delay = guard.note_disconnect(now)
                        emit("quiet",
                            "[voice-bot] VCから切断されました "
                            f"(接続 {lifetime or 0:.0f}秒, "
                            f"{voice_diagnostics(bot.vc)})。"
                            "left/joinedは送らず"
                            f"{delay:.0f}秒後に再参加します",
                            flush=True)
                        await disconnect_vc()
                        with bot._audio_lock:
                            # 切断前の途中発話は持ち越さない
                            for uid, seg in list(bot.segmenters.items()):
                                if seg.in_speech:
                                    bot._discard_partial_session(uid)
                            bot.segmenters.clear()
                            bot.barge_detectors.clear()
                        pending_transient = True
                        retry_not_before = now + delay
                    if pending_transient and guard.transient_expired(now):
                        # 再参加できない状態が長引いたらセッションを
                        # 諦めて left を送る (参加中のまま固まらない)
                        emit("quiet",
                            "[voice-bot] 再参加できない状態が"
                            f"{ReconnectGuard.TRANSIENT_GIVE_UP_SECONDS:.0f}秒"
                            "続いたため、退出イベントを送って待機に戻ります",
                            flush=True)
                        await leave_hybrid(post_left=True)
                        pending_transient = False
                        connected = False
                        retry_not_before = now + guard.current_delay()
                    action = bot.hybrid_action(humans, connected)
                    if action == "join" and now < retry_not_before:
                        # バックオフ中: 人の退出は上の判定で拾うため、
                        # ここでは参加せず短く待って再判定する
                        try:
                            await asyncio.wait_for(
                                event.wait(),
                                timeout=min(5.0, retry_not_before - now))
                        except TimeoutError:
                            pass
                        continue
                    if action == "join":
                        bot.vc = await channel.connect(
                            cls=voice_recv.VoiceRecvClient, self_deaf=False,
                            reconnect=False
                        )
                        try:
                            bot.vc.listen(make_sink())
                        except Exception:
                            # 接続済み・未listen のまま「参加中」判定に
                            # ならないよう畳んでから再試行へ回す
                            await disconnect_vc()
                            raise
                        bot._listening = True
                        bot._hybrid_joined = True
                        announced_waiting = False
                        pending_transient = False
                        retry_not_before = 0.0
                        guard.note_connected(time.monotonic())
                        emit("quiet",
                            "[voice-bot] 対象VCにメンバーを検知して"
                            "参加しました。話しかけてください"
                            + (f" (#{channel.name})"
                               if bot.cfg.debug_log_content else "")
                            + f" ({voice_diagnostics(bot.vc)})",
                            flush=True,
                        )
                        # セッション継続中 (切断からの再参加) はカーソルを
                        # 保持し、新規参加時だけ古い返答を読み飛ばす
                        await bot.start_reply_tasks(
                            reset_cursor=not guard.session_open)
                        reason = guard.joined_suppression_reason(
                            time.monotonic())
                        if reason is not None:
                            guard.note_joined_suppressed(time.monotonic())
                            bot._left_pending = True
                            emit("verbose",
                                "[voice-bot] 参加イベント (joined) の送信を"
                                f"抑制しました ({reason})。挨拶は繰り返しません",
                                flush=True)
                        else:
                            bot._left_pending = True
                            # 挨拶が初回カーソル取得より先に投稿されて
                            # 読み飛ばされないよう、取得完了を待つ
                            await bot.wait_reply_cursor_ready()
                            if await bot.post_joined_event(
                                    bot.human_names(
                                        channel.members,
                                        bot_id,
                                        bot.cfg.allowed_user_ids,
                                    ),
                                    bot.human_ids(
                                        channel.members,
                                        bot_id,
                                        bot.cfg.allowed_user_ids,
                                    )):
                                guard.note_joined_posted(time.monotonic())
                    elif action == "leave":
                        emit("quiet",
                            "[voice-bot] 全員退出したためVCから退出します",
                            flush=True,
                        )
                        await leave_hybrid(post_left=True)
                        pending_transient = False
                        retry_not_before = 0.0
                    elif humans == 0 and not announced_waiting:
                        announced_waiting = True
                        emit("quiet",
                            "[voice-bot] 対象VCは無人のため待機中です"
                            " (メンバーが入ったら参加します)"
                            + (f" (#{channel.name})"
                               if bot.cfg.debug_log_content else ""),
                            flush=True,
                        )
                    # 参加中に返答タスクの一部が死んでいたら復旧する
                    # (5秒間隔の再判定ごとに確認)
                    if connected and bot._hybrid_joined:
                        await bot.ensure_reply_tasks()
                    try:
                        await asyncio.wait_for(event.wait(), timeout=5)
                    except TimeoutError:
                        pass
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001
                    now = time.monotonic()
                    delay = guard.note_join_failure(now)
                    retry_not_before = now + delay
                    emit("quiet",
                        f"[voice-bot] hybrid接続エラー: {e!r}。"
                        f"{delay:.0f}秒後に再試行します",
                        flush=True,
                    )
                    if bot.vc is not None and not bot._listening:
                        # 中途半端な接続だけ畳む。セッション (joined済み)
                        # と返答タスクは保持し、left は送らない。
                        # 人が退出していれば次回判定で left を送る
                        await disconnect_vc()
                        if bot._hybrid_joined and humans:
                            pending_transient = True
                    elif bot._hybrid_joined and not (
                            bot.vc is not None and bot.vc.is_connected()):
                        if humans:
                            pending_transient = True
                    # バックオフ中も人の退出を拾えるよう、寝ずに
                    # 次回判定へ回る (retry_not_before で参加を抑える)。
                    # ただし判定自体が失敗し続ける場合の忙回転防止に
                    # 短く待つ
                    try:
                        await asyncio.wait_for(
                            bot._state_event().wait(),
                            timeout=delay if humans is None else 1)
                    except TimeoutError:
                        pass

        @client.event
        async def on_voice_state_update(member, before, after) -> None:
            if bot.cfg.mode != "hybrid":
                return
            target = int(bot.cfg.voice_channel_id)
            channel_ids = {
                getattr(before.channel, "id", None),
                getattr(after.channel, "id", None),
            }
            if target in channel_ids:
                before_channel = before.channel
                after_channel = after.channel
                if getattr(before_channel, "id", None) == target \
                        and getattr(after_channel, "id", None) != target:
                    bot_id = client.user.id \
                        if client.user is not None else None
                    bot.note_voice_state_members(
                        getattr(before_channel, "members", []), bot_id)
                bot.notify_voice_state_change()

        @client.event
        async def on_ready() -> None:
            emit("quiet",
                "[voice-bot] ログインしました"
                + (f": {client.user}" if bot.cfg.debug_log_content else ""),
                flush=True,
            )
            if bot.tasks_started:
                return
            bot.tasks_started = True
            if bot.cfg.mode == "hybrid":
                bot._tasks.append(asyncio.create_task(supervise_hybrid()))
            else:
                bot._tasks.append(asyncio.create_task(supervise()))
            bot._tasks.append(asyncio.create_task(bot.poll_loop()))
            bot._tasks.append(asyncio.create_task(bot.process_loop(client)))
            # hybridの返答ポーリングはVC参加時にstart_reply_tasksで開始する

        stop = asyncio.Event()
        for sig in (signal.SIGTERM, signal.SIGINT):
            self.loop.add_signal_handler(sig, stop.set)

        async def shutdown() -> None:
            for task in bot._tasks:
                task.cancel()
            if bot._tasks:
                await asyncio.gather(*bot._tasks, return_exceptions=True)
                bot._tasks.clear()
            if bot.cfg.mode == "hybrid" and (
                bot._hybrid_joined or bot.vc is not None
                or bot._reconnect_guard.session_open
            ):
                await leave_hybrid(post_left=True)
            else:
                await bot.stop_reply_tasks()
                await disconnect_vc()
            # left送信をWSで送れるよう、退出処理の後に止める
            await bot._stop_ws_client()
            await bot.bridge.close()
            if bot.tts_engine is not None and hasattr(bot.tts_engine, "close"):
                await asyncio.to_thread(bot.tts_engine.close)
                bot.tts_engine = None

        async def wait_stop() -> None:
            await stop.wait()
            emit("quiet", "[voice-bot] 終了シグナルを受けました。退出します", flush=True)
            try:
                await asyncio.wait_for(shutdown(), timeout=30)
            except TimeoutError:
                emit("quiet", "[voice-bot] 終了処理がタイムアウトしました", flush=True)
            await client.close()

        stop_task = asyncio.create_task(wait_stop())
        try:
            await client.start(self.cfg.token)
        finally:
            stop_task.cancel()
            await bot._stop_ws_client()
            if bot.tts_engine is not None and hasattr(bot.tts_engine, "close"):
                await asyncio.to_thread(bot.tts_engine.close)
                bot.tts_engine = None
            await bot.bridge.close()
        emit("quiet",
            f"[voice-bot] 終了しました (DAVE復号失敗 合計 {dave_patch.fail_count} 回)",
            flush=True,
        )
        return bot._fatal_code or 0


def main() -> int:
    cfg = Config()
    # 子プロセス (ffmpeg / TTS worker) へ秘密を継承させない。
    # 必要な値は cfg / bridge が保持している
    for secret in ("DISCORD_BOT_TOKEN", "SUPERVISOR_TOKEN", "WS_TOKEN"):
        os.environ.pop(secret, None)
    if set(cfg.allowed_user_ids) == set(ALLOWED_FAIL_CLOSED):
        emit("quiet",
            "[voice-bot] エラー: allowed_user_ids に有効なユーザーIDが"
            "ありません。全員許可にはせず、全員の発話を無視します"
            " (fail-close)。ID (数値) を確認してください",
            flush=True,
        )
    elif cfg.allowed_user_ids:
        emit("normal",
            f"[voice-bot] 発話者許可リスト有効 ({len(cfg.allowed_user_ids)}人。"
            "他Bot・許可外の発話は無視します)",
            flush=True,
        )
    else:
        emit("quiet",
            "[voice-bot] 警告: allowed_user_ids 未設定のため、VCに入れる"
            "全員 (他Bot除く) の発話を処理します",
            flush=True,
        )
    if cfg.mode not in ("conversation", "hybrid"):
        emit("normal", f"[voice-bot] MODE={cfg.mode} は未対応です (conversation|hybrid)")
        return 2
    if cfg.mode == "hybrid" and not cfg.supervisor_token:
        emit("quiet",
            "[voice-bot] 警告: SUPERVISOR_TOKEN が未設定です。"
            "config.yaml の homeassistant_api: true とアドオン再ビルドを確認してください"
            " (voice_bridgeへ接続できませんが常駐は続けます)"
        )
    missing = []
    if not cfg.token:
        missing.append("DISCORD_BOT_TOKEN")
    if not cfg.voice_channel_id:
        missing.append("VOICE_CHANNEL_ID")
    if missing:
        emit("quiet",
            "[voice-bot] 環境変数が未設定です: "
            + ", ".join(missing)
            + "\nアドオンの設定タブで入力して再起動してください"
            " (トークンはチャットに貼らないでください)"
        )
        return 2
    problems = dave_patch.check_patch_prerequisites()
    if problems:
        emit("quiet", "[voice-bot] 内部APIチェックに失敗しました。requirements.txt の版で入れてください:")
        for p in problems:
            emit("normal", f"  - {p}")
        return 2
    dave_patch.apply_dave_patch()
    try:
        int(cfg.voice_channel_id)
    except ValueError:
        emit("quiet", "[voice-bot] チャンネルIDが数値ではありません。設定を確認してください")
        return 2

    try:
        return asyncio.run(VoiceBot(cfg).run())
    except KeyboardInterrupt:
        emit("quiet", "[voice-bot] 中断しました")
        return 130


if __name__ == "__main__":
    sys.exit(main())
