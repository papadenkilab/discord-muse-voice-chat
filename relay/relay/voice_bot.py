"""Discord ボイス中継ボット (耳・口担当、HA不要)。

HAアドオン版 voice_bot.py の hybrid モードを中継アプリ用に切り出したもの:
- 対象VCにBot以外のメンバーがいる間だけ参加する (入退室検知。
  参加時に joined、全員退出で退出して left を記録)
- 話者ごとにVADで発話を区切る (既定Silero、無ければエネルギーVAD)
- 発話音声 (16kHzモノラル、ffmpegがあればopus 24kbpsに圧縮、
  無ければwav) をストアへ登録し、ワーカーが
  voice_bridge互換API経由で取得して文字起こし・返答合成する
- 返答音声 (opus/wav) をストアから取得してVCで再生する。
  再生は audio_decode で自前デコードするため ffmpeg 不要
  (想定外形式のみ、ffmpeg があればフォールバック再生)
- 再生中も録音・VADを続け、割り込み発話を検知したら再生を止めて
  その発話を処理する (barge_in_enabled=false で半二重)
- Discordテキストチャンネルへの投稿はしない
"""

from __future__ import annotations

import asyncio
import inspect
import io
import logging
import os
import shutil
import subprocess
import signal
import sys
import tempfile
import threading
import time
import uuid
import wave
from pathlib import Path

from . import dave_patch
from .loglevel import emit
from .audio_decode import AudioDecodeError, decode_reply_to_pcm
from .config import RelayConfig
from .local_bridge import LocalBridge
from .storage import StorageError
from .vad import BYTES_PER_SECOND, BargeInDetector, UtteranceSegmenter

log = logging.getLogger("voice-relay")

# 常駐で無制限に増やさないための上限
MAX_QUEUED_UTTERANCES = 20
MAX_QUEUED_REPLIES = 20
MAX_TRACKED_IDS = 1000
MAX_TRACKED_USERS = 64
# この秒数パケットが来ていない話者は追跡を掃除する (上限到達時に
# 新規話者を無言で無視し続けないため。追い出しは LRU でも行う)
SPEAKER_IDLE_SECONDS = 600.0
RETRY_ATTEMPTS = 4
# 返答ダウンロード自体の再試行回数 (_with_retry の内側とは別に、
# 失敗したらカーソルを戻して再取得する回数)。永久に取れない
# 返答 (期限切れ削除済み等) で無限ループしないための上限。
MAX_REPLY_DOWNLOAD_ATTEMPTS = 3
PLAYBACK_TIMEOUT_SECONDS = 300.0
# 返答タスクの cancel 完了待ち上限。cancel を無視するタスクが
# いても停止・再起動が無期限に止まらないようにする。
CANCEL_WAIT_TIMEOUT_SECONDS = 5.0


# ffmpeg 子プロセスへ渡してよい環境変数だけ (Botトークン等の秘密を
# 環境変数経由で継承させない)。
_FFMPEG_ENV_KEYS = ("PATH", "PATHEXT", "SystemRoot", "WINDIR",
                    "TEMP", "TMP", "LANG", "LC_ALL")


def _ffmpeg_env(environ=None) -> dict:
    source = os.environ if environ is None else environ
    return {k: source[k] for k in _FFMPEG_ENV_KEYS if k in source}


# 発話opus圧縮のビットレート。16kHzモノラルwav (約32KB/秒) が
# 約3KB/秒になり、Tailscale等の細い経路でダウンロードが約1/10になる。
# 文字起こし用途では24kbpsで十分 (返答側は32kbps)。
UTTERANCE_OPUS_BITRATE = "24k"


