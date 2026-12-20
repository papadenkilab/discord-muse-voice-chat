"""返答音声 (wav / Ogg Opus) を Discord 再生用 PCM へ変換する。

従来は discord.FFmpegPCMAudio で再生していたため ffmpeg が必須だった。
中継版では想定形式 (ワーカーが送る wav / opus) を自前でデコードし、
discord.PCMAudio で再生することで ffmpeg を不要にする:

- wav (PCM 8/16/24/32bit、モノラル/ステレオ、任意サンプルレート):
  標準ライブラリ wave + 線形補間リサンプルで 48kHz/16bit/ステレオ化
- Ogg Opus: Ogg ページを自前でパースして Opus パケットを取り出し、
  discord.py が読み込む libopus (discord.opus.Decoder) でデコード。
  Windows では discord.py に libopus DLL が同梱される。Termux では
  `pkg install libopus` が必要。libopus が無い場合はデコードできず、
  呼び出し側が ffmpeg フォールバックか再生スキップを選ぶ
  (ワーカー側 reply_format=wav にすれば wav 経路で再生できる)。

mp3 等の想定外形式はここでは扱わない (ffmpeg フォールバック対象)。
"""

from __future__ import annotations

import array
import io
import struct
import sys
import wave

TARGET_RATE = 48000
# Discord PCM: 48kHz / 16bit / ステレオ
BYTES_PER_SECOND = TARGET_RATE * 2 * 2
# 細工wav/opusでリサンプル先・デコード先が巨大化してOOMになるのを防ぐ上限。
# 低レート (例: 1Hz) 指定の10MB wavは、そのまま変換すると数百GBになる。
MIN_WAV_RATE = 4000
MAX_WAV_RATE = 192000
MAX_WAV_CHANNELS = 8
MAX_AUDIO_SECONDS = 300.0
MAX_PCM_BYTES = int(BYTES_PER_SECOND * MAX_AUDIO_SECONDS)
MAX_INPUT_BYTES = 32 * 1024 * 1024
MAX_OPUS_PACKETS = 20000
# Opus 1パケットは最大120ms分 (48kHzステレオ16bitで23040バイト)
MAX_OPUS_PACKET_PCM_BYTES = 48000 * 2 * 2 * 120 // 1000


class AudioDecodeError(Exception):
    """自前デコードできない音声 (ffmpeg フォールバック候補)。"""


def _samples_from_pcm(raw: bytes, sampwidth: int) -> array.array:
    """PCMバイト列を 16bit サンプル列へ正規化する。"""
    if sampwidth == 2:
        samples = array.array("h")
        samples.frombytes(raw[: len(raw) - (len(raw) % 2)])
        if sys.byteorder == "big":
            samples.byteswap()
        return samples
    if sampwidth == 1:  # unsigned 8bit
        return array.array("h", ((b - 128) << 8 for b in raw))
    if sampwidth == 3:  # 24bit little endian
        out = array.array("h")
        for i in range(0, len(raw) - 2, 3):
            value = raw[i] | (raw[i + 1] << 8) | (raw[i + 2] << 16)
            if value >= 1 << 23:
                value -= 1 << 24
            out.append(value >> 8)
        return out
    if sampwidth == 4:  # 32bit int (float wav は非対応)
        samples = array.array("i")
        samples.frombytes(raw[: len(raw) - (len(raw) % 4)])
        if sys.byteorder == "big":
            samples.byteswap()
        return array.array("h", (s >> 16 for s in samples))
    raise AudioDecodeError(f"未対応のサンプル幅です: {sampwidth}バイト")


def _resample_linear(samples: array.array, channels: int,
                     src_rate: int, dst_rate: int) -> array.array:
    """インターリーブ済みサンプル列を線形補間でリサンプルする。"""
    if src_rate == dst_rate or not samples:
        return samples
    frames = len(samples) // channels
    if frames == 0:
        return array.array("h")
    out_frames = max(1, round(frames * dst_rate / src_rate))
    if out_frames * channels * 2 > MAX_PCM_BYTES:
        raise AudioDecodeError(
            "リサンプル後の音声が大きすぎます "
            f"({out_frames}フレーム)。サンプルレートを確認してください")
    out = array.array("h", bytes(2 * out_frames * channels))
    ratio = src_rate / dst_rate
    for i in range(out_frames):
        pos = i * ratio
        idx = int(pos)
        frac = pos - idx
        nxt = min(idx + 1, frames - 1)
        for ch in range(channels):
            a = samples[idx * channels + ch]
            b = samples[nxt * channels + ch]
            out[i * channels + ch] = int(a + (b - a) * frac)
    return out


