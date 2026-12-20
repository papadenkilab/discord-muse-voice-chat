#!/usr/bin/env python3
"""Discord ボイスチャット試作スパイク: 参加 → テスト音声再生 → 録音 → 保存。

2026年3月から Discord 音声は DAVE (E2EE) が必須。
送信は discord.py 2.7+ が対応するが、受信 (discord-ext-voice-recv) は
DAVE 復号をしないため、下のモンキーパッチで復号してから Opus デコーダへ渡す。
パッチ本体は dave_patch.py。実機確認済みの組み合わせ
(discord.py==2.7.1 / davey==0.1.6 / discord-ext-voice-recv==0.5.2a179 / PyNaCl==1.5.0)
を前提にしている。バージョンを上げたら内部APIチェックで落ちる可能性がある。

参考: https://www.cursedshrine.com/blog/posts/discord-dave-e2ee-broke-voice-receive/
"""

from __future__ import annotations

import argparse
import array
import asyncio
import logging
import math
import os
import sys
import wave
from pathlib import Path

logging.basicConfig(
    level=logging.INFO,
    stream=sys.stderr,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
# voice_recv の DEBUG は話者・パケット詳細が大量に出るため既定で抑制する。
# 調査時だけ SPIKE_DEBUG_VOICE_RECV=1 で有効化する
_DEBUG_VOICE_RECV = os.environ.get(
    "SPIKE_DEBUG_VOICE_RECV", "").strip().lower() in ("1", "true", "yes", "on")
logging.getLogger("discord.ext.voice_recv").setLevel(
    logging.DEBUG if _DEBUG_VOICE_RECV else logging.INFO)
log = logging.getLogger("voice-spike")

import dave_patch

BASE_DIR = Path(__file__).resolve().parent
TONE_PATH = BASE_DIR / "test_tone.wav"
OUT_DIR = Path(os.environ.get("SPIKE_OUT_DIR") or BASE_DIR / "out")
def parse_allowed_user_ids(raw: str) -> tuple[set[int], bool]:
    """(許可ID集合, 不正項目があったか)。全項目不正なら空集合+True。

    設定したつもりで全項目が不正 (IDでない文字列等) の場合に
    「空=全員許可」へ倒れる fail-open を防ぐため、呼び出し側は
    True かつ空集合なら誰も録音せずエラー終了すること。
    """
    allowed: set[int] = set()
    invalid = False
    for tok in (raw or "").replace(",", " ").split():
        if tok.isdigit():
            allowed.add(int(tok))
        else:
            invalid = True
    return allowed, invalid


ALLOWED_USER_IDS, _ALLOWED_INVALID = parse_allowed_user_ids(
    os.environ.get("ALLOWED_USER_IDS", ""))
# 設定があるのに有効なIDが1つも無い = fail-close (全員拒否)
ALLOWED_FAIL_CLOSED = _ALLOWED_INVALID and not ALLOWED_USER_IDS


def display_name_of(user) -> str:
    """表示名の出所を統一する (voice_bot の human_names と同じ優先順)。

    display_name (サーバーニックネーム含む) → global_name → name →
    str(user)。許可判定は表示名でなくIDで行うのが推奨で、名前は
    挨拶・表示用に過ぎない。
    """
    for attr in ("display_name", "global_name", "name"):
        value = str(getattr(user, attr, "") or "").strip()
        if value:
            return value[:30]
    return str(user).strip()[:30]


def safe_error(err: BaseException) -> str:
    """例外をログ用に要約する。例外メッセージ経由で話者名・ID・
    チャンネル名等の個人情報が漏れないよう、既定は型名だけ出す。
    調査時は SPIKE_DEBUG_VOICE_RECV=1 で全文を出す。
    """
    if _DEBUG_VOICE_RECV:
        return repr(err)
    return type(err).__name__


def parse_record_seconds(raw: str) -> float | None:
    """RECORD_SECONDS を検証する。有限で 0<秒<=3600 のときだけ有効。

    inf/nan は float() を通ってしまうため明示的に弾く (inf だと
    録音が終わらず、nan だと比較が常に False で素通りする)。
    """
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value) or not 0 < value <= 3600:
        return None
    return value

# Discord 音声の標準フォーマット: 48kHz / 16bit / ステレオ、20ms = 3840 バイト
SAMPLE_RATE = 48000
CHANNELS = 2
SAMPLE_WIDTH = 2
FRAME_BYTES = 3840


# ---------------------------------------------------------------------------
# 再生 (ffmpeg 不要の自前 AudioSource)
# ---------------------------------------------------------------------------