def encode_utterance_opus(wav_bytes: bytes,
                          ffmpeg_bin: str | None = None) -> bytes | None:
    """16kHzモノラルwavをopus (Ogg, 24kbps) に圧縮する。

    ffmpegが無い/失敗/圧縮しても小さくならない場合はNoneを返し、
    呼び出し側がwavのまま登録する。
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
            env=_ffmpeg_env(),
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


def display_name_of(user) -> str:
    """表示名の出所を統一する (joined の names と発話の name で揃える)。

    display_name (サーバーニックネーム含む) → global_name → name →
    str(user)。以前は joined が display_name、発話が str(user)
    (ユーザー名) で、同じ人でも名前が食い違っていた (HAアドオン版
    と同じ優先順・同じ30文字上限)。許可判定は表示名ではなく
    ユーザーID方式が推奨 (同名・改名で崩れない)。
    """
    for attr in ("display_name", "global_name", "name"):
        value = str(getattr(user, attr, "") or "").strip()
        if value:
            return value[:30]
    return str(user).strip()[:30]


def _remember(tracked: dict, value: str) -> None:
    """順序付き集合 (dict) に上限付きで記録する。"""
    tracked[value] = None
    while len(tracked) > MAX_TRACKED_IDS:
        tracked.pop(next(iter(tracked)))


class VoiceBot:
    def __init__(self, cfg: RelayConfig, bridge: LocalBridge) -> None:
        self.cfg = cfg
        self.bridge = bridge
        self.vc = None
        self.segmenters: dict[int, UtteranceSegmenter] = {}
        self.barge_detectors: dict[int, BargeInDetector] = {}
        self._silero_failed = False
        if cfg.vad_engine == "silero":
            try:
                from . import silero_vad

                silero_vad.load_silero_vad()  # 起動時に読めるか確認だけする
                emit("normal", f"[relay] VAD: Silero (無音確定 {cfg.vad_silence}秒)",
                      flush=True)
            except Exception as e:  # noqa: BLE001 - VADで常駐を落とさない
                self._silero_failed = True
                emit("quiet",
                    f"[relay] 警告: Silero VADを読み込めませんでした: {e!r}。"
                    "エネルギーVADで続行します "
                    "(sherpa-onnx を入れると Silero が有効になります)",
                    flush=True,
                )
        else:
            emit("normal", f"[relay] VAD: エネルギー (無音確定 {cfg.vad_silence}秒)",
                  flush=True)
        self._audio_lock = threading.Lock()
        # names は LRU 順 (直近に話した順)。_last_seen と合わせて
        # 上限到達時は古い話者を追い出す。
        self.names: dict[int, str] = {}
        self._last_seen: dict[int, float] = {}
        self.queue: asyncio.Queue = asyncio.Queue(
            maxsize=MAX_QUEUED_UTTERANCES)
        self.playing = False
        self._playback_started_at: float | None = None
        self._barge_triggered = False
        self._current_reply: dict | None = None
        # 上限付き順序集合 (常駐中のメモリリーク防止)
        self._discarded_reply_ids: dict[str, None] = {}
        self._discarded_in_reply_to: dict[str, None] = {}
        self.loop: asyncio.AbstractEventLoop | None = None
        self.tasks_started = False
        self.bot_user_id: int | None = None
        self._listening = False
        self.processed_reply_ids: dict[str, None] = {}
        # キュー投入済みだがダウンロード未完了の返答ID。processed
        # はダウンロード成功後にだけ付ける (投入時点で付けると
        # 取得失敗・再起動で返答が無言で消えていた)。
        self._queued_reply_ids: dict[str, None] = {}
        self._reply_download_attempts: dict[str, int] = {}
        # カーソル巻き戻し世代。ポーリング取得中に巻き戻したら
        # その取得結果でカーソルを上書きしないための印。
        self._cursor_epoch = 0
        self._allowed_ids = cfg.allowed_user_id_set
        self.reply_queue: asyncio.Queue = asyncio.Queue(
            maxsize=MAX_QUEUED_REPLIES)
        self.last_reply_id = None  # None=未取得 (初回で最新IDだけ拾う)
        # 返答セッション世代。全員退出 (意図的退出) で進め、旧世代の
        # ポーリング/ダウンロード/再生タスクがキャンセル待ち上限を
        # 超えて生き残っても、その結果を新セッションへ投入・再生
        # させない
        self._reply_generation = 0
        self._reply_task_generation: int | None = None
        # 割り込み時点で存在した返答IDの上限。これ以下の未取得返答
        # も再生しない
        self._discard_watermark: int | None = None
        # 現セッションで登録した発話ID。退出/割り込み時に破棄対象へ
        # 移し、遅れて届く旧発話への回答を再入室後に再生しない
        self._session_utterance_ids: dict[str, None] = {}
        # 観測した返答IDの最大値 (退出後の初回取得でID巻き戻りを検知)
        self._reply_id_high_water: int | None = None
        # カーソル再取得完了の通知 (joined送信前に待つ)
        self._cursor_ready_event: asyncio.Event | None = None
        # joined送信済みでleft未送信のセッションがあるか。人が残る
        # 切断では保持し、left/joinedを送り直さずキューも捨てない
        self._session_open = False
        # 全員退出を voice state イベントで観測した印
        self._saw_empty = False
        self.voice_state_changed: asyncio.Event | None = None
        self._reply_poll_task: asyncio.Task | None = None
        self._reply_download_task: asyncio.Task | None = None
        self._reply_play_task: asyncio.Task | None = None
        # cancel 待ち上限を超えても終わらなかった旧返答タスク。
        # 参照を保持し、終わったら外す (GC任せにしない)。
        self._stale_reply_tasks: set[asyncio.Task] = set()
        # 取得済み返答 (reply, audio_bytes)。再生中に次を先読みする
        self.prepared_reply_queue: asyncio.Queue = asyncio.Queue(maxsize=2)
        self._joined = False
        self._closing = False
        # leave の直列化 (supervise と終了処理の競合で left 二重送信・
        # 二重 disconnect・終了直後の再参加を起こさない)
        self._leave_lock = asyncio.Lock()
        # opus発話がストアに拒否されたら以後はwavで登録する
        self._opus_utterance_rejected = False

    # -- 入退室判定・発話者許可 (純粋関数) --
    @staticmethod
    def is_allowed_speaker(user, allowed_ids=None, bot_id=None) -> bool:
        """発話を受け付ける相手か。他Botは常に除外する。

        allowed_ids が空/None なら人間全員、指定時はそのIDだけ。
        Bot同士のフィードバックループ防止のため bot フラグは常時除外。
        """
        if user is None or getattr(user, "bot", False):
            return False
        try:
            uid = int(getattr(user, "id"))
        except (TypeError, ValueError, AttributeError):
            return False
        if bot_id is not None and uid == int(bot_id):
            return False
        if allowed_ids:
            # set/frozenset はそのまま使う (メンバー・パケットごとに
            # 再構築しない)。リスト等で渡された場合だけ変換する。
            if isinstance(allowed_ids, (set, frozenset)):
                return uid in allowed_ids
            return uid in {int(v) for v in allowed_ids}
        return True

    @classmethod
    def count_humans(cls, members, bot_id=None, allowed_ids=None) -> int:
        return sum(
            1 for member in members or []
            if cls.is_allowed_speaker(member, allowed_ids, bot_id)
        )

    @classmethod
    def human_members(cls, members, bot_id=None,
                      allowed_ids=None) -> list[tuple[str, str]]:
        """(表示名, ユーザーID) の並び。names/user_ids を対応させる。

        表示名は重複・変更がありうるので同定は ID 側で行う。同名の
        別人がいても落とさず、ID で重複排除する。
        """
        pairs: list[tuple[str, str]] = []
        seen: set[int] = set()
        for member in members or []:
            if not cls.is_allowed_speaker(member, allowed_ids, bot_id):
                continue
            uid = int(member.id)
            if uid in seen:
                continue
            seen.add(uid)
            pairs.append((display_name_of(member), str(uid)))
        return pairs

    @classmethod
    def human_names(cls, members, bot_id=None, allowed_ids=None) -> list[str]:
        return [name for name, _uid in
                cls.human_members(members, bot_id, allowed_ids) if name]

    @staticmethod
    def join_action(human_count: int, connected: bool) -> str:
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

        全員退出→再入室が supervise の再判定より速いと退出が
        観測されずセッション継続扱いになり、未再生の前の回答が
        再生されるため、無人になった事実を印に残す。
        """
        if (self._joined or self._session_open) and self.count_humans(
                members, bot_id, self._allowed_ids) == 0:
            self._saw_empty = True

    def _make_voiced_fn(self, threshold: float):
        if self.cfg.vad_engine != "silero" or self._silero_failed:
            return None
        try:
            from . import silero_vad

            return silero_vad.load_silero_vad(threshold=threshold).feed
        except Exception as e:  # noqa: BLE001
            self._silero_failed = True
            emit("quiet", f"[relay] 警告: Silero VAD生成に失敗: {e!r}。"
                  "エネルギーVADで続行します", flush=True)
            return None

    def _segmenter(self, uid: int) -> UtteranceSegmenter:
        seg = self.segmenters.get(uid)
        if seg is None:
            seg = UtteranceSegmenter(
                silence=self.cfg.vad_silence,
                voiced_fn=self._make_voiced_fn(0.5),
            )
            self.segmenters[uid] = seg
        return seg

    def _barge_detector(self, uid: int) -> BargeInDetector:
        detector = self.barge_detectors.get(uid)
        if detector is None:
            detector = BargeInDetector(voiced_fn=self._make_voiced_fn(0.7))
            self.barge_detectors[uid] = detector
        return detector

    def _drop_speaker_locked(self, uid: int) -> None:
        """話者の追跡状態を捨てる。_audio_lock 保持前提。"""
        self.names.pop(uid, None)
        self._last_seen.pop(uid, None)
        self.segmenters.pop(uid, None)
        self.barge_detectors.pop(uid, None)

    def _track_speaker_locked(self, uid: int, name: str,
                              now: float) -> None:
        """話者を登録し、上限超過分は古い話者から追い出す。

        以前は上限到達後の新規話者を無言で無視し続けていた (退出
        まで names が掃除されないため、新しい参加者が永久に聞き
        取られない)。発話途中でない話者を優先して追い出す。
        _audio_lock 保持前提。
        """
        if uid in self.names:
            self.names.pop(uid)  # LRU の末尾へ回す
        else:
            while len(self.names) >= MAX_TRACKED_USERS:
                victim = next(
                    (u for u in self.names
                     if not (seg := self.segmenters.get(u))
                     or not seg.in_speech),
                    next(iter(self.names)),
                )
                self._drop_speaker_locked(victim)
        self.names[uid] = name
        self._last_seen[uid] = now

    def _cleanup_idle_speakers_locked(self, now: float) -> None:
        for uid, seen_at in list(self._last_seen.items()):
            if now - seen_at < SPEAKER_IDLE_SECONDS:
                continue
            seg = self.segmenters.get(uid)
            if seg is not None and seg.in_speech:
                continue
            self._drop_speaker_locked(uid)

    # -- 受信 (voice-recv のワーカースレッドから呼ばれる) --
    def on_pcm(self, user, pcm: bytes) -> None:
        # 他Bot・許可リスト外の発話は処理しない (音声経由の指示を
        # 信頼できる相手に限る。allowed_user_ids 空なら人間全員)
        if not self.is_allowed_speaker(
                user, self._allowed_ids, self.bot_user_id):
            return
        try:
            uid = int(user.id)
        except (TypeError, ValueError, AttributeError):
            return
        now = time.monotonic()
        trigger = False
        with self._audio_lock:
            self._track_speaker_locked(uid, display_name_of(user), now)
            if self.playing and not self.cfg.barge_in_enabled:
                return
            seg = self._segmenter(uid)
            if self.playing and not self._barge_triggered:
                detector = self._barge_detector(uid)
                if detector.feed(pcm, now, self._playback_started_at or now):
                    self._barge_triggered = True
                    trigger = True
            utterance = seg.feed(pcm, now)
            if utterance is not None and (
                not self.playing or self._barge_triggered
            ):
                self._enqueue(uid, utterance)
        if trigger:
            emit("normal", "[relay] 割り込み発話を検知しました。再生を停止します",
                  flush=True)
            if self.loop is not None:
                self.loop.call_soon_threadsafe(self._handle_barge_in, uid)
            else:
                self._handle_barge_in(uid)

    def _enqueue_nowait(self, uid: int, pcm: bytes,
                        name: str | None = None) -> None:
        """イベントループ側で発話キューへ入れる (上限超過は古い方を捨てる)。

        表示名はこの時点で固定する (処理前に話者が追い出されても
        名前が ID 文字列へ化けないように)。
        """
        if name is None:
            name = self.names.get(uid, "")
        item = (uid, pcm, time.monotonic(), name)
        try:
            self.queue.put_nowait(item)
        except asyncio.QueueFull:
            try:
                self.queue.get_nowait()
                self.queue.task_done()
            except asyncio.QueueEmpty:
                pass
            emit("quiet", "[relay] 発話キューが満杯のため古い発話を破棄しました",
                  flush=True)
            try:
                self.queue.put_nowait(item)
            except asyncio.QueueFull:
                pass

    def _enqueue(self, uid: int, pcm: bytes) -> None:
        if self.loop is not None:
            self.loop.call_soon_threadsafe(
                self._enqueue_nowait, uid, pcm, self.names.get(uid, ""))

    # -- 割り込み発話 --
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
            _remember(self._discarded_reply_ids, str(reply["id"]))
            self._note_reply_id_seen(reply["id"])
        if reply.get("in_reply_to") is not None:
            _remember(self._discarded_in_reply_to,
                      str(reply["in_reply_to"]))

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
        for utterance_id in list(self._session_utterance_ids):
            _remember(self._discarded_in_reply_to, utterance_id)
        self._session_utterance_ids.clear()

    def _drain_reply_queues_marking_discarded(self) -> int:
        """未再生返答を破棄済みにしてキューを空にする。件数を返す。"""
        discarded = 0
        self._mark_reply_discarded(self._current_reply)
        # ダウンロード中の返答も破棄対象にする
        for rid in list(self._queued_reply_ids):
            _remember(self._discarded_reply_ids, rid)
            _remember(self.processed_reply_ids, rid)
        while not self.reply_queue.empty():
            reply = self.reply_queue.get_nowait()
            self._mark_reply_discarded(reply)
            _remember(self.processed_reply_ids, str(reply["id"]))
            self.reply_queue.task_done()
            discarded += 1
        while not self.prepared_reply_queue.empty():
            reply, _data = self.prepared_reply_queue.get_nowait()
            self._mark_reply_discarded(reply)
            _remember(self.processed_reply_ids, str(reply["id"]))
            self.prepared_reply_queue.task_done()
            discarded += 1
        return discarded

    def discard_pending_replies(self) -> int:
        """割り込み時: 未再生の古い返答を破棄する。破棄件数を返す。

        合成/ダウンロード中・未取得の分も ID上限 (watermark) と
        発話IDで後から届く分まで破棄対象にする。割り込み発話
        自体はこの後に登録されるため対象にならない。
        """
        known_ids = [
            self._reply_id_int(self.last_reply_id),
            self._reply_id_int((self._current_reply or {}).get("id")),
        ]
        known_ids += [self._reply_id_int(rid)
                      for rid in self._queued_reply_ids]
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
        discarded = self.discard_pending_replies()
        if discarded:
            emit("normal", f"[relay] 割り込みのため未再生の返答 {discarded} 件を"
                  "破棄しました", flush=True)
        vc = self.vc
        if vc is not None:
            try:
                vc.stop()
            except Exception as e:  # noqa: BLE001
                emit("quiet", f"[relay] 再生停止エラー: {e!r}", flush=True)

    async def poll_loop(self) -> None:
        """パケットが止まった話者の発話を確定させる。"""
        while True:
            await asyncio.sleep(0.05)
            try:
                if self.playing and not self._barge_triggered:
                    continue
                now = time.monotonic()
                ready: list[tuple[int, bytes]] = []
                with self._audio_lock:
                    self._cleanup_idle_speakers_locked(now)
                    for uid, seg in list(self.segmenters.items()):
                        utterance = seg.poll(now)
                        if utterance is not None:
                            ready.append((uid, utterance))
                for uid, utterance in ready:
                    self._enqueue_nowait(uid, utterance)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - 1回の失敗で常駐を落とさない
                log.exception("発話確定ポーリングでエラー")

    @staticmethod
    async def _with_retry(label: str, factory, retryable=None):
        """一時的な失敗 (IO等) を指数バックオフで再試行する。

        factory は awaitable を返す callable。最終失敗は例外を上げる。
        retryable(例外) が False の失敗 (形式拒否等) は即座に上げる。
        """
        delay = 0.5
        for attempt in range(1, RETRY_ATTEMPTS + 1):
            try:
                return await factory()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                if attempt >= RETRY_ATTEMPTS or (
                        retryable is not None and not retryable(e)):
                    raise
                emit("quiet", f"[relay] {label}に失敗 ({e!r})。"
                      f"{delay:.1f}秒後に再試行します "
                      f"({attempt}/{RETRY_ATTEMPTS})", flush=True)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 8.0)

    # -- 発話の登録 --
    def _note_utterance_posted(self, utterance_id) -> None:
        if utterance_id is not None:
            _remember(self._session_utterance_ids, str(utterance_id))

    async def register_utterance(self, name: str, seconds: float,
                                 pcm: bytes, uid) -> None:
        """発話をopus (可能なら) で登録し、拒否されたらwavで送り直す。

        中継版は同一プロセスのストアへ直接登録するため旧統合のような
        版ずれは起きないが、opus生成物が形式検証で弾かれた場合に
        発話を失わないよう、HAアドオン版と同じフォールバックを持つ。
        wav再送の client_id は新規にする (冪等キーで弾かれないため)。
        """
        wav = self.pcm_to_wav(pcm)
        audio, filename = wav, "utterance.wav"
        if self.cfg.utterance_format in ("auto", "opus") \
                and not self._opus_utterance_rejected:
            opus = await asyncio.to_thread(encode_utterance_opus, wav)
            if opus is not None:
                audio, filename = opus, "utterance.opus"
            elif self.cfg.utterance_format == "opus":
                emit("normal", "[relay] opus圧縮できないためwavで"
                      "登録します (ffmpeg確認)", flush=True)
        client_id = uuid.uuid4().hex
        try:
            utterance_id = await self._with_retry(
                "発話登録",
                lambda: self.bridge.post_utterance(
                    name, seconds, audio, client_id=client_id,
                    user_id=str(uid), filename=filename),
                retryable=lambda e: not (
                    filename.endswith(".opus")
                    and isinstance(e, StorageError)))
        except StorageError:
            if not filename.endswith(".opus"):
                raise
            self._opus_utterance_rejected = True
            emit("quiet", "[relay] opus発話が拒否されました。wavで再送し、"
                  "以後もwavで登録します", flush=True)
            audio, filename = wav, "utterance.wav"
            client_id = uuid.uuid4().hex
            utterance_id = await self._with_retry(
                "発話登録 (wavフォールバック)",
                lambda: self.bridge.post_utterance(
                    name, seconds, audio, client_id=client_id,
                    user_id=str(uid), filename=filename))
            self._note_utterance_posted(utterance_id)
            emit("quiet", f"[relay] 発話を登録しました (id={utterance_id}, "
                  f"wav {len(audio) / 1024:.1f}KB, "
                  "opus拒否のためフォールバック)", flush=True)
            return
        self._note_utterance_posted(utterance_id)
        emit("normal", f"[relay] 発話を登録しました (id={utterance_id}, "
              f"{filename.rsplit('.', 1)[-1]} "
              f"{len(audio) / 1024:.1f}KB)", flush=True)

    async def process_loop(self) -> None:
        while True:
            uid, pcm, _ended_at, name = await self.queue.get()
            try:
                seconds = len(pcm) / BYTES_PER_SECOND
                # 話者名・ユーザーIDはログに出さない (ストアへだけ渡す)
                emit("verbose", f"[relay] {seconds:.1f}秒の発話を登録します",
                      flush=True)
                await self.register_utterance(name, seconds, pcm, uid)
            except Exception:  # noqa: BLE001 - 1発話の失敗で落とさない
                log.exception("発話登録でエラー")
            finally:
                self.queue.task_done()

    @staticmethod
    def pcm48k_stereo_to_16k_mono(pcm: bytes) -> bytes:
        """48kHz/16bit/stereo PCM を 16kHz/16bit/mono PCM に変換する。"""
        pcm = pcm[: len(pcm) - (len(pcm) % 4)]
        try:
            import audioop

            mono = audioop.tomono(pcm, 2, 0.5, 0.5)
            converted, _ = audioop.ratecv(mono, 2, 1, 48000, 16000, None)
            return converted
        except ImportError:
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
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            wf.writeframes(cls.pcm48k_stereo_to_16k_mono(pcm))
        return buf.getvalue()

    async def post_bridge_event(self, event_type: str,
                                names: list[str] | None = None,
                                user_ids: list[str] | None = None) -> None:
        label = {"joined": "参加", "left": "退出"}.get(event_type, event_type)
        try:
            payload = None
            if names or user_ids:
                payload = {"names": names or [],
                           "user_ids": user_ids or []}
            client_id = uuid.uuid4().hex
            await self._with_retry(
                f"{label}イベント登録",
                lambda: self.bridge.post_event(
                    event_type, payload, client_id=client_id))
            emit("verbose", f"[relay] {label}イベントを登録しました", flush=True)
        except Exception as e:  # noqa: BLE001
            emit("quiet", f"[relay] {label}イベント登録エラー: {e}", flush=True)

    # -- 再生 (ffmpeg不要: 自前デコード → PCMAudio) --
    def _make_audio_source(self, reply: dict, data: bytes):
        """(AudioSource, 一時ファイル or None) を返す。"""
        import discord

        try:
            pcm = decode_reply_to_pcm(reply, data)
            return discord.PCMAudio(io.BytesIO(pcm)), None
        except AudioDecodeError as e:
            ffmpeg = shutil.which("ffmpeg")
            if not ffmpeg:
                raise
            emit("normal", f"[relay] 自前デコード不可のため ffmpeg で再生します: {e}",
                  flush=True)
            suffix = Path(str(reply.get("filename") or "reply.wav")).suffix
            if suffix.lower() not in (".opus", ".ogg", ".wav", ".mp3",
                                      ".m4a", ".flac"):
                suffix = ".wav"
            fd, name = tempfile.mkstemp(suffix=suffix, prefix="voice-reply-")
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            # 環境変数の秘密 (Botトークン等) を ffmpeg へ継承させない。
            # env / before_options を受け付けない古い discord.py では
            # 制限を避けられないため、フォールバック自体を行わない。
            params = inspect.signature(
                discord.FFmpegPCMAudio.__init__).parameters
            if "env" not in params or "before_options" not in params:
                Path(name).unlink(missing_ok=True)
                raise AudioDecodeError(
                    "discord.py が ffmpeg への環境変数・プロトコル制限に"
                    "対応していないため、フォールバック再生を行いません")
            # 細工ファイル (concat/HLS等) 経由で外部URLや任意ファイルへ
            # ffmpeg がアクセスしないよう、入力プロトコルを file/pipe
            # だけに限る (HAアドオン版 FfmpegPcmReader と同一)。
            return discord.FFmpegPCMAudio(
                name, executable=ffmpeg, env=_ffmpeg_env(),
                before_options="-protocol_whitelist file,pipe"), Path(name)

    async def play_reply(self, reply: dict, data: bytes) -> None:
        if self.vc is None or not self.vc.is_connected():
            emit("quiet", "[relay] VC未接続のため再生を省略します", flush=True)
            return
        source, tmp_path = await asyncio.to_thread(
            self._make_audio_source, reply, data)
        done = asyncio.Event()
        loop = asyncio.get_running_loop()
        self.playing = True
        self._playback_started_at = time.monotonic()
        self._barge_triggered = False
        with self._audio_lock:
            for detector in self.barge_detectors.values():
                detector.reset()
        try:
            self.vc.play(
                source,
                after=lambda err: loop.call_soon_threadsafe(done.set),
            )
            try:
                await asyncio.wait_for(
                    done.wait(), timeout=PLAYBACK_TIMEOUT_SECONDS)
            except TimeoutError:
                emit("quiet", "[relay] 再生がタイムアウトしたため停止します",
                      flush=True)
                try:
                    self.vc.stop()
                except Exception:  # noqa: BLE001
                    pass
        finally:
            barged = self._barge_triggered
            self.playing = False
            self._playback_started_at = None
            self._barge_triggered = False
            with self._audio_lock:
                for detector in self.barge_detectors.values():
                    detector.reset()
                if not barged:
                    for seg in self.segmenters.values():
                        seg.reset()
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)

    def _forget_processed_replies(self) -> None:
        """処理済み/破棄済み返答IDの記憶を捨てる。

        ストア側IDが巻き戻る (再作成等) と同じIDが別返答に再発行
        されるため、古い記憶が残っていると新しい返答を処理済み・
        破棄済みとして無言で飛ばしてしまう。
        """
        self.processed_reply_ids.clear()
        self._queued_reply_ids.clear()
        self._reply_download_attempts.clear()
        self._discarded_reply_ids.clear()
        self._discarded_in_reply_to.clear()
        self._session_utterance_ids.clear()
        self._discard_watermark = None

    def _rewind_cursor_below(self, reply_ids) -> None:
        """カーソルを reply_ids の最小値の手前へ戻し、再取得させる。

        ダウンロード失敗・タスク再作成で未処理のまま落ちた返答を
        次回ポーリングで拾い直すため。世代を進めて、取得中の
        ポーリング結果がカーソルを上書きしないようにする。
        """
        numeric = []
        for rid in reply_ids:
            try:
                numeric.append(int(rid))
            except (TypeError, ValueError):
                continue
        if not numeric or self.last_reply_id is None:
            return
        target = min(numeric) - 1
        if target < int(self.last_reply_id):
            self.last_reply_id = target
            self._cursor_epoch += 1

    def _handle_reply_id_rewind(self, latest) -> bool:
        """latest がカーソルより小さければ巻き戻りとして追従する。"""
        if latest is None or self.last_reply_id is None:
            return False
        try:
            if int(latest) >= int(self.last_reply_id):
                return False
        except (TypeError, ValueError):
            return False
        emit("verbose", "[relay] 返答IDの巻き戻りを検知。"
              f"{self.last_reply_id} -> {latest}", flush=True)
        self.last_reply_id = latest
        self._cursor_epoch += 1
        self._forget_processed_replies()
        return True

    # -- 返答の受信 (参加中のみ) --
    async def reply_poll_loop(self, generation: int | None = None) -> None:
        """返答をロングポーリングで待ち、新着を再生キューへ入れる。

        全員退出で世代が進んだら、取得中だったロングポーリングの
        結果は新セッションへ投入せず旧タスクとして終了する
        (キャンセルが効かず生き残った場合の再再生防止)。
        """
        if generation is None:
            generation = self._reply_generation
        while True:
            if self._is_stale_generation(generation):
                return
            started = time.monotonic()
            epoch = self._cursor_epoch
            after = self.last_reply_id
            try:
                wait = None if after is None else 25
                replies, latest = await self.bridge.fetch_replies(
                    after=after, wait=wait)
                if self._is_stale_generation(generation):
                    return
                if epoch != self._cursor_epoch:
                    # 取得中にカーソルが巻き戻された。古い取得結果
                    # で上書きせず、戻したカーソルで取り直す。
                    continue
                if after is None:
                    latest_int = self._reply_id_int(latest)
                    if latest_int is not None \
                            and self._reply_id_high_water is not None \
                            and latest_int < self._reply_id_high_water:
                        # 不在中にストアが作り直されIDが巻き戻った
                        emit("verbose", "[relay] 返答IDの巻き戻りを検知。"
                              f"{self._reply_id_high_water} -> {latest}",
                              flush=True)
                        self._forget_processed_replies()
                    self.last_reply_id = latest if latest is not None else 0
                    self._reply_id_high_water = self._reply_id_int(
                        self.last_reply_id)
                    if self._cursor_ready_event is not None:
                        self._cursor_ready_event.set()
                    emit("verbose", f"[relay] 返答待ち開始 (最新reply id="
                          f"{self.last_reply_id})", flush=True)
                else:
                    # ストア側IDが巻き戻っていたら追従する (取りこぼし
                    # 防止)。replies の有無によらず判定する。
                    if self._handle_reply_id_rewind(latest):
                        self._reply_id_high_water = self._reply_id_int(
                            latest)
                        replies = []
                    self._note_reply_id_seen(latest)
                    queued_up_to = after
                    for reply in sorted(
                            replies, key=lambda r: str(r["id"]).zfill(20)):
                        rid = str(reply["id"])
                        self._note_reply_id_seen(reply["id"])
                        if rid in self.processed_reply_ids \
                                or rid in self._queued_reply_ids:
                            queued_up_to = rid
                            continue
                        if self._is_discarded_reply(reply):
                            _remember(self.processed_reply_ids, rid)
                            queued_up_to = rid
                            continue
                        reply["_generation"] = generation
                        try:
                            self.reply_queue.put_nowait(reply)
                        except asyncio.QueueFull:
                            # 満杯時は処理済みにせず、次回ポーリングで
                            # 再取得する (last_reply_id を進めない)。
                            # 退出時は世代とカーソルがリセットされる
                            # ため再入室後に再生することはない
                            emit("verbose", "[relay] 返答キューが満杯のため"
                                  "取得を一時停止します", flush=True)
                            await asyncio.sleep(1.0)
                            break
                        # processed はダウンロード成功後に付ける。
                        # ここでは投入済みとして二重投入だけ防ぐ。
                        _remember(self._queued_reply_ids, rid)
                        queued_up_to = rid
                    else:
                        if latest is not None:
                            queued_up_to = latest
                    if self._is_stale_generation(generation):
                        return
                    self.last_reply_id = queued_up_to
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - 再試行し続ける
                if self._is_stale_generation(generation):
                    return
                now = time.monotonic()
                if now - getattr(self, "_last_poll_error_log", 0) >= 60:
                    self._last_poll_error_log = now
                    emit("quiet", f"[relay] 返答ポーリングエラー: {e}", flush=True)
                await asyncio.sleep(0.3)
                continue
            if time.monotonic() - started < 1.0:
                await asyncio.sleep(0.3)

    def _reply_tasks_alive(self) -> bool:
        tasks = (self._reply_poll_task, self._reply_download_task,
                 self._reply_play_task)
        return all(t is not None and not t.done() for t in tasks)

    async def _cancel_reply_tasks(self) -> list:
        """既存の返答タスクを cancel し、完了を上限付きで待って返す。

        cancel を無視するタスク (shield / 同期処理で詰まった等) が
        いても停止・再起動が無期限に止まらないよう、待ちは
        CANCEL_WAIT_TIMEOUT_SECONDS まで。残ったタスクは再度 cancel
        して参照を保持し、警告を出す (新旧競合の可能性は残るが、
        無期限停止よりはまし、という判断)。
        """
        tasks = [
            t for t in (self._reply_poll_task, self._reply_download_task,
                        self._reply_play_task)
            if t is not None and not t.done()
        ]
        self._reply_poll_task = None
        self._reply_download_task = None
        self._reply_play_task = None
        for task in tasks:
            task.cancel()
        if tasks:
            # wait_for(gather) はタイムアウト時に子へ再度cancelが
            # 飛び、cancelを捕まえて継続するタスクの扱いが不安定。
            # asyncio.wait なら上限で待つのをやめるだけ。
            done, pending = await asyncio.wait(
                tasks, timeout=CANCEL_WAIT_TIMEOUT_SECONDS)
            for task in done:
                if not task.cancelled():
                    task.exception()  # 例外を回収 (警告防止)
            if pending:
                for task in pending:
                    task.cancel()
                    self._stale_reply_tasks.add(task)
                    task.add_done_callback(
                        self._stale_reply_tasks.discard)
                emit("quiet", f"[relay] 警告: 返答タスク {len(pending)} 件が"
                      f"cancel後{CANCEL_WAIT_TIMEOUT_SECONDS:.0f}秒で"
                      "終わりませんでした。再度cancelして続行します",
                      flush=True)
        return tasks

    def _drain_reply_queues(self) -> list[str]:
        """キューを空にし、未再生だった返答IDを返す。"""
        drained: list[str] = []
        while not self.reply_queue.empty():
            reply = self.reply_queue.get_nowait()
            drained.append(str(reply["id"]))
            self.reply_queue.task_done()
        while not self.prepared_reply_queue.empty():
            reply, _data = self.prepared_reply_queue.get_nowait()
            drained.append(str(reply["id"]))
            # ダウンロード済みでも未再生なら再取得対象に戻す
            self.processed_reply_ids.pop(str(reply["id"]), None)
            self.prepared_reply_queue.task_done()
        return drained

    async def start_reply_tasks(self, *, reset_cursor: bool = True) -> None:
        """返答タスクを開始する。

        reset_cursor=False は参加中/切断復旧用でカーソルとキューを
        保持する。reset_cursor=True (新規参加) はタスクが生きて
        いても必ず破棄+リセットを適用する (退出検知が遅れて旧
        タスクが残ったまま再入室した場合に前の回答を再生しない)。
        """
        if self._reply_tasks_alive() and not reset_cursor \
                and not self._is_stale_generation(
                    self._reply_task_generation):
            return
        if self._reply_tasks_alive():
            await self.stop_reply_tasks()
        # 一部だけ死んでいたら残りを止めて全て作り直す (無言停止防止)。
        # cancel の完了を待ってから作り直す: 待たないと旧タスクが
        # 空にしたキューへ後から投入したり、消した処理済み記憶へ
        # 書き戻したりして、新旧が競合する。上限を超えて生き残った
        # 旧タスクは世代ガードで無効化される。
        await self._cancel_reply_tasks()
        if reset_cursor:
            self._reply_generation += 1
            self._discard_session_utterances()
            self._drain_reply_queues_marking_discarded()
            self._queued_reply_ids.clear()
            self._current_reply = None
            self.last_reply_id = None
            self._cursor_epoch += 1
            # processed/破棄済み記憶は捨てない (カーソルが何らかの
            # 理由で戻っても再生済み・破棄済みを再再生しないため)。
            # ID巻き戻り時のみ _forget_processed_replies で捨てる
        else:
            drained = self._drain_reply_queues()
            # 未処理のまま落ちた分 (キュー内 + ダウンロード中) は
            # カーソルを戻して再取得する。processed は付いていない。
            pending = drained + list(self._queued_reply_ids)
            self._queued_reply_ids.clear()
            self._rewind_cursor_below(pending)
        if self.last_reply_id is None:
            self._cursor_ready_event = asyncio.Event()
        else:
            self._cursor_ready_event = None
        generation = self._reply_generation
        self._reply_task_generation = generation
        self._reply_poll_task = asyncio.create_task(
            self.reply_poll_loop(generation))
        self._reply_download_task = asyncio.create_task(
            self.reply_download_loop(generation))
        self._reply_play_task = asyncio.create_task(
            self.reply_play_loop(generation))

    async def wait_reply_cursor_ready(self, timeout: float = 3.0) -> None:
        """初回カーソル取得を待つ (joined送信前用)。

        待たないと挨拶がカーソル取得前に投稿された場合に読み
        飛ばされる。取得できない場合は上限で諦めて joined を送る。
        """
        event = self._cursor_ready_event
        if event is None or event.is_set():
            return
        try:
            await asyncio.wait_for(event.wait(), timeout=timeout)
        except TimeoutError:
            emit("verbose", "[relay] 返答カーソルの初回取得が"
                  f"{timeout:.0f}秒以内に終わらなかったため、"
                  "参加イベントを先に送ります", flush=True)

    async def ensure_reply_tasks(self) -> None:
        """参加中に返答タスクが死んでいたらカーソル保持で再起動する。"""
        if self._joined and not self._reply_tasks_alive():
            emit("quiet", "[relay] 返答タスクの停止を検知。再起動します", flush=True)
            await self.start_reply_tasks(reset_cursor=False)

    async def stop_reply_tasks(self) -> None:
        """意図的退出/終了: 未再生返答を破棄してタスクを止める。

        先に世代を進めて未再生分 (キュー・prepared・ダウンロード中)
        と現セッション発話への遅延回答を破棄対象にし、カーソルを
        リセットする。人が残っている切断では呼ばないこと
        (キューとカーソルを保持して再参加後に続きを再生する)。
        """
        self._reply_generation += 1
        self._discard_session_utterances()
        self._drain_reply_queues_marking_discarded()
        self._queued_reply_ids.clear()
        self._current_reply = None
        self.last_reply_id = None
        self._cursor_epoch += 1
        self._reply_task_generation = None
        await self._cancel_reply_tasks()
        # キャンセル待ちの間に旧タスクが投入した分も破棄する
        self._drain_reply_queues_marking_discarded()
        self._queued_reply_ids.clear()

    async def reply_download_loop(
            self, generation: int | None = None) -> None:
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
                        # 新セッションの返答を旧タスクが掴んだら戻す
                        try:
                            self.reply_queue.put_nowait(reply)
                        except asyncio.QueueFull:
                            await self.reply_queue.put(reply)
                        requeued = True
                    else:
                        _remember(self.processed_reply_ids, rid)
                    return
                if self._is_discarded_reply(reply):
                    _remember(self.processed_reply_ids, rid)
                    continue
                # 取得失敗で返答を消さないよう再試行する
                data = await self._with_retry(
                    "返答音声の取得",
                    lambda: self.bridge.download_reply(reply["id"]))
                if self._is_stale_generation(generation) \
                        or self._is_discarded_reply(reply):
                    _remember(self.processed_reply_ids, rid)
                    if self._is_stale_generation(generation):
                        return
                    continue
                await self.prepared_reply_queue.put((reply, data))
                # ダウンロード成功 (再生キュー投入) 後に初めて
                # processed にする。失敗時は下でカーソルを戻す。
                _remember(self.processed_reply_ids, rid)
                self._reply_download_attempts.pop(rid, None)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                if self._is_stale_generation(generation):
                    # 旧セッションの失敗でカーソルを戻して新セッションの
                    # 返答を再取得させない
                    return
                attempts = self._reply_download_attempts.get(rid, 0) + 1
                if attempts >= MAX_REPLY_DOWNLOAD_ATTEMPTS:
                    emit("quiet", f"[relay] 返答音声の取得エラー: {e}。"
                          f"{attempts}回失敗したためこの返答は"
                          "諦めます", flush=True)
                    _remember(self.processed_reply_ids, rid)
                    self._reply_download_attempts.pop(rid, None)
                else:
                    self._reply_download_attempts[rid] = attempts
                    while len(self._reply_download_attempts) \
                            > MAX_TRACKED_IDS:
                        self._reply_download_attempts.pop(
                            next(iter(self._reply_download_attempts)))
                    emit("quiet", f"[relay] 返答音声の取得エラー: {e}。"
                          "再取得します", flush=True)
                    self._rewind_cursor_below([rid])
            finally:
                if not requeued:
                    self._queued_reply_ids.pop(rid, None)
                    self.reply_queue.task_done()

    async def reply_play_loop(self, generation: int | None = None) -> None:
        if generation is None:
            generation = self._reply_generation
        while True:
            reply, data = await self.prepared_reply_queue.get()
            requeued = False
            try:
                if self._is_stale_generation(generation):
                    if not self._is_stale_generation(
                            reply.get("_generation")):
                        try:
                            self.prepared_reply_queue.put_nowait(
                                (reply, data))
                        except asyncio.QueueFull:
                            await self.prepared_reply_queue.put(
                                (reply, data))
                        requeued = True
                    return
                if self._is_discarded_reply(reply):
                    continue
                # 切断からの再参加待ちの間は再生せず保持する
                # (未接続のまま渡すと返答が捨てられる)。全員退出で
                # 世代が進んだら保持せず破棄して終了する
                while self.vc is None or not self.vc.is_connected():
                    if self._is_stale_generation(generation):
                        return
                    await asyncio.sleep(0.5)
                if self._is_stale_generation(generation):
                    return
                if self._is_discarded_reply(reply):
                    continue
                self._current_reply = reply
                # 返答本文はログに出さない (個人情報・会話内容のため)
                emit("normal", f"[relay] 返答を再生します (id={reply['id']})",
                      flush=True)
                await self.play_reply(reply, data)
            except asyncio.CancelledError:
                raise
            except AudioDecodeError as e:
                emit("normal", f"[relay] 返答を再生できません: {e}", flush=True)
            except Exception as e:  # noqa: BLE001
                emit("quiet", f"[relay] 返答音声の再生エラー: {e}", flush=True)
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
        intents = discord.Intents.default()
        intents.voice_states = True
        client = discord.Client(intents=intents)
        bot = self

        def make_sink():
            class Sink(voice_recv.AudioSink):
                def wants_opus(self) -> bool:
                    return False

                def write(self, user, data) -> None:
                    try:
                        bot.on_pcm(user, data.pcm)
                    except Exception:  # noqa: BLE001 - 受信を止めない
                        log.exception("音声受信処理でエラー")

                def cleanup(self) -> None:
                    pass

            return Sink()

        async def leave(post_left: bool = True) -> None:
            # supervise と wait_stop が同時に呼んでも直列化する。
            # 先行した退出で _joined/vc が畳まれていれば、後続は
            # left を再送せず何もしない (冪等)。
            async with bot._leave_lock:
                was_joined = bot._joined or bot.vc is not None \
                    or bot._session_open
                await bot.stop_reply_tasks()
                vc = bot.vc
                bot.vc = None
                bot._joined = False
                bot._session_open = False
                bot._saw_empty = False
                bot._listening = False
                bot.playing = False
                bot._playback_started_at = None
                bot._barge_triggered = False
                bot._current_reply = None
                with bot._audio_lock:
                    bot.segmenters.clear()
                    bot.barge_detectors.clear()
                    bot.names.clear()
                    bot._last_seen.clear()
                while not bot.queue.empty():
                    bot.queue.get_nowait()
                    bot.queue.task_done()
                if vc is not None:
                    try:
                        await vc.disconnect()
                    except Exception as e:  # noqa: BLE001
                        emit("quiet", f"[relay] VC退出エラー: {e!r}", flush=True)
                if post_left and was_joined:
                    await bot.post_bridge_event("left")

        async def disconnect_vc() -> None:
            vc = bot.vc
            bot.vc = None
            bot._joined = False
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

        async def supervise() -> None:
            """対象VCに人がいる間だけ参加する。5秒間隔でも再判定する。

            人が残っている切断では left/joined を送り直さず、
            セッションと返答キュー・カーソルを保持して再参加する
            (挨拶の繰り返しと未再生返答の破棄を防ぐ)。全員退出は
            意図的退出として未再生返答を破棄する。
            """
            channel_id = int(bot.cfg.voice_channel_id)
            backoff = 5
            announced_waiting = False
            while not bot._closing:
                try:
                    event = bot._state_event()
                    event.clear()
                    channel = client.get_channel(
                        channel_id) or await client.fetch_channel(channel_id)
                    if not isinstance(channel, discord.VoiceChannel):
                        # 種別違いで無言停止しない。設定修正やキャッシュ
                        # 回復に備えて間隔を空けて再判定し続ける
                        emit("quiet", "[relay] 設定されたチャンネルは"
                              "ボイスチャンネルではありません。"
                              "設定を確認してください。"
                              f"{backoff}秒後に再判定します", flush=True)
                        await asyncio.sleep(backoff)
                        backoff = min(backoff * 2, 60)
                        continue
                    bot_id = client.user.id if client.user is not None else None
                    bot.bot_user_id = bot_id
                    allowed = bot._allowed_ids
                    # 許可リスト指定時は許可された人がいる間だけ参加する
                    humans = bot.count_humans(
                        channel.members, bot_id, allowed)
                    connected = bot.vc is not None and bot.vc.is_connected()
                    if bot._joined and connected and not bot._listening:
                        # connect 成功後に listen が失敗した等、
                        # 「接続済みだが聞いていない」状態から復旧する
                        emit("quiet", "[relay] 接続済みですが受信が始まって"
                              "いないため再参加します", flush=True)
                        await leave(post_left=True)
                        connected = False
                    if (bot._joined or bot._session_open) \
                            and not connected and humans == 0:
                        emit("quiet", "[relay] VC切断中に全員退出したため待機に戻ります",
                              flush=True)
                        await leave(post_left=True)
                        connected = False
                    if bot._saw_empty and connected and humans > 0 \
                            and bot._joined:
                        # 全員退出→再入室が再判定より速かった。退出と
                        # して未再生返答を破棄し、次周期で新規参加する
                        emit("quiet", "[relay] 全員退出後の再入室を検知したため、"
                              "退出してから参加し直します", flush=True)
                        bot._saw_empty = False
                        await leave(post_left=True)
                        announced_waiting = False
                        continue
                    if humans == 0:
                        bot._saw_empty = False
                    if bot._joined and not connected and humans > 0:
                        # 予期しない切断: left/joined は送らず、返答
                        # タスクとカーソル・キューを保持して再参加する
                        emit("quiet", "[relay] VCから切断されました。"
                              "left/joinedは送らず再参加します",
                              flush=True)
                        await disconnect_vc()
                        with bot._audio_lock:
                            bot.segmenters.clear()
                            bot.barge_detectors.clear()
                        connected = False
                    if bot._closing:
                        return
                    action = bot.join_action(humans, connected)
                    if action == "join":
                        session_open = bot._session_open
                        # 再接続は supervisor が一元管理する
                        # (ライブラリ自動再接続と競合させない)
                        vc = await channel.connect(
                            cls=voice_recv.VoiceRecvClient, self_deaf=False,
                            reconnect=False)
                        if bot._closing:
                            # 終了処理と競合して接続してしまった分を畳む
                            try:
                                await vc.disconnect()
                            except Exception:  # noqa: BLE001
                                pass
                            return
                        bot.vc = vc
                        try:
                            vc.listen(make_sink())
                        except Exception:
                            # listen 失敗時は接続を畳んで再試行に回す
                            # (接続済みのまま wait 判定で詰まらせない)
                            bot.vc = None
                            bot._listening = False
                            try:
                                await vc.disconnect()
                            except Exception:  # noqa: BLE001
                                pass
                            raise
                        bot._listening = True
                        bot._joined = True
                        announced_waiting = False
                        backoff = 5
                        # チャンネル名・参加者名はログに出さない (人数のみ)
                        emit("quiet", f"[relay] メンバー {humans} 人を検知して"
                              "参加しました。話しかけてください", flush=True)
                        # セッション継続中 (切断からの再参加) は
                        # カーソルとキューを保持し、joined も送らない
                        await bot.start_reply_tasks(
                            reset_cursor=not session_open)
                        if session_open:
                            emit("verbose", "[relay] 切断からの再参加のため"
                                  "参加イベントは送り直しません",
                                  flush=True)
                        else:
                            # 挨拶が初回カーソル取得より先に投稿されて
                            # 読み飛ばされないよう、取得完了を待つ
                            await bot.wait_reply_cursor_ready()
                            members = bot.human_members(
                                channel.members, bot_id, allowed)
                            await bot.post_bridge_event(
                                "joined",
                                [name for name, _uid in members],
                                [uid for _name, uid in members])
                            bot._session_open = True
                    elif action == "leave":
                        emit("quiet", "[relay] 全員退出したためVCから退出します",
                              flush=True)
                        await leave(post_left=True)
                    elif bot._joined:
                        await bot.ensure_reply_tasks()
                    if humans == 0 and not announced_waiting \
                            and action != "leave":
                        announced_waiting = True
                        emit("quiet", "[relay] 対象VCは無人のため待機中です "
                              "(メンバーが入ったら参加します)", flush=True)
                    try:
                        await asyncio.wait_for(event.wait(), timeout=5)
                    except TimeoutError:
                        pass
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001
                    if bot._closing:
                        return
                    emit("quiet", f"[relay] 接続エラー: {e!r}。"
                          f"{backoff}秒後に再試行します", flush=True)
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 60)

        @client.event
        async def on_voice_state_update(member, before, after) -> None:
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

        def spawn(factory, name: str) -> None:
            """常駐タスクを起動し、例外で死んだら再起動する。"""
            task = asyncio.create_task(factory(), name=name)

            def _done(done_task) -> None:
                if done_task.cancelled() or bot._closing:
                    return
                error = done_task.exception()
                emit("quiet", f"[relay] タスク {name} が終了しました "
                      f"({error!r})。5秒後に再起動します", flush=True)
                if bot.loop is not None:
                    bot.loop.call_later(5, spawn, factory, name)

            task.add_done_callback(_done)

        @client.event
        async def on_ready() -> None:
            # ログイン名はログに出さない (メタ情報のみ)
            emit("quiet", "[relay] ログインしました", flush=True)
            if client.user is not None:
                bot.bot_user_id = client.user.id
            if bot.tasks_started:
                return
            bot.tasks_started = True
            spawn(supervise, "supervise")
            spawn(bot.poll_loop, "poll")
            spawn(bot.process_loop, "process")

        stop = asyncio.Event()
        # Windows の asyncio は add_signal_handler 非対応 (Ctrl+C は
        # KeyboardInterrupt として app 側で受ける)
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                self.loop.add_signal_handler(sig, stop.set)
            except (NotImplementedError, RuntimeError):
                pass

        async def wait_stop() -> None:
            await stop.wait()
            bot._closing = True
            emit("quiet", "[relay] 終了シグナルを受けました。退出します", flush=True)
            bot.notify_voice_state_change()  # supervise の待ちを起こす
            await leave(post_left=True)
            await client.close()

        asyncio.create_task(wait_stop())
        await client.start(self.cfg.discord_bot_token)
        emit("quiet", f"[relay] 終了しました (DAVE復号失敗 合計 "
              f"{dave_patch.fail_count} 回)", flush=True)
        return 0
