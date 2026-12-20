"""カスケードduplex化の反射層 (discord非依存、単体テスト可能)。

再生中の相手発話を段階判定する:
- onset (短い有声) で duck: 再生を止めず音量を下げる
- 有声が続けば cancel: 本当の割り込みとして再生停止・破棄
- 短く終われば restore: 相槌として音量を戻し、発話として送らない

スピーカー前提のエコー対策として、再生開始直後の grace 窓では
判定せず、再生中は通常より高い RMS 閾値 (echo_guard_factor 倍)
を要求する。参照信号との相関照合は未実装 (誤判定が残る場合の次段)。
"""

from __future__ import annotations

import array
import sys

from vad import BYTES_PER_SECOND, pcm_rms


def scale_pcm_volume(pcm: bytes, volume: float) -> bytes:
    """s16le PCM の音量を volume 倍する (1.0 ならそのまま返す)。"""
    if volume >= 0.999 or not pcm:
        return pcm
    volume = max(0.0, volume)
    samples = array.array("h")
    samples.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
    if sys.byteorder == "big":
        samples.byteswap()
    scaled = array.array(
        "h",
        (max(-32768, min(32767, int(s * volume))) for s in samples),
    )
    if sys.byteorder == "big":
        scaled.byteswap()
    return scaled.tobytes()


class ReflexJudge:
    """再生中の発話を duck / restore / cancel に段階判定する (1話者分)。

    feed() は action 文字列か None を返す:
    - "duck": 相槌かもしれない。音量を下げる
    - "restore": 短く終わった。相槌として音量を戻す
    - "cancel": 長い/大きい発話。本当の割り込みとして止める
    - "echo": grace窓内/閾値未満で無視した (verboseログ用)
    """

    def __init__(
        self,
        threshold: float = 800.0,
        echo_guard_factor: float = 1.25,
        grace: float = 0.3,
        onset_seconds: float = 0.15,
        cancel_seconds: float = 0.8,
        loud_threshold: float = 4000.0,
        loud_min_seconds: float = 0.2,
        restore_silence: float = 0.35,
        max_gap: float = 0.2,
        voiced_fn=None,
    ) -> None:
        self.threshold = threshold * max(1.0, echo_guard_factor)
        self.grace = grace
        self.onset_seconds = onset_seconds
        self.cancel_seconds = cancel_seconds
        self.loud_threshold = loud_threshold
        self.loud_min_seconds = loud_min_seconds
        self.restore_silence = restore_silence
        self.max_gap = max_gap
        self.voiced_fn = voiced_fn
        self.state = "idle"  # idle | ducked | cancelled
        self._voiced_seconds = 0.0
        self._loud_seconds = 0.0
        self._last_voiced_at: float | None = None
        self._echo_reported = False

    def reset(self) -> None:
        self.state = "idle"
        self._voiced_seconds = 0.0
        self._loud_seconds = 0.0
        self._last_voiced_at = None
        self._echo_reported = False

    @property
    def ducked(self) -> bool:
        return self.state == "ducked"

    def feed(self, pcm: bytes, now: float,
             playback_started_at: float) -> str | None:
        if self.state == "cancelled" or not pcm:
            return None
        if now - playback_started_at < self.grace:
            if not self._echo_reported and pcm_rms(pcm) >= self.threshold:
                self._echo_reported = True
                return "echo"
            return None
        frame_seconds = len(pcm) / BYTES_PER_SECOND
        rms = pcm_rms(pcm)
        voiced = rms >= self.threshold
        if voiced and self.voiced_fn is not None:
            try:
                voiced = bool(self.voiced_fn(pcm))
            except Exception:  # noqa: BLE001 - VAD故障時はRMS判定のみ
                self.voiced_fn = None
        if voiced:
            if (self._last_voiced_at is not None
                    and now - self._last_voiced_at
                    > self.max_gap + frame_seconds):
                self._voiced_seconds = 0.0
                self._loud_seconds = 0.0
            self._voiced_seconds += frame_seconds
            if rms >= self.loud_threshold:
                self._loud_seconds += frame_seconds
            self._last_voiced_at = now
            if (self._voiced_seconds >= self.cancel_seconds
                    or self._loud_seconds >= self.loud_min_seconds):
                self.state = "cancelled"
                return "cancel"
            if self.state == "idle" \
                    and self._voiced_seconds >= self.onset_seconds:
                self.state = "ducked"
                return "duck"
            return None
        # 無声フレーム
        if self._last_voiced_at is None:
            return None
        silence = now - self._last_voiced_at
        if self.state == "ducked" and silence >= self.restore_silence:
            self.reset()
            return "restore"
        if silence > self.max_gap and self.state == "idle":
            self._voiced_seconds = 0.0
            self._loud_seconds = 0.0
            self._last_voiced_at = None
        return None

    def poll(self, now: float) -> str | None:
        """パケットが止まった場合の restore 判定 (poll_loop から呼ぶ)。"""
        if (self.state == "ducked" and self._last_voiced_at is not None
                and now - self._last_voiced_at >= self.restore_silence):
            self.reset()
            return "restore"
        return None


class HeardTracker:
    """再生済み返答文の記録 (聞かれた分だけ履歴に戻すため)。

    in_reply_to ごとに、最後まで再生できた reply id と文を保持する。
    割り込み時は snapshot() を heard イベントとしてワーカーへ送る。
    """

    def __init__(self) -> None:
        self._heard: dict[str, dict] = {}

    def note_played(self, reply: dict) -> None:
        key = str(reply.get("in_reply_to") or "")
        if not key:
            return
        entry = self._heard.setdefault(
            key, {"in_reply_to": reply.get("in_reply_to"),
                  "heard_reply_ids": [], "heard_text": ""})
        entry["heard_reply_ids"].append(reply.get("id"))
        text = str(reply.get("text") or "")
        if text:
            entry["heard_text"] += text

    def snapshot(self, in_reply_to=None) -> dict | None:
        if in_reply_to is not None:
            entry = self._heard.get(str(in_reply_to))
            return dict(entry) if entry else None
        if not self._heard:
            return None
        # 直近に再生したグループを返す
        return dict(next(reversed(self._heard.values())))

    def clear(self) -> None:
        self._heard.clear()