def make_tone_source():
    import discord

    class WavSource(discord.AudioSource):
        """48kHz/16bit/ステレオ WAV を 20ms フレームずつ返す。"""

        def __init__(self, path: Path) -> None:
            with wave.open(str(path), "rb") as wf:
                params = (wf.getframerate(), wf.getnchannels(), wf.getsampwidth())
                if params != (SAMPLE_RATE, CHANNELS, SAMPLE_WIDTH):
                    raise ValueError(
                        f"{path.name} は 48kHz/16bit/ステレオである必要があります: {params}"
                    )
                self._data = wf.readframes(wf.getnframes())
            self._pos = 0

        def read(self) -> bytes:
            chunk = self._data[self._pos : self._pos + FRAME_BYTES]
            self._pos += FRAME_BYTES
            if not chunk:
                return b""
            if len(chunk) < FRAME_BYTES:
                chunk = chunk + b"\x00" * (FRAME_BYTES - len(chunk))
            return chunk

        def is_opus(self) -> bool:
            return False

    return WavSource(TONE_PATH)


# ---------------------------------------------------------------------------
# 録音 (話者ごとに PCM を集める)
# ---------------------------------------------------------------------------


MAX_SPIKE_SPEAKERS = 64


class CollectSink:
    """話者ごとにPCMを集める (discord非依存で単体テストできる形)。"""

    def __init__(self) -> None:
        super().__init__()  # AudioSink と多重継承したとき用
        self.pcm: dict[int, bytearray] = {}
        self.names: dict[int, str] = {}

    def wants_opus(self) -> bool:
        return False  # PCM で受け取る

    def write(self, user, data) -> None:
        # 他Bot・許可リスト外は録音しない
        if user is None or getattr(user, "bot", False):
            return
        try:
            uid = int(user.id)
        except (TypeError, ValueError, AttributeError):
            return
        if ALLOWED_FAIL_CLOSED:
            return  # 許可リスト全不正: fail-close で誰も録音しない
        if ALLOWED_USER_IDS and uid not in ALLOWED_USER_IDS:
            return
        if uid not in self.pcm and len(self.pcm) >= MAX_SPIKE_SPEAKERS:
            return  # 話者数の上限 (メモリ保護)
        self.names[uid] = display_name_of(user)
        self.pcm.setdefault(uid, bytearray()).extend(data.pcm)

    def cleanup(self) -> None:
        pass


def make_sink():
    from discord.ext import voice_recv

    class Sink(CollectSink, voice_recv.AudioSink):
        pass

    return Sink()


def save_wav(path: Path, pcm: bytes) -> None:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(CHANNELS)
        wf.setsampwidth(SAMPLE_WIDTH)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(pcm)


def rms_and_peak(pcm: bytes) -> tuple[float, int]:
    samples = array.array("h")
    samples.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
    if not samples:
        return 0.0, 0
    if sys.byteorder == "big":
        samples.byteswap()
    peak = max(abs(s) for s in samples)
    rms = math.sqrt(sum(s * s for s in samples) / len(samples))
    return rms, peak


def transcribe(path: Path) -> None:
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        print(
            "[transcribe] faster-whisper が入っていないため文字起こしは省略します。"
            "試す場合は: pip install faster-whisper"
        )
        return
    # ファイル名にはユーザーIDが入るためログに出さない
    print("[transcribe] 録音を文字起こし中 (small / ja)…")
    model = WhisperModel("small", device="cpu", compute_type="int8")
    segments, _info = model.transcribe(str(path), language="ja", vad_filter=True)
    text = "".join(seg.text for seg in segments).strip()
    print(f"[transcribe] 文字起こし完了 ({len(text)}文字)")


# ---------------------------------------------------------------------------
# 本体
# ---------------------------------------------------------------------------