def validate_wav_header(data: bytes) -> tuple[int, int, int, int]:
    """wavヘッダーの妥当性を検証し (channels, sampwidth, rate, frames) を返す。

    サンプルレート・チャンネル数・長さに上限を設け、細工wavによる
    リサンプルOOMや異常長音声の保存を防ぐ。frames はヘッダー申告値と
    実データ長の小さい方 (申告だけ巨大なヘッダーを信用しない)。
    """
    if len(data) > MAX_INPUT_BYTES:
        raise AudioDecodeError("wav ファイルが大きすぎます")
    try:
        with wave.open(io.BytesIO(data), "rb") as wf:
            channels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            rate = wf.getframerate()
            declared_frames = wf.getnframes()
            comptype = wf.getcomptype()
    except (wave.Error, EOFError, struct.error) as e:
        raise AudioDecodeError(f"wav として読めません: {e}") from e
    if comptype != "NONE":
        raise AudioDecodeError(f"圧縮wavは未対応です: {comptype}")
    if not (1 <= channels <= MAX_WAV_CHANNELS):
        raise AudioDecodeError(
            f"wav のチャンネル数が不正です: {channels}")
    if sampwidth not in (1, 2, 3, 4):
        raise AudioDecodeError(
            f"wav のサンプル幅が不正です: {sampwidth}バイト")
    if not (MIN_WAV_RATE <= rate <= MAX_WAV_RATE):
        raise AudioDecodeError(
            f"wav のサンプルレートが不正です: {rate}Hz "
            f"({MIN_WAV_RATE}-{MAX_WAV_RATE}Hz の範囲で指定してください)")
    frame_bytes = channels * sampwidth
    frames = min(declared_frames, len(data) // frame_bytes)
    if frames <= 0:
        raise AudioDecodeError("wav に音声データがありません")
    if frames / rate > MAX_AUDIO_SECONDS:
        raise AudioDecodeError(
            f"wav が長すぎます ({frames / rate:.0f}秒 > "
            f"{MAX_AUDIO_SECONDS:.0f}秒)")
    # 48kHzステレオ化したときの大きさも先に見積もる
    if frames * TARGET_RATE / rate * 2 * 2 > MAX_PCM_BYTES:
        raise AudioDecodeError("変換後の音声が大きすぎます")
    return channels, sampwidth, rate, frames


def wav_to_pcm48_stereo(data: bytes) -> bytes:
    """wav バイト列を 48kHz/16bit/ステレオ PCM へ変換する。"""
    channels, sampwidth, rate, frames = validate_wav_header(data)
    try:
        with wave.open(io.BytesIO(data), "rb") as wf:
            raw = wf.readframes(frames)
    except (wave.Error, EOFError, struct.error) as e:
        raise AudioDecodeError(f"wav として読めません: {e}") from e
    samples = _samples_from_pcm(raw, sampwidth)
    # 2ch超は先頭2ch、モノラルは複製してステレオ化
    if channels == 1:
        stereo = array.array("h", bytes(2 * len(samples) * 2))
        stereo[0::2] = samples
        stereo[1::2] = samples
        samples = stereo
    elif channels > 2:
        frames = len(samples) // channels
        stereo = array.array("h", bytes(2 * frames * 2))
        for i in range(frames):
            stereo[i * 2] = samples[i * channels]
            stereo[i * 2 + 1] = samples[i * channels + 1]
        samples = stereo
    samples = _resample_linear(samples, 2, rate, TARGET_RATE)
    if sys.byteorder == "big":
        samples.byteswap()
    return samples.tobytes()


def ogg_opus_packets(data: bytes) -> list[bytes]:
    """Ogg Opus から音声 Opus パケット列を取り出す。

    OpusHead / OpusTags ヘッダーパケットは除く。ページ跨ぎの
    継続パケット (lacing 255) にも対応する。
    """
    if len(data) > MAX_INPUT_BYTES:
        raise AudioDecodeError("Ogg ファイルが大きすぎます")
    packets: list[bytes] = []
    current = bytearray()
    pos = 0
    found_page = False
    while True:
        idx = data.find(b"OggS", pos)
        if idx < 0:
            break
        if idx + 27 > len(data):
            break
        found_page = True
        n_segments = data[idx + 26]
        seg_table_start = idx + 27
        seg_table_end = seg_table_start + n_segments
        if seg_table_end > len(data):
            raise AudioDecodeError("Ogg ページが途中で切れています")
        segments = data[seg_table_start:seg_table_end]
        body_start = seg_table_end
        body_len = sum(segments)
        body = data[body_start:body_start + body_len]
        if len(body) < body_len:
            raise AudioDecodeError("Ogg ページ本文が途中で切れています")
        offset = 0
        for seg_len in segments:
            current.extend(body[offset:offset + seg_len])
            offset += seg_len
            if seg_len < 255:  # パケット終端
                packets.append(bytes(current))
                current = bytearray()
                if len(packets) > MAX_OPUS_PACKETS:
                    raise AudioDecodeError("Opus パケット数が多すぎます")
            if len(current) > 1024 * 1024:
                raise AudioDecodeError("Opus パケットが大きすぎます")
        pos = body_start + body_len
    if not found_page:
        raise AudioDecodeError("Ogg コンテナではありません")
    audio = [
        p for p in packets
        if p and not p.startswith(b"OpusHead") and not p.startswith(b"OpusTags")
    ]
    if not audio:
        raise AudioDecodeError("Ogg Opus の音声パケットがありません")
    return audio


def opus_to_pcm48_stereo(data: bytes, decoder=None) -> bytes:
    """Ogg Opus を 48kHz/16bit/ステレオ PCM へデコードする。

    decoder はテスト用差し替え (decode(packet) -> PCM bytes)。
    既定は discord.opus.Decoder (libopus)。無い場合は
    AudioDecodeError (呼び出し側で ffmpeg / wav 切替を案内する)。
    """
    packets = ogg_opus_packets(data)
    if decoder is None:
        try:
            import discord.opus

            if not discord.opus.is_loaded():
                discord.opus.load_opus("opus")
            decoder = discord.opus.Decoder()
        except Exception as e:  # noqa: BLE001 - 環境依存のため一括で拾う
            raise AudioDecodeError(
                "libopus を読み込めないため opus をデコードできません "
                f"({e!r})。ffmpeg を入れるか、ワーカー側を "
                "reply_format=wav にしてください"
            ) from e
    out = bytearray()
    for packet in packets:
        try:
            decoded = decoder.decode(packet, fec=False)
        except TypeError:
            decoded = decoder.decode(packet)
        if len(decoded) > MAX_OPUS_PACKET_PCM_BYTES:
            raise AudioDecodeError(
                "opus デコード結果が1パケット分を超えています")
        out.extend(decoded)
        if len(out) > MAX_PCM_BYTES:
            raise AudioDecodeError(
                f"opus 音声が長すぎます ({MAX_AUDIO_SECONDS:.0f}秒超)")
    if not out:
        raise AudioDecodeError("opus デコード結果が空です")
    return bytes(out)


def decode_reply_to_pcm(reply: dict, data: bytes) -> bytes:
    """返答音声 (wav/opus) を再生用PCMへ。想定外形式は例外。"""
    filename = str(reply.get("filename") or "").lower()
    if data.startswith(b"OggS") or filename.endswith((".opus", ".ogg")):
        return opus_to_pcm48_stereo(data)
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE" \
            or filename.endswith(".wav"):
        return wav_to_pcm48_stereo(data)
    raise AudioDecodeError(
        "wav / Ogg Opus 以外の形式は自前デコード対象外です "
        f"(filename={filename or '不明'})"
    )
