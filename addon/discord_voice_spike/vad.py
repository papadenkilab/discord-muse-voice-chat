"""エネルギーVADによる発話区切り (discord 非依存、単体テスト可能)。

入力は Discord 標準の 48kHz / 16bit / ステレオ PCM。
話者ごとに UtteranceSegmenter を1つ持ち、パケットが来るたび feed()、
パケットが止まっても区切れるよう定期的に poll() を呼ぶ。
"""

from __future__ import annotations

import array
import math
import sys
from collections import deque

SAMPLE_RATE = 48000
CHANNELS = 2
SAMPLE_WIDTH = 2
BYTES_PER_SECOND = SAMPLE_RATE * CHANNELS * SAMPLE_WIDTH  # 192000


def pcm_rms(pcm: bytes) -> float:
    samples = array.array("h")
    samples.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
    if not samples:
        return 0.0
    if sys.byteorder == "big":
        samples.byteswap()
    return math.sqrt(sum(s * s for s in samples) / len(samples))


class BargeInDetector:
    """再生中の割り込み発話検知 (1話者分)。

    自分の再生音が相手マイクに回り込むエコーで誤停止しないよう、
    通常VADより高めの閾値で一定時間有声が続いたときだけ発火する。
    再生開始直後の grace 秒は判定しない (再生開始の回り込み対策)。
    """

    def __init__(
        self,
        threshold: float = 800.0,
        min_voiced: float = 0.4,
        grace: float = 0.5,
        max_gap: float = 0.2,
        voiced_fn=None,
    ) -> None:
        self.threshold = threshold
        # Silero等の追加判定。指定時は「RMS閾値以上 かつ voiced_fn が有声」
        # を要求する (非音声ノイズでの誤停止を減らす。エコーは音声なので
        # これだけでは防げず、閾値とgraceが主対策)
        self.voiced_fn = voiced_fn
        self.min_voiced = min_voiced
        self.grace = grace
        self.max_gap = max_gap
        self._voiced_seconds = 0.0
        self._last_voiced_at: float | None = None
        self.triggered = False

    def reset(self) -> None:
        self._voiced_seconds = 0.0
        self._last_voiced_at = None
        self.triggered = False

    def feed(self, pcm: bytes, now: float, playback_started_at: float) -> bool:
        """PCMを1パケット分入れる。割り込み確定の瞬間だけ True を返す。"""
        if self.triggered or not pcm:
            return False
        if now - playback_started_at < self.grace:
            return False
        frame_seconds = len(pcm) / BYTES_PER_SECOND
        voiced = pcm_rms(pcm) >= self.threshold
        if voiced and self.voiced_fn is not None:
            try:
                voiced = bool(self.voiced_fn(pcm))
            except Exception:  # noqa: BLE001 - VAD故障時はRMS判定のみで続行
                self.voiced_fn = None
        if voiced:
            if (
                self._last_voiced_at is not None
                and now - self._last_voiced_at > self.max_gap + frame_seconds
            ):
                # 間が空いた有声は連続とみなさない
                self._voiced_seconds = 0.0
            self._voiced_seconds += frame_seconds
            self._last_voiced_at = now
            if self._voiced_seconds >= self.min_voiced:
                self.triggered = True
                return True
        elif (
            self._last_voiced_at is not None
            and now - self._last_voiced_at > self.max_gap
        ):
            self._voiced_seconds = 0.0
            self._last_voiced_at = None
        return False


class UtteranceSegmenter:
    """1話者分の発話区切り。

    - フレームRMSが threshold を超えたら発話開始 (開始前 preroll 秒も含める)
    - 最後に有声だった時刻から silence 秒過ぎたら確定
    - max_seconds に達したら強制確定
    - voiced_seconds (有声フレーム合計) が min_voiced 未満なら捨てる
    """

    def __init__(
        self,
        threshold: float = 300.0,
        silence: float = 0.45,
        min_voiced: float = 0.5,
        max_seconds: float = 15.0,
        preroll: float = 0.3,
        voiced_fn=None,
    ) -> None:
        self.threshold = threshold
        # Silero等の有声判定。指定時はRMS閾値の代わりにこれを使う
        # (小さい声を拾い、非音声ノイズで開始しない)
        self.voiced_fn = voiced_fn
        self.silence = silence
        self.min_voiced = min_voiced
        self.max_seconds = max_seconds
        self._preroll_max = int(preroll * BYTES_PER_SECOND)
        self._preroll: deque[bytes] = deque()
        self._preroll_bytes = 0
        self._buf = bytearray()
        self._voiced_seconds = 0.0
        self._last_voiced_at: float | None = None
        self._started_at: float | None = None

    @property
    def in_speech(self) -> bool:
        return self._started_at is not None

    @property
    def buffer_seconds(self) -> float:
        """現在の発話バッファ長 (秒。プリロール・無音部を含む)。"""
        return len(self._buf) / BYTES_PER_SECOND

    @property
    def last_voiced_at(self) -> float | None:
        return self._last_voiced_at

    def snapshot(self) -> bytes:
        """発話バッファのコピー (partial文字起こし用。状態は変えない)。"""
        return bytes(self._buf)

    def reset(self) -> None:
        self._preroll.clear()
        self._preroll_bytes = 0
        self._buf.clear()
        self._voiced_seconds = 0.0
        self._last_voiced_at = None
        self._started_at = None

    def _finalize(self) -> bytes | None:
        pcm = bytes(self._buf)
        voiced = self._voiced_seconds
        self.reset()
        if voiced < self.min_voiced or not pcm:
            return None
        return pcm

    def feed(self, pcm: bytes, now: float) -> bytes | None:
        """PCMを1パケット分入れる。確定した発話があれば返す。"""
        if not pcm:
            return None
        frame_seconds = len(pcm) / BYTES_PER_SECOND
        if self.voiced_fn is not None:
            try:
                voiced = bool(self.voiced_fn(pcm))
            except Exception:  # noqa: BLE001 - VAD故障時はエネルギー判定へ落とす
                self.voiced_fn = None
                voiced = pcm_rms(pcm) >= self.threshold
        else:
            voiced = pcm_rms(pcm) >= self.threshold

        if not self.in_speech:
            if not voiced:
                self._preroll.append(pcm)
                self._preroll_bytes += len(pcm)
                while self._preroll_bytes > self._preroll_max and self._preroll:
                    self._preroll_bytes -= len(self._preroll.popleft())
                return None
            # 発話開始: プリロールを取り込む
            self._started_at = now
            for chunk in self._preroll:
                self._buf.extend(chunk)
            self._preroll.clear()
            self._preroll_bytes = 0

        self._buf.extend(pcm)
        if voiced:
            self._voiced_seconds += frame_seconds
            self._last_voiced_at = now

        if len(self._buf) / BYTES_PER_SECOND >= self.max_seconds:
            return self._finalize()
        if (
            self._last_voiced_at is not None
            and now - self._last_voiced_at >= self.silence
        ):
            return self._finalize()
        return None

    def poll(self, now: float) -> bytes | None:
        """パケットが止まっている間の確定チェック。"""
        if (
            self.in_speech
            and self._last_voiced_at is not None
            and now - self._last_voiced_at >= self.silence
        ):
            return self._finalize()
        return None