async def run(token: str, channel_id: int, record_seconds: float, do_transcribe: bool) -> int:
    import discord
    from discord.ext import voice_recv

    intents = discord.Intents.default()
    intents.voice_states = True  # VC 参加・話者対応付けに必要 (特権インテントではない)
    client = discord.Client(intents=intents)

    result: dict[str, object] = {}

    @client.event
    async def on_ready() -> None:
        try:
            channel = client.get_channel(channel_id) or await client.fetch_channel(channel_id)
            if not isinstance(channel, discord.VoiceChannel):
                raise RuntimeError(
                    "対象チャンネルはボイスチャンネルではありません "
                    f"({type(channel).__name__})。VOICE_CHANNEL_ID を確認してください"
                )
            print("[spike] ログイン完了 / 対象VCへ参加します", flush=True)
            vc = await channel.connect(cls=voice_recv.VoiceRecvClient, self_deaf=False)
            try:
                print("[spike] テスト音声を再生します (ビープ音が聞こえるか確認)", flush=True)
                done = asyncio.Event()
                loop = asyncio.get_running_loop()

                def after_play(error: Exception | None) -> None:
                    if error is not None:
                        result["play_error"] = error
                    loop.call_soon_threadsafe(done.set)

                vc.play(make_tone_source(), after=after_play)
                await done.wait()
                if "play_error" in result:
                    raise RuntimeError(
                        f"再生エラー: {safe_error(result['play_error'])}")

                sink = make_sink()
                vc.listen(sink)
                print(
                    f"[spike] 録音開始: {record_seconds:g} 秒間、VCで話してください",
                    flush=True,
                )
                await asyncio.sleep(record_seconds)
                vc.stop_listening()
                result["sink"] = sink
            finally:
                await vc.disconnect()
                print("[spike] 退出しました", flush=True)
        except Exception as e:  # noqa: BLE001
            result["error"] = e
        finally:
            await client.close()

    await client.start(token)

    if "error" in result:
        err = result["error"]
        print(f"[spike] エラー: {safe_error(err)}", file=sys.stderr)
        return 1

    sink = result.get("sink")
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    print(f"[spike] DAVE 復号失敗回数: {dave_patch.fail_count}")
    if sink is None or not sink.pcm:
        print(
            "[spike] 録音データがありませんでした。VCで話したか、"
            "Bot がミュート解除 (self_deaf=False) で参加できていたか確認してください"
        )
        return 1

    for uid, pcm in sorted(sink.pcm.items()):
        path = OUT_DIR / f"{uid}.wav"
        save_wav(path, bytes(pcm))
        seconds = len(pcm) / (SAMPLE_RATE * CHANNELS * SAMPLE_WIDTH)
        rms, peak = rms_and_peak(bytes(pcm))
        # 話者名・IDはログに出さない (ファイル名にはIDが入る)
        print(
            f"[spike] 録音1件: {seconds:.1f}秒 RMS={rms:.0f} peak={peak}"
            + ("  ※ほぼ無音です" if rms < 50 else "")
        )
        if do_transcribe:
            transcribe(path)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Discord VC 試作スパイク: 参加→テスト音声再生→録音→out/ に保存"
    )
    parser.add_argument(
        "--transcribe",
        action="store_true",
        help="録音後に faster-whisper (small/ja) で文字起こしする (任意・要追加インストール)",
    )
    args = parser.parse_args(argv)

    problems = dave_patch.check_patch_prerequisites()
    if problems:
        print("[spike] 内部APIチェックに失敗しました。requirements.txt の版で入れてください:")
        for p in problems:
            print(f"  - {p}")
        return 2
    dave_patch.apply_dave_patch()

    token = os.environ.pop("DISCORD_BOT_TOKEN", "").strip()
    os.environ.pop("SUPERVISOR_TOKEN", None)  # 子プロセスへ継承させない
    channel_raw = os.environ.get("VOICE_CHANNEL_ID", "").strip()
    missing = []
    if not token:
        missing.append("DISCORD_BOT_TOKEN")
    if not channel_raw:
        missing.append("VOICE_CHANNEL_ID")
    if missing:
        print(
            "[spike] 環境変数が未設定です: "
            + ", ".join(missing)
            + "\nREADME.md の手順で設定してから実行してください"
            " (トークンはチャットに貼らないでください)"
        )
        return 2
    try:
        channel_id = int(channel_raw)
    except ValueError:
        print("[spike] VOICE_CHANNEL_ID が数値ではありません。設定を確認してください")
        return 2
    record_seconds = parse_record_seconds(
        os.environ.get("RECORD_SECONDS", "15"))
    if record_seconds is None:
        print("[spike] RECORD_SECONDS は有限の正の数値 (3600以下) で"
              "指定してください (既定 15)")
        return 2
    if ALLOWED_FAIL_CLOSED:
        print("[spike] ALLOWED_USER_IDS に有効なユーザーIDがありません。"
              "全員許可にはせず終了します。ID (数値) を確認してください")
        return 2
    if _ALLOWED_INVALID:
        print("[spike] 警告: ALLOWED_USER_IDS の不正な項目を無視しました")

    if not TONE_PATH.exists():
        print(f"[spike] {TONE_PATH.name} がありません。同梱ファイルを確認してください")
        return 2

    try:
        return asyncio.run(run(token, channel_id, record_seconds, args.transcribe))
    except KeyboardInterrupt:
        print("[spike] 中断しました")
        return 130


if __name__ == "__main__":
    sys.exit(main())
